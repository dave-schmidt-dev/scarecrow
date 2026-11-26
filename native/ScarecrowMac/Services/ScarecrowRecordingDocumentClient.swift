import Foundation
import Darwin

/// Swift client for archive recording document operations over the bridge.
@MainActor
public final class ScarecrowRecordingDocumentClient {
    public let bridge: any ScarecrowBridgeServing
    public let recordingsDirectory: URL

    public init(bridge: any ScarecrowBridgeServing, recordingsDirectory: URL) {
        self.bridge = bridge
        self.recordingsDirectory = recordingsDirectory
    }

    /// Load the revisioned document by aggregating all paged entries.
    /// Falls back to read-only state if the peer lacks document support and no sidecar exists.
    public func loadDocument(
        sessionID: String,
        byteBudget: Int = 120_000,
        maxEntries: Int = 50_000
    ) async throws -> ScarecrowRecordingDocument {
        var currentCursor: Int? = 0
        var allEntries: [ScarecrowRecordingEntry] = []
        var allHistory: [ScarecrowRecordingHistoryEntry] = []
        var allReceipts: [ScarecrowRecordingMutationReceipt] = []
        var allRecoveredIntervals: [ScarecrowRecoveredInterval] = []
        var retained: [[String: Any]] = []
        var summaryChunks: [String] = []
        var totalBytes = 0
        var pageCount = 0
        var initialDoc: ScarecrowRecordingDocument? = nil
        var expectedRevision: Int? = nil
        var expectedSourceSHA: String? = nil

        while let cursor = currentCursor {
            let requestID = UUID().uuidString
            var payload: [String: Any] = [
                "session_id": sessionID,
                "cursor": cursor,
                "byte_budget": byteBudget,
            ]

            if let revision = expectedRevision, let source = expectedSourceSHA {
                payload["expected_revision"] = revision
                payload["expected_source_sha256"] = source
            }
            pageCount += 1
            guard pageCount <= 5000 else { throw ScarecrowBridgeClientError.invalidFrame }
            let response: ScarecrowRecordingDocumentResponse
            do {
                response = try await bridge.sendDocumentCommand(
                    name: "recording_document",
                    payload: payload,
                    requestID: requestID
                )
            } catch let error as ScarecrowBridgeClientError {
                if case .unsupportedDocuments = error {
                    return try loadLocalReadOnlyDocument(sessionID: sessionID)
                }
                throw error
            }

            guard response.requestID == requestID, response.command == "recording_document" else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            if !response.ok {
                throw ScarecrowBridgeClientError.commandFailed(response.error ?? "Failed to load document", code: response.errorCode)
            }

            let dict = response.payloadDictionary
            guard let doc = ScarecrowRecordingDocument.fromPayload(dict), doc.sessionID == sessionID else {
                throw ScarecrowBridgeClientError.invalidFrame
            }

            if let rev = expectedRevision, doc.revision != rev {
                throw ScarecrowBridgeClientError.commandFailed("Document revision changed during pagination")
            }
            if let sha = expectedSourceSHA, doc.sourceSHA256 != sha {
                throw ScarecrowBridgeClientError.commandFailed("Document source hash changed during pagination")
            }
            if expectedRevision == nil {
                expectedRevision = doc.revision
                expectedSourceSHA = doc.sourceSHA256
                initialDoc = doc
            }

            totalBytes += response.payloadData.count
            guard totalBytes <= 20 * 1024 * 1024 else {
                throw ScarecrowBridgeClientError.commandFailed("Document exceeds safe memory budget")
            }
            if let first = initialDoc {
                guard doc.hasConflict == first.hasConflict, doc.isReadOnly == first.isReadOnly,
                      doc.conflictReason == first.conflictReason, doc.historyMetadata == first.historyMetadata,
                      doc.projectionDigest == first.projectionDigest, doc.mappingDigest == first.mappingDigest,
                      doc.inputDigest == first.inputDigest, doc.selectedSummaryVersionID == first.selectedSummaryVersionID,
                      doc.selectedSummaryInputDigest == first.selectedSummaryInputDigest,
                      doc.selectedSummaryStale == first.selectedSummaryStale,
                      doc.documentVersion == first.documentVersion,
                      doc.participantMetadata == first.participantMetadata,
                      doc.featureMetadataData == first.featureMetadataData, doc.humanDraft == first.humanDraft,
                      doc.recoveredIntervalsIdentity == first.recoveredIntervalsIdentity else { throw ScarecrowBridgeClientError.invalidFrame }
            }
            allEntries.append(contentsOf: doc.entries)
            allRecoveredIntervals.append(contentsOf: doc.recoveredIntervals)
            guard allRecoveredIntervals.count <= 512,
                  Set(allRecoveredIntervals.map(\.intervalID)).count == allRecoveredIntervals.count else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            allHistory.append(contentsOf: doc.history)
            allReceipts.append(contentsOf: doc.receipts)
            retained.append(contentsOf: dict["retained_corrections"] as? [[String: Any]] ?? [])
            if let chunks = dict["summary_chunks"] as? [String] { summaryChunks.append(contentsOf: chunks) }
            if allEntries.count > maxEntries {
                throw ScarecrowBridgeClientError.commandFailed("Document entries exceeded safe capacity limit")
            }

            let hasMore = dict["has_more"] as? Bool ?? false
            if hasMore {
                guard let next = recordingWireInteger(dict["next_cursor"]) else {
                    throw ScarecrowBridgeClientError.invalidFrame
                }
                if next <= cursor {
                    throw ScarecrowBridgeClientError.invalidFrame
                }
                currentCursor = next
            } else {
                currentCursor = nil
            }
        }

        guard let base = initialDoc else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        if let metadata = base.historyMetadata {
            guard allHistory.count == metadata.retainedCount,
                  allHistory.map(\.revision) == Array((metadata.baseRevision + 1)..<(base.revision + 1))
            else { throw ScarecrowBridgeClientError.invalidFrame }
        }
        return ScarecrowRecordingDocument(
            sessionID: base.sessionID,
            sourceSHA256: base.sourceSHA256,
            revision: base.revision,
            entries: allEntries,
            history: allHistory,
            receipts: allReceipts,
            retainedCorrectionsData: try JSONSerialization.data(withJSONObject: retained),
            hasConflict: base.hasConflict,
            conflictReason: base.conflictReason,
            summaryText: summaryChunks.isEmpty ? base.summaryText : summaryChunks.joined(),
            isReadOnly: base.isReadOnly,
            nextCursor: nil,
            hasMore: false,
            historyMetadata: base.historyMetadata,
            projectionDigest: base.projectionDigest, mappingDigest: base.mappingDigest,
            inputDigest: base.inputDigest, selectedSummaryVersionID: base.selectedSummaryVersionID,
            selectedSummaryInputDigest: base.selectedSummaryInputDigest,
            selectedSummaryStale: base.selectedSummaryStale,
            documentVersion: base.documentVersion, participantMetadata: base.participantMetadata,
            featureMetadataData: base.featureMetadataData, humanDraft: base.humanDraft,
            recoveredIntervals: allRecoveredIntervals,
            recoveredIntervalsIdentity: base.recoveredIntervalsIdentity
        )
    }

