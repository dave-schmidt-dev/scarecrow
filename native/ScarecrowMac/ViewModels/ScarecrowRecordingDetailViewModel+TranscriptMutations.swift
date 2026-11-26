import Foundation

extension ScarecrowRecordingDetailViewModel {
    func canCorrectSpeakers(_ entry: ScarecrowRecordingEntry) -> Bool {
        guard let row, let document, row.processingState == .complete,
              speakerSplitOperation != nil,
              !document.isReadOnly, !document.hasConflict,
              document.correctionStateAvailable, document.historyComplete,
              !document.sourceSHA256.isEmpty, !isLoading, !isSaving,
              draft.texts.isEmpty, draft.note.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
              draft.mutationID == nil, draft.speakerSplits.keys.allSatisfy({ $0 == entry.id }),
              !isSelectingSummaryVersion, !hasPendingSummarySelection,
              !needsSummarySelectionReload, inlineDraft == nil,
              entry.entryType == "transcript", !entry.isDeleted, !entry.isModified,
              !entry.isSidecarAddition, entry.text == entry.originalText,
              entry.sourceDigest.count == 64,
              entry.sourceDigest.allSatisfy({ "0123456789abcdef".contains($0) }),
              document.entries.contains(where: { $0.id == entry.id && $0 == entry }) else { return false }
        if let retained = draft.speakerSplits[entry.id],
           retained.sourceDigest != entry.sourceDigest || retained.sourceSHA256 != document.sourceSHA256 {
            return false
        }
        let words = ScarecrowSpeakerSplitCandidate.words(in: entry.originalText)
        guard !words.isEmpty else { return false }
        return entry.words.map { $0.map(\.text) == words } ?? true
    }

    /// Saves one source-bound assignment or word-boundary split and reloads the canonical projection.
    func correctSpeakers(_ entry: ScarecrowRecordingEntry, atWordBoundary boundary: Int?, speakers: [String]) async -> Bool {
        guard canCorrectSpeakers(entry), let row, let initial = document,
              let operation = speakerSplitOperation else { return false }
        let names = speakers.map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
        guard names.count == (boundary == nil ? 1 : 2), names.allSatisfy({ !$0.isEmpty && $0.unicodeScalars.count <= 80 }),
              Set(names.map { $0.lowercased() }).count == names.count else {
            errorMessage = "Enter one speaker name, or two different names for a split."
            return false
        }
        let words = ScarecrowSpeakerSplitCandidate.words(in: entry.originalText)
        if let boundary, boundary < 1 || boundary >= words.count {
            errorMessage = "Choose a boundary between two transcript words."
            return false
        }
        let item = ScarecrowRecordingSpeakerSplitItem(entryID: entry.id, expectedDigest: entry.sourceDigest,
            atWords: boundary.map { [$0] } ?? [], speakers: names)
        let token = generation, address = row.canonicalDirectoryName
        let baseRevision = initial.revision, sourceSHA256 = initial.sourceSHA256
        let currentNamespace = namespace, mutationID = UUID().uuidString
        var retainedDraft = draft
        retainedDraft.speakerSplits[entry.id] = .init(sourceDigest: entry.sourceDigest,
            sourceSHA256: sourceSHA256, boundary: boundary, speakers: names)
        draft = retainedDraft
        drafts[draftKey(address)] = retainedDraft
        let requestDigest: String
        do {
            requestDigest = try ScarecrowRecordingIntent.digest([
                "action": "speaker_split", "recording_id": address, "items": [item.toDictionary],
                "expected_revision": baseRevision, "source_sha256": sourceSHA256,
            ])
        } catch {
            errorMessage = "The speaker correction could not be prepared. Your choices are preserved."
            return false
        }
        isSaving = true; errorMessage = nil
        defer { if generation == token { isSaving = false } }
        var accepted = false
        do {
            let receipt = try await operation(address, mutationID, baseRevision, sourceSHA256, [item])
            accepted = true
            guard receipt.sessionID == address, receipt.mutationID == mutationID,
                  receipt.action == "speaker_split", receipt.revision == baseRevision + 1,
                  receipt.sourceSHA256 == sourceSHA256, receipt.ok,
                  receipt.requestDigest == requestDigest else { throw ScarecrowBridgeClientError.invalidFrame }
            let loaded = try await load(address)
            guard loaded.sessionID == address, loaded.sourceSHA256 == sourceSHA256,
                  loaded.revision >= receipt.revision,
                  loaded.receipts.contains(where: { $0.mutationID == mutationID && $0.ok && $0.requestDigest == requestDigest }),
                  let refreshedEntry = loaded.entries.first(where: { $0.id == entry.id }),
                  !loaded.speakerSplitParts(for: refreshedEntry).isEmpty else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            guard generation == token, self.row?.canonicalDirectoryName == address else { return false }
            var saved = draft
            saved.speakerSplits.removeValue(forKey: entry.id)
            draft = saved
            drafts[draftKey(address)] = saved
            if namespace == currentNamespace { scheduleVerifiedTranscriptSeal(address: address, document: loaded) }
            document = loaded
            await reloadSummaryVersions()
            return true
        } catch {
            guard generation == token, self.row?.canonicalDirectoryName == address else { return false }
            if accepted {
                document = nil
                errorMessage = "The speaker correction was accepted but could not be reconciled. Reload before editing or exporting. Your choices are preserved."
            } else if let bridgeError = error as? ScarecrowBridgeClientError,
                      case .unsupportedDocuments = bridgeError {
                errorMessage = "This recorder does not support saved speaker corrections. Your recording is unchanged and your choices are preserved."
            } else if let bridgeError = error as? ScarecrowBridgeClientError,
                      case .commandFailed(_, let code) = bridgeError, code == ScarecrowRecorderErrorCode.stale.rawValue {
                document = nil
                errorMessage = "The recording changed. Reload before trying again. Your choices are preserved."
            } else if let bridgeError = error as? ScarecrowBridgeClientError,
                      case .commandFailed(_, let code) = bridgeError,
                      let code, Self.definiteRejectionCodes.contains(code) {
                errorMessage = "The speaker correction was rejected. Your recording is unchanged and your choices are preserved. " + error.localizedDescription
            } else {
                document = nil
                errorMessage = "The speaker correction outcome needs reconciliation. Reload before editing or exporting. Your choices are preserved. " + error.localizedDescription
            }
            return false
        }
    }

