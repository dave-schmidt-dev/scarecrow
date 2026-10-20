import Foundation
import SwiftUI

extension ScarecrowRecordingDetailViewModel {
    func setText(_ text: String, entry: ScarecrowRecordingEntry) {
        guard canEdit else { return }
        anchorDraft()
        if text == entry.text { draft.texts.removeValue(forKey: entry.id) }
        else { draft.texts[entry.id] = text }
        clearEmptyAnchor()
    }
    func setNote(_ text: String) { guard canEdit else { return }; anchorDraft(); draft.note = text; clearEmptyAnchor() }
    func setTag(_ tag: String) { guard canEdit else { return }; draft.tag = tag }
    func cancel() {
        guard !isSaving, draft.mutationID == nil else { return }
        draft = Draft()
        if let row { drafts.removeValue(forKey: draftKey(row.canonicalDirectoryName)) }
    }
    func discardDraft() {
        guard !isSaving, !isLoading else { return }
        let pending = draft.mutationID != nil
        draft = Draft()
        if let row { drafts.removeValue(forKey: draftKey(row.canonicalDirectoryName)) }
        if pending {
            generation += 1; document = nil
            errorMessage = "Draft discarded locally. Reload to check the previous save outcome before editing or exporting."
        }
    }
    private func clearEmptyAnchor() {
        if !hasDraft { draft.baseRevision = nil; draft.baseSHA = nil }
    }
    private func anchorDraft() {
        if draft.baseRevision == nil {
            draft.baseRevision = document?.revision; draft.baseSHA = document?.sourceSHA256
        }
    }
    func reconcileDraft(_ loaded: ScarecrowRecordingDocument) {
        clearEmptyAnchor()
        if let mutationID = draft.mutationID,
           loaded.receipts.contains(where: { $0.mutationID == mutationID && $0.ok
               && $0.requestDigest != nil && $0.requestDigest == draft.requestDigest
               && $0.sourceSHA256 == draft.baseSHA && $0.revision == (draft.baseRevision ?? -1) + 1 }) {
            draft = Draft()
            if let row { drafts.removeValue(forKey: draftKey(row.canonicalDirectoryName)) }
        } else if hasDraft, let revision = draft.baseRevision,
                  revision != loaded.revision || draft.baseSHA != loaded.sourceSHA256 {
            errorMessage = "The recording changed. Your draft is retained; copy it before cancelling and editing the current version."
        }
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
               let bridgeError = error as? ScarecrowBridgeClientError,
               case .commandFailed(let message, let code) = bridgeError,
               code == "document_capacity", message.contains("Acknowledge this explanation") {
                nonundoableExplanation = message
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

    var canUndo: Bool {
        canEdit && !hasDraft && (document.map { $0.revision > ($0.historyMetadata?.earliestUndoableRevision ?? 0) } ?? false)
    }

    func undo() async {
        guard canUndo, let row, let doc = document else { return }
        let token = generation
        isSaving = true; errorMessage = nil
        do {
            let intent = try ScarecrowRecordingIntent.undo(revision: doc.revision, source: doc.sourceSHA256)
            let receipt = try await undoOperation(row.canonicalDirectoryName, doc.revision, doc.sourceSHA256)
            guard receipt.requestDigest == intent else { throw ScarecrowBridgeClientError.invalidFrame }
            let loaded = try await load(row.canonicalDirectoryName)
            guard token == generation else { return }
            guard loaded.sessionID == row.canonicalDirectoryName, loaded.revision >= receipt.revision,
                  loaded.sourceSHA256 == receipt.sourceSHA256,
                  loaded.receipts.contains(where: { $0.mutationID == receipt.mutationID && $0.ok && $0.requestDigest == intent })
            else { throw ScarecrowBridgeClientError.invalidFrame }
            document = loaded
            await reloadSummaryVersions()
        } catch {
            guard token == generation else { return }
            errorMessage = "Undo outcome needs reconciliation. Reload before another change. \(error.localizedDescription)"
            // Disable further writes until an explicit document reread.
            document = nil
        }
        if token == generation { isSaving = false }
    }

}

extension ScarecrowRecordingDetailViewModel {
    typealias InlineOperation = ([String: Any]) async throws -> ScarecrowHumanDraftResult

    struct InlineRequest {
        let nonce = UUID()
        let operation: String
        let sequence: Int
        let payload: [String: Any]
        let text: String
    }

    struct InlineDraft {
        let identity: UUID
        let address: String
        let kind: String
        let entryID: String?
        let intentID: String
        let revision: Int
        let source: String
        let input: String
        let entryDigest: String?
        let entry: ScarecrowRecordingEntry?
        var text: String
        var initialText: String
        var durableText: String?
        var sequence: Int
        var hasSent = false
        var binding: [String: Any]?
        var requestDigest: String?
        var pending: InlineRequest?
        var inFlight = false
        var wantsSeal = false
        var blocked = false
        var explanation: String?
    }

    func configureInline(client: ScarecrowRecordingDocumentClient) {
        inlineOperation = { wire in
            guard let draft = wire["human_draft"] as? [String: Any],
                  let operation = (draft["operation"] as? String).flatMap(ScarecrowHumanDraftOperation.init(rawValue:)),
                  let address = wire["session_id"] as? String, let intent = draft["intent_id"] as? String,
                  let sequence = draft["draft_sequence"] as? Int, let revision = wire["expected_revision"] as? Int,
                  let source = wire["expected_source_sha256"] as? String else { throw ScarecrowBridgeClientError.invalidFrame }
            return try await client.humanDraft(sessionID: address, operation: operation, intentID: intent,
                draftSequence: sequence, expectedRevision: revision, expectedSourceSHA256: source,
                kind: draft["kind"] as? String, payload: draft["payload"] as? [String: Any],
                expectedInputDigest: draft["expected_input_digest"] as? String,
                acknowledgeNonundoable: wire["acknowledge_nonundoable"] as? Bool ?? false)
        }
    }

    var inlineCanType: Bool {
        guard let doc = document else { return false }
        return row?.processingState == .complete && !doc.isReadOnly && !doc.hasConflict
            && !isLoading && !isSaving && !isSelectingSummaryVersion && !hasPendingSummarySelection
    }

    func beginInline(kind: String, text: String, entry: ScarecrowRecordingEntry? = nil) {
        if let draft = inlineDraft {
            guard draft.kind != kind || draft.entryID != entry?.id else { return }
            pendingInlineTarget = (kind, text, entry)
            Task { await flushInline(seal: true) }
            return
        }
        guard inlineDraft == nil, canEdit, inlineOperation != nil,
              let doc = document, let input = doc.inputDigest, let row else { return }
        let address = row.canonicalDirectoryName
        let sequence = (inlineSequences[draftKey(address)] ?? 0) + 1
        inlineDraft = InlineDraft(identity: UUID(), address: address, kind: kind, entryID: entry?.id,
            intentID: "human-\(sequence)-\(UUID().uuidString.lowercased())", revision: doc.revision,
            source: doc.sourceSHA256, input: input, entryDigest: entry?.sourceDigest, entry: entry,
            text: text, initialText: text, sequence: sequence - 1)
        inlineStatus = nil
        cacheInline()
    }

    func beginInlineNote(tag: String = "NOTE") {
        guard canEdit, let doc = document else { return }
        let entry = ScarecrowRecordingEntry(id: "sidecar_note_\(UUID().uuidString)", lineIndex: -1,
            sourceDigest: "", entryType: "note", source: "sidecar", elapsed: doc.entries.last?.elapsed ?? 0,
            timestamp: ISO8601DateFormatter().string(from: Date()), text: "", originalText: "", tag: tag,
            isSidecarAddition: true)
        beginInline(kind: "transcript", text: "", entry: entry)
    }

    func setInlineText(_ text: String) {
        guard inlineCanType, inlineDraft != nil else { return }
        inlineDraft?.text = text
        if inlineDraft?.explanation != nil {
            inlineDraft?.pending = nil; inlineDraft?.blocked = false; inlineDraft?.explanation = nil
            inlineDraft?.wantsSeal = true
        }
        inlineStatus = inlineDraft?.blocked == true ? "Draft retained · action required" : "Unsaved changes"
        cacheInline()
        scheduleInlineSave()
    }

    func scheduleInlineSave() {
        inlineDebounce?.cancel()
        guard let identity = inlineDraft?.identity, inlineDraft?.blocked == false else { return }
        inlineDebounce = Task { [weak self] in
            do { try await Task.sleep(for: .milliseconds(450)) } catch { return }
            guard let self, self.inlineDraft?.identity == identity else { return }
            await self.flushInline()
        }
    }

    func suspendInlineEditing() {
        pendingInlineTarget = nil
        inlineDebounce?.cancel(); inlineDebounce = nil
        cacheInline()
    }

    func cacheInline() {
        guard let draft = inlineDraft else { return }
        inlineDrafts[draftKey(draft.address)] = draft
    }

    /// Rehydrate identity from the payload-free descriptor, never mint a replacement nonce.
    func restoreInlineDraft(_ doc: ScarecrowRecordingDocument) {
        guard let durable = doc.humanDraft else {
            if inlineDraft != nil { inlineStatus = "Unsaved changes" }
            return
        }
        let key = draftKey(doc.sessionID)
        inlineSequences[key] = max(inlineSequences[key] ?? 0, durable.sequence)
        guard ["saved", "sealing"].contains(durable.state) else {
            if inlineDraft?.intentID == durable.intentID { inlineDraft = nil; inlineDrafts.removeValue(forKey: key) }
            return
        }
        let binding = durable.binding
        guard binding["recording_id"] as? String == doc.sessionID,
              let revision = recordingWireInteger(binding["revision"]),
              let source = binding["source_sha256"] as? String,
              let input = binding["input_digest"] as? String else { return }
        if var existing = inlineDraft, existing.intentID == durable.intentID {
            existing.sequence = max(existing.sequence, durable.sequence)
            existing.binding = binding; existing.requestDigest = durable.requestDigest
            // A reread can prove an unknown save without replacing newer unsent text.
            if let pending = existing.pending, pending.operation == "save",
               pending.sequence == durable.sequence,
               (try? ScarecrowRecordingIntent.digest(pending.payload)) == durable.payloadDigest {
                existing.durableText = pending.text; existing.pending = nil; existing.blocked = false; existing.inFlight = false
            }
            existing.explanation = durable.capacityExplanation
            if durable.capacityExplanation != nil { existing.blocked = true }
            inlineDraft = existing; inlineStatus = existing.explanation ?? (existing.inFlight ? "Saving…" : existing.text == existing.durableText ? "Saved" : "Unsaved changes")
            cacheInline(); return
        }
        let entry = durable.kind == "transcript" && durable.targetEntryIDs.count == 1
            ? doc.entries.first { $0.id == durable.targetEntryIDs[0] } : nil
        // Transcript recovery keeps all effective edits; no payload is needed on a seal.
        let text = durable.kind == "transcript" ? (entry?.text ?? doc.correctedText)
            : durable.kind == "tasks" ? Self.taskLines(doc.summaryText ?? "").joined(separator: "\n") : Self.summaryBody(doc.summaryText ?? "")
        inlineDraft = InlineDraft(identity: UUID(), address: doc.sessionID, kind: durable.kind,
            entryID: entry?.id, intentID: durable.intentID, revision: revision, source: source,
            input: input, entryDigest: entry?.sourceDigest, entry: entry, text: text, initialText: text, durableText: text,
            sequence: durable.sequence, hasSent: true, binding: binding, requestDigest: durable.requestDigest, blocked: durable.state == "sealing" || durable.capacityExplanation != nil, explanation: durable.capacityExplanation)
        inlineStatus = durable.capacityExplanation ?? (durable.state == "sealing" ? "Draft retained · reconcile pending edit" : "Saved")
        cacheInline()
    }

    /// Match the canonical action_items() section and checkbox grammar.
    static func taskLines(_ summary: String) -> [String] {
        let pattern = #"(?ms)^## Action Items\n(.*?)(?=^## |\n---\n|\z)"#
        guard let expression = try? NSRegularExpression(pattern: pattern),
              let match = expression.firstMatch(in: summary, range: NSRange(summary.startIndex..., in: summary)),
              let range = Range(match.range(at: 1), in: summary) else { return [] }
        return summary[range].components(separatedBy: .newlines).compactMap { line in
            let value = line.trimmingCharacters(in: .whitespacesAndNewlines)
            guard ["- [ ]", "- [x]", "- [X]"].contains(where: value.hasPrefix) else { return nil }
            return String(value.dropFirst(5)).trimmingCharacters(in: .whitespacesAndNewlines)
        }
    }

    func inlinePayload(_ draft: InlineDraft) -> [String: Any] {
        switch draft.kind {
        case "summary": return ["text": draft.text]
        case "tasks": return ["tasks": draft.text.components(separatedBy: .newlines).filter { !$0.trimmingCharacters(in: .whitespaces).isEmpty }]
        default:
            let entry = draft.entry
            return ["edits": [ScarecrowRecordingEntryEdit(entryID: draft.entryID ?? "", expectedDigest: draft.entryDigest,
                text: draft.text, tag: entry?.tag, entryType: entry?.entryType,
                elapsed: entry?.isSidecarAddition == true ? entry?.elapsed : nil,
                timestamp: entry?.isSidecarAddition == true ? entry?.timestamp : nil,
                source: entry?.isSidecarAddition == true ? entry?.source : nil).toDictionary]]
        }
    }

    func flushInline(seal: Bool = false) async {
        inlineDebounce?.cancel(); inlineDebounce = nil
        guard var draft = inlineDraft else { return }
        if seal { draft.wantsSeal = true; inlineDraft = draft; cacheInline() }
        guard !draft.inFlight, !draft.blocked else { return }
        if !draft.hasSent && draft.text == draft.initialText {
            if seal { escapeInline() }
            return
        }
        if draft.durableText != draft.text {
            let request = InlineRequest(operation: "save", sequence: draft.sequence + 1,
                payload: inlinePayload(draft), text: draft.text)
            await sendInline(request)
        } else if draft.wantsSeal {
            await sendInline(.init(operation: "seal", sequence: draft.sequence, payload: [:], text: draft.text))
        }
    }

    /// Escape only discards text that has never been sent or durably persisted.
    func escapeInline() {
        guard let draft = inlineDraft else { return }
        inlineDebounce?.cancel(); inlineDebounce = nil
        if !draft.hasSent && draft.pending == nil && !draft.inFlight {
            inlineDrafts.removeValue(forKey: draftKey(draft.address)); inlineDraft = nil; inlineStatus = nil
            activatePendingInline()
        } else if !draft.inFlight, draft.pending == nil, let durableText = draft.durableText, draft.text != durableText {
            inlineDraft?.text = durableText; cacheInline()
            inlineStatus = "Unsent text cancelled. Saved changes remain available to Undo."
        } else {
            inlineStatus = "Changes were sent or saved. Finish the edit, then use Undo."
        }
    }

    func activatePendingInline() {
        guard inlineDraft == nil, let target = pendingInlineTarget else { return }
        pendingInlineTarget = nil
        let entry = document?.entries.first { $0.id == target.entry?.id }
        beginInline(kind: target.kind, text: entry?.text ?? target.text, entry: entry)
    }

    func retryInline(acknowledge: Bool = false) async {
        guard var draft = inlineDraft, !draft.inFlight else { return }
        guard !acknowledge || draft.explanation != nil else { return }
        draft.blocked = false; inlineDraft = draft; cacheInline()
        let request = draft.pending ?? InlineRequest(operation: "seal", sequence: draft.sequence, payload: [:], text: draft.durableText ?? draft.text)
        await sendInline(request, acknowledge: acknowledge)
    }

    func cancelInlineTransaction() async {
        guard let draft = inlineDraft, !draft.inFlight, draft.hasSent else { escapeInline(); return }
        // Unknown save/publication must be reconciled before a cancellation can be claimed.
        guard draft.pending == nil || draft.explanation != nil else {
            inlineStatus = "Reload or retry the pending edit before cancelling."; return
        }
        await sendInline(.init(operation: "cancel", sequence: draft.sequence, payload: [:], text: draft.text))
    }

    func sendInline(_ request: InlineRequest, acknowledge: Bool = false) async {
        guard var draft = inlineDraft, !draft.inFlight, let operation = inlineOperation else { return }
        let key = draftKey(draft.address), identity = draft.identity, selection = generation
        draft.pending = request; draft.hasSent = true; draft.inFlight = true; draft.explanation = nil
        inlineDraft = draft; cacheInline(); inlineStatus = request.operation == "save" ? "Saving…" : "Finishing edit…"
        var human: [String: Any] = ["operation": request.operation, "intent_id": draft.intentID, "draft_sequence": request.sequence]
        if request.operation == "save" {
            human["kind"] = draft.kind; human["payload"] = request.payload; human["expected_input_digest"] = draft.input
        }
        let wire: [String: Any] = ["session_id": draft.address, "expected_revision": draft.revision,
            "expected_source_sha256": draft.source, "human_draft": human, "acknowledge_nonundoable": acknowledge]
        do {
            let raw = try await operation(wire)
            guard var current = inlineDrafts[key], current.identity == identity, current.pending?.nonce == request.nonce else { return }
            if request.operation == "save" {
                guard case .draft(let descriptor) = raw, descriptor.intentID == draft.intentID,
                      descriptor.sequence == request.sequence, descriptor.kind == draft.kind, descriptor.state == "saved",
                      descriptor.binding["recording_id"] as? String == draft.address,
                      recordingWireInteger(descriptor.binding["revision"]) == draft.revision,
                      descriptor.binding["source_sha256"] as? String == draft.source,
                      descriptor.binding["input_digest"] as? String == draft.input,
                      descriptor.payloadDigest == (try ScarecrowRecordingIntent.digest(request.payload)),
                      descriptor.requestDigest == (try ScarecrowRecordingIntent.digest(["binding": descriptor.binding,
                          "payload": request.payload, "draft_sequence": request.sequence])) else {
                    throw ScarecrowBridgeClientError.invalidFrame
                }
                current.sequence = descriptor.sequence; current.binding = descriptor.binding; current.requestDigest = descriptor.requestDigest
                current.durableText = request.text; current.pending = nil; current.inFlight = false; current.blocked = false
                inlineSequences[key] = descriptor.sequence; inlineDrafts[key] = current
                guard selection == generation, inlineDraft?.identity == identity else { return }
                inlineDraft = current; inlineStatus = current.text == request.text ? "Saved" : "Unsaved changes"
                if current.wantsSeal || current.text != request.text { await flushInline() }
            } else {
                var acceptedReceipt: ScarecrowRecordingMutationReceipt?
                if request.operation == "cancel", case .draft(let descriptor) = raw, descriptor.state == "cancelled" {
                    guard descriptor.intentID == draft.intentID, descriptor.sequence == draft.sequence else { throw ScarecrowBridgeClientError.invalidFrame }
                } else {
                    guard let digest = current.requestDigest,
                          case .receipt(let receipt) = raw, receipt.ok,
                          receipt.sessionID == draft.address, receipt.mutationID == draft.intentID,
                          receipt.revision == draft.revision + 1, receipt.sourceSHA256 == draft.source,
                          receipt.action == "human_" + draft.kind, receipt.requestDigest == digest else { throw ScarecrowBridgeClientError.invalidFrame }
                    acceptedReceipt = receipt
                }
                let loaded = try await load(draft.address)
                guard loaded.sessionID == draft.address, loaded.sourceSHA256 == draft.source else { throw ScarecrowBridgeClientError.invalidFrame }
                if let receipt = acceptedReceipt {
                    guard loaded.revision >= receipt.revision, loaded.receipts.contains(where: {
                        $0.mutationID == receipt.mutationID && $0.requestDigest == receipt.requestDigest && $0.ok
                    }) else { throw ScarecrowBridgeClientError.invalidFrame }
                }
                guard let latest = inlineDrafts[key], latest.identity == identity,
                      latest.pending?.nonce == request.nonce else { return }
                inlineDrafts.removeValue(forKey: key)
                guard selection == generation, inlineDraft?.identity == identity else { return }
                document = loaded; inlineDraft = nil; inlineStatus = acceptedReceipt == nil ? "Draft cancelled" : "Saved"
                if latest.text != request.text {
                    // A successful old seal cannot consume typing that happened while its reply was held.
                    let entry = loaded.entries.first { $0.id == latest.entryID }
                    let base = latest.kind == "transcript" ? (entry?.text ?? "") : Self.summaryBody(loaded.summaryText ?? "")
                    beginInline(kind: latest.kind, text: base, entry: entry)
                    setInlineText(latest.text)
                } else { activatePendingInline() }
            }
        } catch {
            guard var current = inlineDrafts[key], current.identity == identity, current.pending?.nonce == request.nonce else { return }
            current.inFlight = false; current.blocked = true
            if case ScarecrowBridgeClientError.commandFailed(let message, let code) = error,
               code == "document_capacity", message.contains("Acknowledge this explanation") {
                current.explanation = message
                if current.text != current.durableText {
                    // Definite capacity refusal precedes publication; persist newer text under the same intent.
                    current.pending = nil; current.blocked = false; current.explanation = nil
                }
            }
            inlineDrafts[key] = current
            guard selection == generation, inlineDraft?.identity == identity else { return }
            inlineDraft = current
            inlineStatus = current.explanation ?? "Draft retained · \(error.localizedDescription)"
            if !current.blocked { scheduleInlineSave() }
        }
    }

}