    /// Autosave and transaction disposition share the existing correlated document transport.
    public func humanDraft(sessionID: String, operation: ScarecrowHumanDraftOperation,
                           intentID: String, draftSequence: Int, expectedRevision: Int,
                           expectedSourceSHA256: String, kind: String? = nil,
                           payload: [String: Any]? = nil, expectedInputDigest: String? = nil,
                           acknowledgeNonundoable: Bool = false) async throws -> ScarecrowHumanDraftResult {
        var draft: [String: Any] = ["operation": operation.rawValue, "intent_id": intentID,
                                    "draft_sequence": draftSequence]
        if operation == .save {
            guard let kind, let payload, let expectedInputDigest else { throw ScarecrowBridgeClientError.invalidFrame }
            draft["kind"] = kind; draft["payload"] = payload; draft["expected_input_digest"] = expectedInputDigest
        }
        let requestID = UUID().uuidString
        let response = try await bridge.sendDocumentCommand(name: "recording_edit", payload: [
            "session_id": sessionID, "expected_revision": expectedRevision,
            "expected_source_sha256": expectedSourceSHA256, "human_draft": draft,
            "acknowledge_nonundoable": acknowledgeNonundoable], requestID: requestID)
        guard response.requestID == requestID, response.command == "recording_edit" else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        guard response.ok else {
            throw ScarecrowBridgeClientError.commandFailed(response.error ?? "Edit failed", code: response.errorCode)
        }
        let raw = response.payloadDictionary
        if let descriptor = ScarecrowRecordingHumanDraft.decode(raw) { return .draft(descriptor) }
        if let receipt = ScarecrowRecordingMutationReceipt.fromPayload(raw) { return .receipt(receipt) }
        throw ScarecrowBridgeClientError.invalidFrame
    }