    func discardSpeakerSplitDraft(entryID: String) {
        draft.speakerSplits.removeValue(forKey: entryID)
        if let row { drafts[draftKey(row.canonicalDirectoryName)] = draft }
    }

    func canRemoveTranscriptLine(_ entry: ScarecrowRecordingEntry) -> Bool {
        guard inlineCanType, !hasLegacyDraft, draft.speakerSplits.isEmpty,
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

    public var canBulkAssignSpeakers: Bool {
        guard let row, let document, row.processingState == .complete,
              bulkSpeakerAssignOperation != nil,
              !document.isReadOnly, !document.hasConflict,
              document.correctionStateAvailable, document.historyComplete,
              !document.sourceSHA256.isEmpty, !isLoading, !isSaving,
              inlineDraft == nil else { return false }
        return true
    }

    public func openBulkSpeakerAssignment(speaker: String? = nil) async {
        guard canBulkAssignSpeakers, let row, let document else { return }
        bulkSpeakerBaseRevision = document.revision
        bulkSpeakerBaseSourceSHA256 = document.sourceSHA256
        bulkSpeakerRequestedSpeaker = speaker
        bulkSpeakerPreviewEntries = []
        bulkSpeakerPreviewCursor = 0
        bulkSpeakerPreviewNextCursor = nil
        bulkSpeakerPreviewTotalCount = 0
        bulkSpeakerIneligibleIdentityCount = 0
        bulkSpeakerBoundProjectionDigest = nil
        bulkSpeakerSourceFilter = .all
        bulkSpeakerSelectedEntryIDs = []
        bulkSpeakerSelectedSourceDigests = [:]
        bulkSpeakerTargetName = speaker ?? ""
        isBulkSpeakerActive = true
        await loadBulkSpeakerPreviewPage(cursor: 0)
    }

    public func loadNextBulkSpeakerPage() async {
        guard let cursor = bulkSpeakerPreviewNextCursor else { return }
        await loadBulkSpeakerPreviewPage(cursor: cursor)
    }

    public func loadPreviousBulkSpeakerPage() async {
        guard bulkSpeakerPreviewCursor > 0 else { return }
        await loadBulkSpeakerPreviewPage(
            cursor: max(0, bulkSpeakerPreviewCursor - 50)
        )
    }

    private func loadBulkSpeakerPreviewPage(cursor: Int) async {
        guard !isSaving,
              let row,
              let document,
              let baseRevision = bulkSpeakerBaseRevision,
              let sourceSHA256 = bulkSpeakerBaseSourceSHA256,
              let previewOp = bulkSpeakerPreviewOperation else { return }
        let address = row.canonicalDirectoryName
        guard document.revision == baseRevision,
              document.sourceSHA256 == sourceSHA256 else {
            self.document = nil
            errorMessage = "The recording changed. Reload before trying again."
            return
        }

        let token = generation
        let expectedDigest = bulkSpeakerBoundProjectionDigest
        isSaving = true
        errorMessage = nil
        defer { if generation == token { isSaving = false } }

        do {
            let result = try await previewOp(
                address,
                baseRevision,
                sourceSHA256,
                expectedDigest,
                bulkSpeakerRequestedSpeaker,
                cursor,
                50
            )
            guard
                result["recording_id"] as? String == address,
                result["revision"] as? Int == baseRevision,
                result["source_sha256"] as? String == sourceSHA256,
                let projectionDigest = result["projection_digest"] as? String,
                projectionDigest.utf8.count == 64,
                let totalCount = result["total_count"] as? Int,
                totalCount >= 0,
                let ineligibleCount = result["ineligible_identity_count"] as? Int,
                ineligibleCount >= 0,
                let resultCursor = result["cursor"] as? Int,
                resultCursor == cursor,
                let entries = result["entries"] as? [[String: Any]],
                entries.count <= 50,
                cursor + entries.count <= totalCount
            else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            if let expectedDigest, expectedDigest != projectionDigest {
                throw ScarecrowBridgeClientError.commandFailed(
                    "The recording changed. Reload before trying again.",
                    code: ScarecrowRecorderErrorCode.stale.rawValue
                )
            }
            if bulkSpeakerBoundProjectionDigest != nil,
               bulkSpeakerPreviewTotalCount != totalCount
                || (bulkSpeakerIneligibleIdentityCount != ineligibleCount) {
                throw ScarecrowBridgeClientError.invalidFrame
            }

            var seenEntryIDs = Set<String>()
            for entry in entries {
                guard let entryID = entry["entry_id"] as? String,
                      !entryID.isEmpty,
                      seenEntryIDs.insert(entryID).inserted,
                      let source = entry["source"] as? String,
                      source == "mic" || source == "sys" else {
                    throw ScarecrowBridgeClientError.invalidFrame
                }
            }

            let nextValue = result["next_cursor"]
            let nextCursor: Int?
            if nextValue == nil || nextValue is NSNull {
                guard cursor + entries.count == totalCount else {
                    throw ScarecrowBridgeClientError.invalidFrame
                }
                nextCursor = nil
            } else if let next = nextValue as? Int {
                guard !entries.isEmpty,
                      next == cursor + entries.count,
                      next < totalCount else {
                    throw ScarecrowBridgeClientError.invalidFrame
                }
                nextCursor = next
            } else {
                throw ScarecrowBridgeClientError.invalidFrame
            }

            guard generation == token,
                  self.row?.canonicalDirectoryName == address else { return }
            bulkSpeakerPreviewEntries = entries
            bulkSpeakerPreviewCursor = cursor
            bulkSpeakerPreviewNextCursor = nextCursor
            bulkSpeakerPreviewTotalCount = totalCount
            bulkSpeakerIneligibleIdentityCount = ineligibleCount
            bulkSpeakerBoundProjectionDigest = projectionDigest
        } catch {
            guard generation == token,
                  self.row?.canonicalDirectoryName == address else { return }
            if let bridgeError = error as? ScarecrowBridgeClientError,
               case .commandFailed(_, let code) = bridgeError,
               code == ScarecrowRecorderErrorCode.stale.rawValue {
                self.document = nil
                errorMessage = "The recording changed. Reload before trying again."
            } else {
                errorMessage = "Could not load speaker utterances: " + error.localizedDescription
            }
        }
    }

    public func closeBulkSpeakerAssignment() {
        isBulkSpeakerActive = false
        bulkSpeakerPreviewEntries = []
        bulkSpeakerPreviewCursor = 0
        bulkSpeakerPreviewNextCursor = nil
        bulkSpeakerPreviewTotalCount = 0
        bulkSpeakerIneligibleIdentityCount = 0
        bulkSpeakerSourceFilter = .all
        bulkSpeakerSelectedEntryIDs = []
        bulkSpeakerSelectedSourceDigests = [:]
        bulkSpeakerBoundProjectionDigest = nil
        bulkSpeakerBaseRevision = nil
        bulkSpeakerBaseSourceSHA256 = nil
        bulkSpeakerRequestedSpeaker = nil
        bulkSpeakerTargetName = ""
    }

    public func commitBulkSpeakerAssignment() async -> Bool {
        guard canBulkAssignSpeakers, let row, let initial = document,
              let assignOp = bulkSpeakerAssignOperation else { return false }
        guard bulkSpeakerBaseRevision == initial.revision,
              bulkSpeakerBaseSourceSHA256 == initial.sourceSHA256 else {
            self.document = nil
            errorMessage = "The recording changed. Reload before trying again."
            return false
        }
        let cleanName = bulkSpeakerTargetName.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !cleanName.isEmpty, cleanName.unicodeScalars.count <= 80 else {
            errorMessage = "Enter a valid speaker name (up to 80 characters)."
            return false
        }
        let selectedIDs = bulkSpeakerSelectedEntryIDs.sorted()
        guard let selectedItems = bulkSpeakerSelectionItems(for: bulkSpeakerSelectedEntryIDs),
              bulkSpeakerSelectionSize(bulkSpeakerSelectedEntryIDs) <= Self.maxBulkSpeakerSelectionBytes else {
            errorMessage = "These lines exceed the safe request size. Select fewer lines."
            return false
        }
        guard !selectedIDs.isEmpty else {
            errorMessage = "Select at least one transcript line to assign."
            return false
        }
        guard let boundDigest = bulkSpeakerBoundProjectionDigest else {
            errorMessage = "Preview is missing bound projection digest. Reload before trying again."
            return false
        }

        let token = generation
        let address = row.canonicalDirectoryName
        let baseRevision = initial.revision
        let sourceSHA256 = initial.sourceSHA256
        let mutationID = UUID().uuidString
        let currentNamespace = namespace

        let sortedIDs = selectedIDs.sorted()
        let requestDigest: String
        do {
            requestDigest = try ScarecrowRecordingIntent.digest([
                "action": "bulk_assign_speakers",
                "recording_id": address,
                "name": cleanName,
                "entry_ids": sortedIDs,
                "selected_items": selectedItems,
                "expected_revision": baseRevision,
                "expected_source_sha256": sourceSHA256,
                "expected_projection_digest": boundDigest,
            ])
        } catch {
            errorMessage = "The bulk speaker assignment could not be prepared."
            return false
        }

        isSaving = true
        errorMessage = nil
        defer { if generation == token { isSaving = false } }
        var accepted = false

        do {
            let receipt = try await assignOp(
                address, cleanName, selectedItems, baseRevision, sourceSHA256, boundDigest, mutationID
            )
            accepted = true
            guard receipt.sessionID == address, receipt.mutationID == mutationID,
                  receipt.revision == baseRevision + 1,
                  receipt.sourceSHA256 == sourceSHA256, receipt.ok,
                  receipt.requestDigest == requestDigest else {
                throw ScarecrowBridgeClientError.invalidFrame
            }

            let loaded = try await load(address)
            guard loaded.sessionID == address, loaded.sourceSHA256 == sourceSHA256,
                  loaded.revision >= receipt.revision,
                  loaded.receipts.contains(where: { $0.mutationID == mutationID && $0.ok && $0.requestDigest == requestDigest }) else {
                throw ScarecrowBridgeClientError.invalidFrame
            }

            guard generation == token, self.row?.canonicalDirectoryName == address else { return false }
            if namespace == currentNamespace { scheduleVerifiedTranscriptSeal(address: address, document: loaded) }
            document = loaded
            await reloadSummaryVersions()
            closeBulkSpeakerAssignment()
            return true
        } catch {
            guard generation == token, self.row?.canonicalDirectoryName == address else { return false }
            if accepted {
                document = nil
                errorMessage = "The bulk speaker assignment was accepted but could not be reconciled. Reload before editing or exporting."
            } else if let bridgeError = error as? ScarecrowBridgeClientError,
                      case .commandFailed(_, let code) = bridgeError, code == ScarecrowRecorderErrorCode.stale.rawValue {
                document = nil
                errorMessage = "The recording changed. Reload before trying again."
            } else if let bridgeError = error as? ScarecrowBridgeClientError,
                      case .commandFailed(let msg, _) = bridgeError, msg.contains("reload") {
                document = nil
                errorMessage = "The recording changed. Reload before trying again."
            } else {
                errorMessage = "Bulk speaker assignment failed: " + error.localizedDescription
            }
            return false
        }
    }
}
