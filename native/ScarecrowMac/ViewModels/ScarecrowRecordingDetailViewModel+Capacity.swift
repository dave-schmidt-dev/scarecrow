import Foundation

extension ScarecrowRecordingDetailViewModel {
    func nonundoableAcknowledgementMessage(for error: Error) -> String? {
        guard let bridgeError = error as? ScarecrowBridgeClientError,
              bridgeError.recorderErrorCode == .nonundoableAcknowledgementRequired,
              case .commandFailed(let message, _) = bridgeError else { return nil }
        return message
    }

    func save() async {
        guard canEdit, let row, let doc = document, hasDraft else { return }
        guard draft.baseRevision == doc.revision, draft.baseSHA == doc.sourceSHA256 else {
            errorMessage = "Draft belongs to an older source or revision. It has been retained."
            return
        }
        var edits = doc.entries.compactMap { entry -> ScarecrowRecordingEntryEdit? in
            guard let text = draft.texts[entry.id] else { return nil }
            return .init(entryID: entry.id, expectedDigest: entry.sourceDigest, text: text,
                tag: entry.tag, entryType: entry.entryType)
        }
        if !draft.note.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            edits.append(.init(entryID: "sidecar_note_\(UUID().uuidString)", text: draft.note,
                tag: draft.tag, entryType: "note", elapsed: doc.entries.last?.elapsed ?? 0, source: "sidecar"))
        }
        guard !edits.isEmpty else { return }
        nonundoableExplanation = nil; acknowledgesNonundoable = false
        let mutationID = UUID().uuidString
        draft.mutationID = mutationID; draft.pendingEdits = edits
        draft.requestDigest = try? ScarecrowRecordingIntent.edit(edits, revision: doc.revision, source: doc.sourceSHA256)
        drafts[draftKey(row.canonicalDirectoryName)] = draft
        await submitPendingSave(isRetry: false)
    }

    func retrySave() async {
        guard canRetrySave else { return }
        await submitPendingSave(isRetry: true)
    }

    private func submitPendingSave(isRetry: Bool) async {
        guard let row, let mutationID = draft.mutationID, let revision = draft.baseRevision,
              let sourceSHA = draft.baseSHA else { return }
        let edits = draft.pendingEdits
        let intent = try? ScarecrowRecordingIntent.edit(edits, revision: revision, source: sourceSHA,
            acknowledge: acknowledgesNonundoable)
        guard let intent else { return }
        draft.requestDigest = intent
        drafts[draftKey(row.canonicalDirectoryName)] = draft
        let token = generation
        isSaving = true; errorMessage = nil
        var receivedAcceptedReceipt = false
        do {
            let operation = acknowledgesNonundoable ? (acknowledgedEdit ?? edit) : edit
            let receipt = try await operation(row.canonicalDirectoryName, mutationID, revision, sourceSHA, edits)
            nonundoableExplanation = nil; acknowledgesNonundoable = false
            receivedAcceptedReceipt = true
            guard receipt.requestDigest == intent else { throw ScarecrowBridgeClientError.invalidFrame }
            let loaded = try await load(row.canonicalDirectoryName)
            guard generation == token else { return }
            guard loaded.sessionID == row.canonicalDirectoryName, loaded.revision >= receipt.revision,
                  loaded.sourceSHA256 == receipt.sourceSHA256,
                  loaded.receipts.contains(where: { $0.mutationID == mutationID && $0.ok && $0.requestDigest == intent }) else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            document = loaded; reconcileDraft(loaded)
            await reloadSummaryVersions()
        } catch {
            guard generation == token else { return }
            if !receivedAcceptedReceipt,
               let explanation = nonundoableAcknowledgementMessage(for: error) {
                nonundoableExplanation = explanation
                acknowledgesNonundoable = false
                errorMessage = nil
            } else if !receivedAcceptedReceipt, !isRetry,
               let bridgeError = error as? ScarecrowBridgeClientError,
               case .commandFailed(_, let code) = bridgeError,
               let code, Self.definiteRejectionCodes.contains(code) {
                draft.mutationID = nil; draft.pendingEdits = []; document = nil
                drafts[draftKey(row.canonicalDirectoryName)] = draft
                errorMessage = "Save was rejected. Your draft is retained. Reload before resolving a revision or source conflict. \(error.localizedDescription)"
            } else {
                if isRetry, !receivedAcceptedReceipt,
                   let bridgeError = error as? ScarecrowBridgeClientError,
                   case .commandFailed(_, let code) = bridgeError,
                   let code, Self.definiteRejectionCodes.contains(code) {
                    draft.retryRejected = true
                    drafts[draftKey(row.canonicalDirectoryName)] = draft
                }
                errorMessage = draft.retryRejected
                    ? "Retry was rejected. Copy the retained draft or use Discard draft; reload may still reconcile a matching receipt. \(error.localizedDescription)"
                    : "Save outcome needs reconciliation. Your draft is retained. Reload to check durable history. \(error.localizedDescription)"
            }
        }
        if generation == token { isSaving = false }
    }

    func acknowledgeNonundoableSave() async {
        guard nonundoableExplanation != nil, acknowledgedEdit != nil, canRetrySave else { return }
        acknowledgesNonundoable = true
        await submitPendingSave(isRetry: true)
    }

    func cancelNonundoableSave() {
        nonundoableExplanation = nil; acknowledgesNonundoable = false
        draft.mutationID = nil; draft.pendingEdits = []
        if let row { drafts[draftKey(row.canonicalDirectoryName)] = draft }
    }

}