    /// Read scoped voice labels from the Python canonical projection.
    public func readVoices(sessionID: String) async throws -> ScarecrowRecordingVoices {
        let response = try await bridge.sendDocumentCommand(name: "recording_voice_read",
            payload: ["recording_id": sessionID], requestID: UUID().uuidString)
        guard response.ok, let voices = ScarecrowRecordingVoices.fromPayload(response.payloadDictionary),
              voices.recordingID == sessionID else { throw ScarecrowBridgeClientError.invalidFrame }
        return voices
    }

    /// Human assignment only: Python validates exact run, segment and source membership.
    public func assignVoice(sessionID: String, runID: String, segmentID: String,
                            source: String, cluster: String, name: String, remember: Bool = true,
                            expectedRevision: Int, sourceSHA256: String, mutationID: String,
                            entryID: String? = nil, confirmWholeEntry: Bool = false,
                            libraryPersonID: String? = nil) async throws -> ScarecrowRecordingMutationReceipt {
        var payload: [String: Any] = ["recording_id": sessionID, "run_id": runID,
            "segment_id": segmentID, "source": source, "cluster_label": cluster,
            "name": name, "remember": remember, "expected_revision": expectedRevision,
            "expected_source_sha256": sourceSHA256, "mutation_id": mutationID,
            "confirm_whole_entry": confirmWholeEntry]
        if let entryID { payload["entry_id"] = entryID }
        if let libraryPersonID { payload["library_person_id"] = libraryPersonID }
        // Mirrors the Python assign_voice intent hashed into the receipt's request_digest.
        let expectedIntent = try ScarecrowRecordingIntent.digest(["action": "assign_voice",
            "recording_id": sessionID, "run_id": runID, "segment_id": segmentID, "source": source,
            "cluster_label": cluster, "name": name.trimmingCharacters(in: .whitespacesAndNewlines),
            "remember": remember, "entry_id": entryID ?? NSNull(), "confirm_whole_entry": confirmWholeEntry,
            "library_person_id": libraryPersonID ?? NSNull(), "source_sha256": sourceSHA256])
        let requestID = UUID().uuidString
        let response = try await bridge.sendDocumentCommand(name: "recording_voice_assign",
            payload: payload, requestID: requestID)
        guard response.requestID == requestID, response.command == "recording_voice_assign" else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        guard response.ok else {
            throw ScarecrowBridgeClientError.commandFailed(response.error ?? "Voice assignment failed", code: response.errorCode)
        }
        guard let receipt = ScarecrowRecordingMutationReceipt.fromPayload(response.payloadDictionary),
              receipt.mutationID == mutationID, receipt.sessionID == sessionID,
              receipt.ok, receipt.revision == expectedRevision + 1,
              receipt.sourceSHA256 == sourceSHA256, receipt.requestDigest == expectedIntent else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        return receipt
    }

    /// Preview matching whole-line entries for bulk speaker assignment.
    public func previewBulkSpeakerAssignment(sessionID: String, expectedRevision: Int? = nil,
                                            expectedSourceSHA256: String? = nil,
                                            expectedProjectionDigest: String? = nil,
                                            speaker: String? = nil,
                                            cursor: Int = 0,
                                            pageSize: Int = 50) async throws -> [String: Any] {
        var payload: [String: Any] = ["recording_id": sessionID, "cursor": cursor, "page_size": pageSize]
        if let expectedRevision { payload["expected_revision"] = expectedRevision }
        if let expectedSourceSHA256 { payload["expected_source_sha256"] = expectedSourceSHA256 }
        if let expectedProjectionDigest { payload["expected_projection_digest"] = expectedProjectionDigest }
        if let speaker { payload["speaker"] = speaker }
        let requestID = UUID().uuidString
        let response = try await bridge.sendDocumentCommand(name: "recording_voice_preview",
            payload: payload, requestID: requestID)
        guard response.requestID == requestID, response.command == "recording_voice_preview" else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        guard response.ok else {
            throw ScarecrowBridgeClientError.commandFailed(response.error ?? "Bulk speaker preview failed", code: response.errorCode)
        }
        return response.payloadDictionary
    }

