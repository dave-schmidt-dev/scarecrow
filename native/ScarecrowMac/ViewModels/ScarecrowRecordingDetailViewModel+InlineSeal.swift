import Foundation

/// Owns the idle-seal timer so the detail model gains no stored state of its own.
@MainActor
final class ScarecrowInlineIdleSeal {
    /// Quiet time after the last keystroke before an open edit is sealed.
    var delay: Duration = .seconds(60)
    var task: Task<Void, Never>?

    func cancel() { task?.cancel(); task = nil }
}

/// Sealing triggers beyond blur (selection change, app resign-active, idle) and
/// the Escape and Undo semantics for an open inline draft.
extension ScarecrowRecordingDetailViewModel {
    /// Short states the header shows quietly; anything else stays in the status line below.
    static let inlineQuietStatuses: Set<String> = ["Saved", "Saving…", "Unsaved changes", "Draft cancelled"]

    var hasLegacyDraft: Bool {
        !draft.texts.isEmpty || !draft.note.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            || draft.mutationID != nil
    }

    /// The open draft carries text that Undo or Escape would discard.
    private var inlineDraftIsTouched: Bool {
        inlineDraft.map { $0.hasSent || $0.text != $0.initialText } ?? false
    }

    private var historyUndoAvailable: Bool {
        document.map { $0.revision > ($0.historyMetadata?.earliestUndoableRevision ?? 0) } ?? false
    }

    /// Undo reverts the open edit when there is one, otherwise the last sealed change
    /// (including its summary selection). Unlike `canEdit`, it is not gated on the inline draft.
    var canUndo: Bool {
        if let draft = inlineDraft {
            guard !draft.inFlight, !draft.blocked, draft.pending == nil, !hasLegacyDraft, inlineCanType,
                  !needsSummarySelectionReload, document?.historyComplete == true else { return false }
            return inlineDraftIsTouched || historyUndoAvailable
        }
        return canEdit && !hasLegacyDraft && historyUndoAvailable
    }

    /// Reverts the open edit. Returns true when the caller should go on to undo the last
    /// sealed change, which only happens for a draft that was opened but never changed.
    func undoOpenInlineDraft() async -> Bool {
        guard canUndo else { return false }
        let touched = inlineDraftIsTouched
        await escapeInline()
        return !touched && inlineDraft == nil
    }

    /// Escape on a draft that reached the runtime: cancel the durable draft, never seal it.
    /// The editor falls back to the document text, which is the text from before the edit.
    func cancelSentInline() async {
        guard let draft = inlineDraft else { return }
        if draft.inFlight {
            inlineStatus = "Still saving. Press Escape again in a moment."
        } else if draft.wantsSeal || draft.blocked || draft.pending != nil {
            inlineStatus = "This edit is finishing. Use Retry edit or Cancel edit."
        } else {
            await cancelInlineTransaction()
        }
    }

    /// Re-arms the idle timer; every keystroke pushes the seal a full delay out.
    func armInlineIdleSeal() {
        inlineIdle.cancel()
        guard let identity = inlineDraft?.identity, inlineDraft?.blocked == false else { return }
        let delay = inlineIdle.delay
        inlineIdle.task = Task { [weak self] in
            do { try await Task.sleep(for: delay) } catch { return }
            guard let self, self.inlineDraft?.identity == identity else { return }
            if self.inlineDraft?.inFlight == true { self.armInlineIdleSeal(); return }
            await self.sealOpenInlineDraft()
        }
    }

    /// Seals an open draft that is settled; in-flight or blocked drafts stay durable for later.
    func sealOpenInlineDraft() async {
        guard let draft = inlineDraft, !draft.inFlight, !draft.blocked, inlineOperation != nil else { return }
        await flushInline(seal: true)
    }

    /// Called when the app or window loses focus.
    func sealInlineOnResign() async { await sealOpenInlineDraft() }

    /// Seals the open draft before a different recording replaces it. Returns false when a
    /// newer selection took over while the seal was running, so the caller must stop.
    func sealInlineBeforeSelecting(_ next: ScarecrowMacRecordingRow?) async -> Bool {
        let token = generation
        if let current = row, current.canonicalDirectoryName != next?.canonicalDirectoryName {
            await sealOpenInlineDraft()
        }
        guard generation == token else { return false }
        suspendInlineEditing()
        return true
    }
}
