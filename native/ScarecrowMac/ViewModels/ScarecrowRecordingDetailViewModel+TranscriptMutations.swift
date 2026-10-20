import Foundation

extension ScarecrowRecordingDetailViewModel {
    func canRemoveTranscriptLine(_ entry: ScarecrowRecordingEntry) -> Bool {
        guard inlineCanType, !hasLegacyDraft,
              document?.correctionStateAvailable == true, document?.historyComplete == true,
              !(document?.sourceSHA256.isEmpty ?? true),
              inlineDraft.map({ !$0.inFlight && !$0.blocked && $0.pending == nil }) ?? true,
              entry.entryType == "transcript", !entry.isDeleted,
              document?.entries.contains(where: { $0.id == entry.id && !$0.isDeleted }) == true else {
            return false
        }
        return true
    }

    /// Removes a transcript entry only after its current inline transaction is settled.
    func removeTranscriptLine(_ entry: ScarecrowRecordingEntry) async {
        guard canRemoveTranscriptLine(entry), let row, let initial = document else { return }
        let token = generation
        let address = row.canonicalDirectoryName
        let initialRevision = initial.revision
        let sourceSHA256 = initial.sourceSHA256
        let entryID = entry.id
        let sourceDigest = entry.sourceDigest
        let hadInlineDraft = inlineDraft != nil
        let currentNamespace = namespace

        if hadInlineDraft { await sealOpenInlineDraft() }

        guard generation == token, self.row?.canonicalDirectoryName == address,
              inlineDraft == nil, draft.mutationID == nil,
              let currentDocument = document,
              currentDocument.sessionID == address,
              currentDocument.sourceSHA256 == sourceSHA256,
              currentDocument.revision >= initialRevision,
              currentDocument.revision <= initialRevision + (hadInlineDraft ? 1 : 0),
              let currentEntry = currentDocument.entries.first(where: { $0.id == entryID }),
              currentEntry.entryType == "transcript", !currentEntry.isDeleted,
              currentEntry.sourceDigest == sourceDigest else {
            errorMessage = "The recording changed. Your edit is preserved; reload before removing this line."
            return
        }

        let edit = ScarecrowRecordingEntryEdit(entryID: entryID,
            expectedDigest: currentEntry.sourceDigest, text: currentEntry.text, isDeleted: true,
            tag: currentEntry.tag, entryType: currentEntry.entryType, elapsed: currentEntry.elapsed,
            timestamp: currentEntry.timestamp, source: currentEntry.source, speaker: currentEntry.speaker)
        let mutationID = UUID().uuidString
        guard let requestDigest = try? ScarecrowRecordingIntent.edit([edit],
            revision: currentDocument.revision, source: sourceSHA256) else { return }

        isSaving = true
        errorMessage = nil
        var accepted = false
        do {
            let receipt = try await self.edit(address, mutationID, currentDocument.revision, sourceSHA256, [edit])
            accepted = true
            guard receipt.sessionID == address, receipt.mutationID == mutationID,
                  receipt.action == "edit", receipt.revision == currentDocument.revision + 1,
                  receipt.sourceSHA256 == sourceSHA256, receipt.ok,
                  receipt.requestDigest == requestDigest else {
                throw ScarecrowBridgeClientError.invalidFrame
            }

            let loaded = try await load(address)
            guard loaded.sessionID == address, loaded.sourceSHA256 == sourceSHA256,
                  loaded.revision >= receipt.revision,
                  loaded.receipts.contains(where: {
                      $0.mutationID == mutationID && $0.ok && $0.requestDigest == requestDigest
                  }),
                  loaded.entries.first(where: { $0.id == entryID })?.isDeleted == true else {
                throw ScarecrowBridgeClientError.invalidFrame
            }

            if namespace == currentNamespace {
                scheduleVerifiedTranscriptSeal(address: address, document: loaded)
            }
            guard generation == token, self.row?.canonicalDirectoryName == address else { return }
            document = loaded
            await reloadSummaryVersions()
        } catch {
            guard generation == token, self.row?.canonicalDirectoryName == address else { return }
            if accepted {
                document = nil
                errorMessage = "Removal was accepted but could not be reconciled. Reload before editing or exporting."
            } else if let bridgeError = error as? ScarecrowBridgeClientError,
                      case .commandFailed(_, let code) = bridgeError,
                      let code, Self.definiteRejectionCodes.contains(code) {
                errorMessage = "The line could not be removed. Your recording remains unchanged. " + error.localizedDescription
            } else {
                document = nil
                errorMessage = "Removal outcome needs reconciliation. Reload before editing or exporting. " + error.localizedDescription
            }
        }
        if generation == token { isSaving = false }
    }
}