    /// Commit recording-wide speaker assignment for explicitly selected entries.
    public func bulkAssignSpeakers(sessionID: String, name: String, items: [[String: String]],
                                   expectedRevision: Int, expectedSourceSHA256: String,
                                   expectedProjectionDigest: String,
                                   mutationID: String = UUID().uuidString) async throws -> ScarecrowRecordingMutationReceipt {
        let selectedItems = items.sorted {
            ($0["entry_id"] as? String ?? "") < ($1["entry_id"] as? String ?? "")
        }
        guard selectedItems.count == items.count,
              selectedItems.allSatisfy({
                  $0["entry_id"] != nil && $0["expected_digest"] != nil
              }) else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        let sortedIDs = selectedItems.compactMap { $0["entry_id"] as? String }
        let expectedIntent = try ScarecrowRecordingIntent.digest([
            "action": "bulk_assign_speakers",
            "recording_id": sessionID,
            "name": name.trimmingCharacters(in: .whitespacesAndNewlines),
            "entry_ids": sortedIDs,
            "selected_items": selectedItems,
            "expected_revision": expectedRevision,
            "expected_source_sha256": expectedSourceSHA256,
            "expected_projection_digest": expectedProjectionDigest,
        ])
        let payload: [String: Any] = [
            "recording_id": sessionID,
            "name": name,
            "entry_ids": selectedItems,
            "expected_revision": expectedRevision,
            "expected_source_sha256": expectedSourceSHA256,
            "expected_projection_digest": expectedProjectionDigest,
            "mutation_id": mutationID,
        ]
        let requestID = UUID().uuidString
        let response = try await bridge.sendDocumentCommand(name: "recording_voice_bulk_assign",
            payload: payload, requestID: requestID)
        guard response.requestID == requestID, response.command == "recording_voice_bulk_assign" else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        guard response.ok else {
            throw ScarecrowBridgeClientError.commandFailed(response.error ?? "Bulk speaker assignment failed", code: response.errorCode)
        }
        guard let receipt = ScarecrowRecordingMutationReceipt.fromPayload(response.payloadDictionary),
              receipt.mutationID == mutationID, receipt.sessionID == sessionID,
              receipt.ok, receipt.revision == expectedRevision + 1,
              receipt.sourceSHA256 == expectedSourceSHA256, receipt.requestDigest == expectedIntent else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        return receipt
    }

    /// Select a verified immutable bundle; originals remain untouched.
    public func selectSummaryVersion(sessionID: String, versionID: String,
                                     expectedRevision: Int, expectedSourceSHA256: String,
                                     mutationID: String) async throws -> ScarecrowRecordingMutationReceipt {
        let response = try await bridge.sendDocumentCommand(name: "recording_summary_select",
            payload: ["recording_id": sessionID, "version_id": versionID,
                      "expected_revision": expectedRevision,
                      "expected_source_sha256": expectedSourceSHA256, "mutation_id": mutationID],
            requestID: UUID().uuidString)
        guard response.ok, let receipt = ScarecrowRecordingMutationReceipt.fromPayload(response.payloadDictionary),
              receipt.mutationID == mutationID, receipt.sessionID == sessionID else {
            throw ScarecrowBridgeClientError.commandFailed(response.error ?? "Summary selection failed", code: response.errorCode)
        }
        return receipt
    }

    /// Apply human corrections additively to the document sidecar.
    /// Reconciles the same mutationID if a timeout leaves the outcome uncertain.
    public func applyEdits(
        sessionID: String,
        mutationID: String = UUID().uuidString,
        expectedRevision: Int,
        expectedSourceSHA256: String,
        edits: [ScarecrowRecordingEntryEdit],
        acknowledgeNonundoable: Bool = false
    ) async throws -> ScarecrowRecordingMutationReceipt {
        let requestID = UUID().uuidString
        let payload: [String: Any] = [
            "session_id": sessionID,
            "mutation_id": mutationID,
            "expected_revision": expectedRevision,
            "expected_source_sha256": expectedSourceSHA256,
            "edits": edits.map(\.toDictionary),
            "acknowledge_nonundoable": acknowledgeNonundoable,
        ]

        let expectedIntent = try ScarecrowRecordingIntent.edit(edits, revision: expectedRevision,
            source: expectedSourceSHA256, acknowledge: acknowledgeNonundoable)
        let response: ScarecrowRecordingDocumentResponse
        do {
            response = try await bridge.sendDocumentCommand(
                name: "recording_edit",
                payload: payload,
                requestID: requestID
            )
        } catch {
            if let failure = error as? ScarecrowBridgeClientError, case .commandFailed = failure { throw error }
            // Reconcile unknown outcome using the exact same mutationID
            if let reconciled = await reconcileMutation(sessionID: sessionID, mutationID: mutationID),
               reconciled.revision == expectedRevision + 1,
               reconciled.sourceSHA256 == expectedSourceSHA256,
               reconciled.requestDigest == expectedIntent {
                return reconciled
            }
            throw error
        }

        guard response.requestID == requestID, response.command == "recording_edit" else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        guard response.ok else {
            throw ScarecrowBridgeClientError.commandFailed(response.error ?? "Edit rejected", code: response.errorCode)
        }

        guard let receipt = ScarecrowRecordingMutationReceipt.fromPayload(response.payloadDictionary) else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        guard receipt.mutationID == mutationID, receipt.sessionID == sessionID,
              receipt.ok, receipt.revision == expectedRevision + 1,
              receipt.sourceSHA256 == expectedSourceSHA256, receipt.requestDigest == expectedIntent else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        return receipt
    }

    /// Applies source-bound speaker ranges through the registered document feature.
    /// The ranges never travel as ordinary transcript child edits.
    public func applySpeakerSplits(
        sessionID: String,
        mutationID: String = UUID().uuidString,
        expectedRevision: Int,
        expectedSourceSHA256: String,
        items: [ScarecrowRecordingSpeakerSplitItem]
    ) async throws -> ScarecrowRecordingMutationReceipt {
        guard !items.isEmpty, Set(items.map(\.entryID)).count == items.count else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        let dictionaries = items.map(\.toDictionary)
        let expectedIntent = try ScarecrowRecordingIntent.digest([
            "action": "speaker_split", "recording_id": sessionID, "items": dictionaries,
            "expected_revision": expectedRevision, "source_sha256": expectedSourceSHA256,
        ])
        let requestID = UUID().uuidString
        let response: ScarecrowRecordingDocumentResponse
        do {
            response = try await bridge.sendDocumentCommand(name: "recording_edit", payload: [
                "session_id": sessionID, "expected_revision": expectedRevision,
                "expected_source_sha256": expectedSourceSHA256, "mutation_id": mutationID,
                "speaker_split": ["items": dictionaries],
            ], requestID: requestID)
        } catch {
            if let failure = error as? ScarecrowBridgeClientError, case .commandFailed = failure { throw error }
            if let reconciled = await reconcileMutation(sessionID: sessionID, mutationID: mutationID),
               reconciled.revision == expectedRevision + 1,
               reconciled.sourceSHA256 == expectedSourceSHA256,
               reconciled.requestDigest == expectedIntent {
                return reconciled
            }
            throw error
        }
        guard response.requestID == requestID, response.command == "recording_edit" else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        guard response.ok else {
            throw ScarecrowBridgeClientError.commandFailed(response.error ?? "Speaker correction failed", code: response.errorCode)
        }
        guard let receipt = ScarecrowRecordingMutationReceipt.fromPayload(response.payloadDictionary),
              receipt.mutationID == mutationID, receipt.sessionID == sessionID, receipt.ok,
              receipt.action == "speaker_split", receipt.revision == expectedRevision + 1,
              receipt.sourceSHA256 == expectedSourceSHA256, receipt.requestDigest == expectedIntent else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        return receipt
    }

    /// Undo to a prior revision by recording an additive reversal.
    /// Reconciles the same mutationID if a timeout leaves the outcome uncertain.
    public func undo(
        sessionID: String,
        mutationID: String = UUID().uuidString,
        expectedRevision: Int,
        targetRevision: Int? = nil,
        expectedSourceSHA256: String
    ) async throws -> ScarecrowRecordingMutationReceipt {
        let requestID = UUID().uuidString
        var payload: [String: Any] = [
            "session_id": sessionID,
            "mutation_id": mutationID,
            "expected_revision": expectedRevision,
        ]
        payload["expected_source_sha256"] = expectedSourceSHA256
        if let targetRevision {
            payload["target_revision"] = targetRevision
        }

        let expectedIntent = try ScarecrowRecordingIntent.undo(revision: expectedRevision,
            source: expectedSourceSHA256, target: targetRevision)
        let response: ScarecrowRecordingDocumentResponse
        do {
            response = try await bridge.sendDocumentCommand(
                name: "recording_undo",
                payload: payload,
                requestID: requestID
            )
        } catch {
            if let failure = error as? ScarecrowBridgeClientError, case .commandFailed = failure { throw error }
            // Reconcile unknown outcome using the exact same mutationID
            if let reconciled = await reconcileMutation(sessionID: sessionID, mutationID: mutationID),
               reconciled.revision == expectedRevision + 1,
               reconciled.sourceSHA256 == expectedSourceSHA256,
               reconciled.requestDigest == expectedIntent {
                return reconciled
            }
            throw error
        }

        guard response.requestID == requestID, response.command == "recording_undo" else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        guard response.ok else {
            throw ScarecrowBridgeClientError.commandFailed(response.error ?? "Undo rejected", code: response.errorCode)
        }

        guard let receipt = ScarecrowRecordingMutationReceipt.fromPayload(response.payloadDictionary) else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        guard receipt.mutationID == mutationID, receipt.sessionID == sessionID,
              receipt.ok, receipt.revision == expectedRevision + 1,
              !receipt.sourceSHA256.isEmpty,
              receipt.sourceSHA256 == expectedSourceSHA256, receipt.requestDigest == expectedIntent else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        return receipt
    }

    /// Bounded corrected-text recording search with opaque cursors.
    public func search(
        query: String,
        cursor: String? = nil,
        batchSize: Int = 10
    ) async throws -> ScarecrowRecordingSearchPage {
        let requestID = UUID().uuidString
        var payload: [String: Any] = [
            "query": query,
            "batch_size": batchSize,
        ]
        if let cursor {
            payload["cursor"] = cursor
        }

        let response = try await bridge.sendDocumentCommand(
            name: "recording_search",
            payload: payload,
            requestID: requestID
        )
        guard response.requestID == requestID, response.command == "recording_search" else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        guard response.ok else {
            throw ScarecrowBridgeClientError.commandFailed(response.error ?? "Search failed", code: response.errorCode)
        }
        guard let page = ScarecrowRecordingSearchPage.fromPayload(response.payloadDictionary) else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        return page
    }

    /// Reconcile whether a pending or timed-out mutation committed on the store.
    private func reconcileMutation(sessionID: String, mutationID: String) async -> ScarecrowRecordingMutationReceipt? {
        guard let doc = try? await loadDocument(sessionID: sessionID) else {
            return nil
        }
        return doc.receipts.first {
            $0.mutationID == mutationID && $0.sessionID == sessionID && $0.ok
                && $0.sourceSHA256 == doc.sourceSHA256 && $0.revision <= doc.revision
        }
    }

    /// Local fallback when the bridge peer is older and does not support document commands.
    /// Strictly requires containment, no symlinks, and NO existing sidecar file.
    private func loadLocalReadOnlyDocument(sessionID: String) throws -> ScarecrowRecordingDocument {
        // Enforce address containment
        if sessionID.isEmpty || sessionID.contains("/") || sessionID.contains("\\") || sessionID.hasPrefix(".") {
            throw ScarecrowBridgeClientError.commandFailed("Invalid session address format")
        }

        let sessionDir = recordingsDirectory.appendingPathComponent(sessionID).standardizedFileURL // layout-ok: validated session id joined to the library root
        guard sessionDir.deletingLastPathComponent() == recordingsDirectory.standardizedFileURL else {
            throw ScarecrowBridgeClientError.commandFailed("Session address escapes recording root")
        }

        // Check for symlinks
        let resourceValues = try sessionDir.resourceValues(forKeys: [.isSymbolicLinkKey, .isDirectoryKey])
        if resourceValues.isSymbolicLink == true || resourceValues.isDirectory != true {
            throw ScarecrowBridgeClientError.commandFailed("Symlinked session directory rejected")
        }

        // Offline peer with existing sidecar must reject fallback rather than disguising lost edits
        let sidecarURL = try ScarecrowSessionLayout.url(.recordingDocument, in: sessionDir)
        if pathExists(sidecarURL) || pathExists(sessionDir.appendingPathComponent(".discarded")) {
            throw ScarecrowBridgeClientError.unavailable("Cannot fall back to raw legacy transcript: session has existing corrections sidecar")
        }

        let transcriptURL = sessionDir.appendingPathComponent("transcript.jsonl")
        guard FileManager.default.fileExists(atPath: transcriptURL.path) else {
            throw ScarecrowBridgeClientError.unavailable("Recording document operations not supported and transcript missing")
        }

        let data = try boundedFileData(transcriptURL)
        guard let raw = String(data: data, encoding: .utf8) else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        var entries: [ScarecrowRecordingEntry] = []
        for (idx, line) in raw.components(separatedBy: .newlines).enumerated() {
            let trimmed = line.trimmingCharacters(in: .whitespacesAndNewlines)
            if trimmed.isEmpty { continue }
            guard let lineData = trimmed.data(using: .utf8),
                  let obj = try JSONSerialization.jsonObject(with: lineData) as? [String: Any] else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            let type = obj["type"] as? String ?? ""
            if type == "annotation_update" || type == "annotation_delete" {
                throw ScarecrowBridgeClientError.unavailable("Annotation history requires the document service")
            }
            guard type == "transcript" || type == "note" else { continue }
            let text = obj["text"] as? String ?? ""
            entries.append(
                ScarecrowRecordingEntry(
                    id: "line_\(idx)",
                    lineIndex: idx,
                    sourceDigest: "",
                    entryType: type,
                    source: obj["source"] as? String ?? "mic",
                    elapsed: (obj["elapsed"] as? NSNumber)?.doubleValue ?? 0.0,
                    timestamp: obj["timestamp"] as? String ?? "",
                    text: text,
                    originalText: text,
                    isModified: false,
                    isDeleted: false
                )
            )
        }

        var summaryText: String?
        let summaryURL = sessionDir.appendingPathComponent("summary.md")
        if pathExists(summaryURL) {
            let summaryData = try boundedFileData(summaryURL)
            guard let text = String(data: summaryData, encoding: .utf8) else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            summaryText = text
        }

        return ScarecrowRecordingDocument(
            sessionID: sessionID,
            sourceSHA256: "",
            revision: 0,
            entries: entries,
            history: [],
            hasConflict: false,
            conflictReason: nil,
            summaryText: summaryText,
            isReadOnly: true,
            nextCursor: nil,
            hasMore: false
        )
    }
    private func pathExists(_ url: URL) -> Bool {
        var info = stat()
        return lstat(url.path, &info) == 0
    }

    private func boundedFileData(_ url: URL) throws -> Data {
        let descriptor = Darwin.open(url.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        guard descriptor >= 0 else { throw ScarecrowBridgeClientError.invalidFrame }
        defer { Darwin.close(descriptor) }
        var info = stat()
        let limit = 10 * 1024 * 1024
        guard fstat(descriptor, &info) == 0, (info.st_mode & S_IFMT) == S_IFREG,
              info.st_size <= limit else { throw ScarecrowBridgeClientError.invalidFrame }
        var result = Data()
        var buffer = [UInt8](repeating: 0, count: 64 * 1024)
        while true {
            let count = Darwin.read(descriptor, &buffer, min(buffer.count, limit + 1 - result.count))
            guard count >= 0 else { throw ScarecrowBridgeClientError.invalidFrame }
            if count == 0 { return result }
            result.append(contentsOf: buffer.prefix(count))
            guard result.count <= limit else { throw ScarecrowBridgeClientError.invalidFrame }
        }
    }

}
