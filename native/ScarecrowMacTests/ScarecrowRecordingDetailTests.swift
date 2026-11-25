import Foundation
import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowRecordingDetailTests: XCTestCase {
    static func row(_ id: String = "2026-10-01_09-00-00", state: ScarecrowMacRecordingRow.ProcessingState = .complete) -> ScarecrowMacRecordingRow {
        .init(id: id, canonicalDirectoryName: id, recordedAt: ISO8601DateFormatter().date(from: "2026-10-01T09:00:00-04:00")!,
              source: .local, byteCount: 120, location: .mac, transferBadge: nil,
              enabledActions: state == .complete ? [.rename, .editDetails, .shareAudio] : [.recover],
              audioURL: URL(fileURLWithPath: "/synthetic/audio.wav"), processingState: state)
    }
    static func entry(_ text: String = "Original words", id: String = "line_1", type: String = "transcript", tag: String? = nil) -> ScarecrowRecordingEntry {
        .init(id: id, lineIndex: 1, sourceDigest: "digest", entryType: type, source: "mic",
              elapsed: 12, timestamp: "2026-10-01T09:00:12Z", text: text, originalText: "Original words",
              speaker: "Speaker 1", annotationID: type == "note" ? "note-1" : nil, tag: tag)
    }
    static func document(_ row: ScarecrowMacRecordingRow? = nil, revision: Int = 0,
                         entries: [ScarecrowRecordingEntry]? = nil, conflict: Bool = false,
                         receipts: [ScarecrowRecordingMutationReceipt] = []) -> ScarecrowRecordingDocument {
        .init(sessionID: (row ?? Self.row()).canonicalDirectoryName, sourceSHA256: String(repeating: "a", count: 64), revision: revision,
              entries: entries ?? [Self.entry()], receipts: receipts, hasConflict: conflict)
    }
    static func model(_ doc: ScarecrowRecordingDocument) -> ScarecrowRecordingDetailViewModel {
        .init(load: { _ in doc }, edit: { _, _, _, _, _ in throw ScarecrowBridgeClientError.unavailable("synthetic failure") },
              undo: { _, _, _ in throw ScarecrowBridgeClientError.unavailable("synthetic failure") })
    }

    func testFailureRetainsDraftAndPreventsUnknownMutationRetry() async {
        let row = Self.row(), doc = Self.document()
        let model = Self.model(doc)
        await model.select(row)
        model.setText("Corrected words", entry: doc.entries[0])
        await model.save()
        XCTAssertEqual(model.draft.texts["line_1"], "Corrected words")
        XCTAssertNotNil(model.errorMessage)
        XCTAssertNotNil(model.draft.mutationID)
        XCTAssertFalse(model.canEdit)
        await model.select(nil)
        await model.select(row)
        XCTAssertEqual(model.draft.texts["line_1"], "Corrected words")
    }

    func testReceiptThenReloadClearsDraftAndRetainsEffectiveTextAfterRecreation() async throws {
        let row = Self.row()
        var stored = Self.document()
        let model = ScarecrowRecordingDetailViewModel(load: { _ in stored }, edit: { address, mutation, revision, sha, edits in
            let receipt = ScarecrowRecordingMutationReceipt(mutationID: mutation, revision: revision + 1,
                sourceSHA256: sha, timestamp: Date(),
                requestDigest: try ScarecrowRecordingIntent.edit(edits, revision: revision, source: sha), sessionID: address)
            stored = Self.document(row, revision: revision + 1, entries: [Self.entry(edits[0].text)], receipts: [receipt])
            return receipt
        }, undo: { _, _, _ in throw ScarecrowBridgeClientError.invalidFrame })
        await model.select(row)
        model.setText("Accepted correction", entry: stored.entries[0])
        await model.save()
        XCTAssertFalse(model.hasDraft)
        XCTAssertEqual(model.document?.revision, 1)
        let restarted = Self.model(stored)
        await restarted.select(row)
        XCTAssertEqual(restarted.document?.entries[0].text, "Accepted correction")
        XCTAssertEqual(restarted.document?.entries[0].originalText, "Original words")
    }

    func testAcceptedEditThenRejectedRereadRetainsMutationUntilReceiptReconciliation() async {
        let row = Self.row()
        var stored = Self.document()
        var loadCount = 0
        var acceptedMutationID: String?
        let model = ScarecrowRecordingDetailViewModel(load: { _ in
            loadCount += 1
            if loadCount == 2 {
                throw ScarecrowBridgeClientError.commandFailed("Synthetic document capacity rejection")
            }
            return stored
        }, edit: { address, mutation, revision, sha, edits in
            acceptedMutationID = mutation
            let receipt = ScarecrowRecordingMutationReceipt(mutationID: mutation, revision: revision + 1,
                sourceSHA256: sha, timestamp: Date(),
                requestDigest: try ScarecrowRecordingIntent.edit(edits, revision: revision, source: sha), sessionID: address)
            stored = Self.document(row, revision: revision + 1,
                entries: [Self.entry(edits[0].text)], receipts: [receipt])
            return receipt
        }, undo: { _, _, _ in throw ScarecrowBridgeClientError.invalidFrame })

        await model.select(row)
        model.setText("Durably accepted correction", entry: stored.entries[0])
        await model.save()
        XCTAssertEqual(model.draft.mutationID, acceptedMutationID)
        XCTAssertNotNil(model.draft.mutationID)
        XCTAssertEqual(model.draft.pendingEdits.first?.text, "Durably accepted correction")
        XCTAssertEqual(model.draft.texts["line_1"], "Durably accepted correction")
        XCTAssertTrue(model.errorMessage?.contains("needs reconciliation") == true)
        XCTAssertFalse(model.errorMessage?.contains("Save was rejected") == true)
        XCTAssertFalse(model.canEdit)
        XCTAssertFalse(model.canExport)

        await model.select(row)
        XCTAssertEqual(loadCount, 3)
        XCTAssertNil(model.draft.mutationID)
        XCTAssertTrue(model.draft.pendingEdits.isEmpty)
        XCTAssertFalse(model.hasDraft)
        XCTAssertNil(model.errorMessage)
        XCTAssertEqual(model.document?.revision, 1)
        XCTAssertEqual(model.entries.first?.text, "Durably accepted correction")
        XCTAssertTrue(model.canEdit)
    }

    func testLateSelectionReplyCannotOverwriteNewSelection() async {
        let first = Self.row("first"), second = Self.row("second")
        var continuation: CheckedContinuation<ScarecrowRecordingDocument, Error>?
        let model = ScarecrowRecordingDetailViewModel(load: { address in
            if address == "first" { return try await withCheckedThrowingContinuation { continuation = $0 } }
            return Self.document(second)
        }, edit: { _, _, _, _, _ in throw ScarecrowBridgeClientError.invalidFrame },
        undo: { _, _, _ in throw ScarecrowBridgeClientError.invalidFrame })
        let pending = Task { await model.select(first) }
        for _ in 0..<100 where continuation == nil { await Task.yield() }
        guard continuation != nil else { XCTFail("Synthetic request did not start"); pending.cancel(); return }
        await model.select(second)
        continuation?.resume(returning: Self.document(first))
        await pending.value
        XCTAssertEqual(model.document?.sessionID, "second")
        XCTAssertEqual(model.row?.id, "second")
    }

    func testNotesDedupeConflictAndRecoveryAreReadOnly() async {
        let task = Self.entry("Remember", id: "note-a", type: "note", tag: "TASK")
        let model = Self.model(Self.document(entries: [Self.entry(), task, task]))
        await model.select(Self.row(state: .interrupted))
        XCTAssertEqual(model.notes.count, 1)
        XCTAssertEqual(model.notes.first?.tag, "TASK")
        XCTAssertFalse(model.canEdit)
        XCTAssertTrue(model.row?.enabledActions.contains(.recover) == true)
        XCTAssertNil(model.document?.summaryText)
        let conflict = Self.model(Self.document(conflict: true))
        await conflict.select(Self.row())
        XCTAssertFalse(conflict.canEdit)
        XCTAssertFalse(conflict.canExport)
    }

    func testCancelRestoresAcceptedTextWithoutMutation() async {
        let doc = Self.document(), model = Self.model(Self.document())
        await model.select(Self.row())
        model.setText("Draft", entry: doc.entries[0])
        model.setNote("New task"); model.setTag("TASK")
        model.cancel()
        XCTAssertFalse(model.hasDraft)
        XCTAssertEqual(model.entries.first?.text, "Original words")
    }

    func testFiltersSearchAndIncompleteState() async throws {
        let ready = Self.row(), active = Self.row("active", state: .active)
        let model = ScarecrowMacRecordingsViewModel(recordingsDirectory: URL(fileURLWithPath: "/synthetic"), initialRows: [ready, active])
        model.filter = .active
        XCTAssertEqual(model.visibleRows.map(\.id), ["active"])
        model.filter = .all
        model.configureSearch { _, _ in
            .init(results: [.init(address: ready.id, snippet: "corrected match", matchCount: 1, revision: 1)], isIncomplete: true)
        }
        model.search("corrected")
        for _ in 0..<200 where model.isSearching { try await Task.sleep(for: .milliseconds(10)) }
        XCTAssertFalse(model.isSearching)
        XCTAssertEqual(model.visibleRows.map(\.id), [ready.id])
        XCTAssertTrue(model.searchIncomplete)
        model.search("")
        XCTAssertEqual(model.visibleRows.count, 2)
        XCTAssertFalse(model.searchIncomplete)
    }

    func testLateSaveRetainsDraftWithoutOverwritingNewSelection() async {
        let first = Self.row("first"), second = Self.row("second")
        var continuation: CheckedContinuation<ScarecrowRecordingMutationReceipt, Error>?
        let model = ScarecrowRecordingDetailViewModel(load: { Self.document(Self.row($0)) },
            edit: { _, _, _, _, _ in try await withCheckedThrowingContinuation { continuation = $0 } },
            undo: { _, _, _ in throw ScarecrowBridgeClientError.invalidFrame })
        await model.select(first)
        model.setText("Retained", entry: Self.entry())
        let pending = Task { await model.save() }
        for _ in 0..<100 where continuation == nil { await Task.yield() }
        guard continuation != nil else { XCTFail("Synthetic request did not start"); pending.cancel(); return }
        await model.select(second)
        continuation?.resume(throwing: ScarecrowBridgeClientError.unavailable("late failure"))
        await pending.value
        XCTAssertEqual(model.document?.sessionID, "second")
        await model.select(first)
        XCTAssertEqual(model.draft.texts["line_1"], "Retained")
    }
    func testAddTaskAndUndoRequireAcceptedRevisionReload() async {
        let row = Self.row()
        var stored = Self.document()
        var received: [ScarecrowRecordingEntryEdit] = []
        let model = ScarecrowRecordingDetailViewModel(load: { _ in stored }, edit: { address, mutation, revision, sha, edits in
            received = edits
            let receipt = ScarecrowRecordingMutationReceipt(mutationID: mutation, revision: revision + 1,
                sourceSHA256: sha, timestamp: Date(),
                requestDigest: try ScarecrowRecordingIntent.edit(edits, revision: revision, source: sha), sessionID: address)
            stored = Self.document(row, revision: revision + 1,
                entries: [Self.entry(), Self.entry(edits[0].text, id: edits[0].entryID, type: "note", tag: edits[0].tag)],
                receipts: [receipt])
            return receipt
        }, undo: { address, revision, sha in
            let receipt = ScarecrowRecordingMutationReceipt(mutationID: "undo-task", revision: revision + 1,
                sourceSHA256: sha, timestamp: Date(), action: "undo",
                requestDigest: try ScarecrowRecordingIntent.undo(revision: revision, source: sha), sessionID: address)
            stored = Self.document(row, revision: revision + 1, receipts: [receipt])
            return receipt
        })
        await model.select(row)
        model.setNote("Synthetic follow-up"); model.setTag("TASK")
        await model.save()
        XCTAssertEqual(received.first?.entryType, "note")
        XCTAssertEqual(received.first?.tag, "TASK")
        XCTAssertEqual(model.notes.first?.text, "Synthetic follow-up")
        await model.undo()
        XCTAssertEqual(model.document?.revision, 2)
        XCTAssertTrue(model.notes.isEmpty)
        XCTAssertEqual(model.entries.first?.originalText, "Original words")
    }

    func testCatalogExposesValidatedLiveOwnerAsReadOnly() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        let session = root.appendingPathComponent("2026-10-01_09-00-00")
        try FileManager.default.createDirectory(at: session, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        try Data("synthetic".utf8).write(to: session.appendingPathComponent("audio.wav"))
        let marker: [String: Any] = ["pid": ProcessInfo.processInfo.processIdentifier, "owner": "local-capture"]
        try JSONSerialization.data(withJSONObject: marker).write(to: session.appendingPathComponent(".active"))
        let row = try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: root).load().first)
        XCTAssertEqual(row.processingState, .active)
        XCTAssertTrue(row.enabledActions.isEmpty)
    }

    func testStaleSearchCannotOverwriteNewerQueryAndMissingCatalogIsIncomplete() async throws {
        let ready = Self.row()
        let library = ScarecrowMacRecordingsViewModel(recordingsDirectory: URL(fileURLWithPath: "/synthetic"), initialRows: [ready])
        var continuation: CheckedContinuation<ScarecrowRecordingSearchPage, Error>?
        library.configureSearch { query, _ in
            if query == "old" { return try await withCheckedThrowingContinuation { continuation = $0 } }
            return .init(results: [.init(address: "missing", snippet: "new", matchCount: 1, revision: 0)])
        }
        library.search("old")
        for _ in 0..<100 where continuation == nil { try await Task.sleep(for: .milliseconds(10)) }
        guard let continuation else { XCTFail("Synthetic search did not start"); return }
        library.search("new")
        for _ in 0..<100 where library.isSearching { try await Task.sleep(for: .milliseconds(10)) }
        continuation.resume(returning: .init(results: [.init(address: ready.id, snippet: "old", matchCount: 1, revision: 0)]))
        await Task.yield()
        XCTAssertEqual(library.query, "new")
        XCTAssertEqual(library.searchResults.first?.address, "missing")
        XCTAssertTrue(library.searchIncomplete)
        XCTAssertNotNil(library.searchError)
    }

    func testUnknownSaveRetriesFrozenMutationAndBlocksExportUntilReconciled() async throws {
        let row = Self.row()
        var stored = Self.document()
        var calls: [(String, Int, String, [ScarecrowRecordingEntryEdit])] = []
        let model = ScarecrowRecordingDetailViewModel(load: { _ in stored }, edit: { address, mutation, revision, sha, edits in
            calls.append((mutation, revision, sha, edits))
            if calls.count == 1 { throw ScarecrowBridgeClientError.unavailable("unknown outcome") }
            let receipt = ScarecrowRecordingMutationReceipt(mutationID: mutation, revision: revision + 1,
                sourceSHA256: sha, timestamp: Date(),
                requestDigest: try ScarecrowRecordingIntent.edit(edits, revision: revision, source: sha), sessionID: address)
            stored = Self.document(row, revision: revision + 1, entries: [Self.entry(edits[0].text)], receipts: [receipt])
            return receipt
        }, undo: { _, _, _ in throw ScarecrowBridgeClientError.invalidFrame })
        await model.select(row)
        model.setText("Frozen correction", entry: Self.entry())
        await model.save()
        XCTAssertFalse(model.canExport)
        XCTAssertThrowsError(try model.exportText(to: URL(fileURLWithPath: "/synthetic-never-written.txt")))
        await model.select(row)
        XCTAssertTrue(model.canRetrySave)
        XCTAssertFalse(model.canExport)
        await model.retrySave()
        XCTAssertEqual(calls.count, 2)
        XCTAssertEqual(calls[0].0, calls[1].0)
        XCTAssertEqual(calls[0].1, calls[1].1)
        XCTAssertEqual(calls[0].2, calls[1].2)
        XCTAssertEqual(calls[0].3, calls[1].3)
        XCTAssertFalse(model.hasDraft)
        XCTAssertTrue(model.canExport)
    }

    func testRevertedWhitespaceDraftReanchorsAfterNewerReload() async {
        let row = Self.row()
        var stored = Self.document()
        var savedRevision: Int?
        let model = ScarecrowRecordingDetailViewModel(load: { _ in stored }, edit: { address, mutation, revision, sha, edits in
            savedRevision = revision
            let receipt = ScarecrowRecordingMutationReceipt(mutationID: mutation, revision: revision + 1,
                sourceSHA256: sha, timestamp: Date(),
                requestDigest: try ScarecrowRecordingIntent.edit(edits, revision: revision, source: sha), sessionID: address)
            stored = Self.document(row, revision: revision + 1, entries: [Self.entry(edits[0].text)], receipts: [receipt])
            return receipt
        }, undo: { _, _, _ in throw ScarecrowBridgeClientError.invalidFrame })
        await model.select(row)
        model.setText("temporary", entry: Self.entry())
        model.setText("Original words", entry: Self.entry())
        model.setNote("  \n")
        XCTAssertFalse(model.hasDraft)
        XCTAssertNil(model.draft.baseRevision)
        stored = Self.document(row, revision: 2)
        await model.select(row)
        model.setText("new correction", entry: Self.entry())
        await model.save()
        XCTAssertEqual(savedRevision, 2)
        XCTAssertFalse(model.hasDraft)
    }

    func testDiscardPendingDraftRequiresReloadBeforeEditingOrExport() async {
        let model = Self.model(Self.document())
        await model.select(Self.row())
        model.setText("Retained", entry: Self.entry())
        await model.save()
        model.discardDraft()
        XCTAssertFalse(model.hasDraft)
        XCTAssertNil(model.document)
        XCTAssertFalse(model.canEdit)
        XCTAssertFalse(model.canExport)
        XCTAssertTrue(model.errorMessage?.contains("previous save outcome") == true)
        await model.select(Self.row())
        XCTAssertTrue(model.canEdit)
        XCTAssertTrue(model.canExport)
    }

    func testRetryFailureMatrixPreservesFrozenIdentityAndCanReconcileLater() async {
        let cases: [(String?, Bool)] = [("stale", true), ("invalid_state", true),
            ("document_validation", true), ("document_capacity", true), ("invalid_command", true),
            ("busy", false), (nil, false), ("unknown", false), ("timeout", false)]
        for (code, definitive) in cases {
            let row = Self.row()
            var stored = Self.document()
            var calls: [(String, Int, String, [ScarecrowRecordingEntryEdit])] = []
            let model = ScarecrowRecordingDetailViewModel(load: { _ in stored }, edit: { _, mutation, revision, sha, edits in
                calls.append((mutation, revision, sha, edits))
                if calls.count == 1 || code == "timeout" {
                    throw ScarecrowBridgeClientError.unavailable("synthetic timeout/disconnect")
                }
                throw ScarecrowBridgeClientError.commandFailed("synthetic rejection", code: code)
            }, undo: { _, _, _ in throw ScarecrowBridgeClientError.invalidFrame })
            await model.select(row)
            model.setText("Copyable retained correction", entry: Self.entry())
            await model.save()
            await model.retrySave()
            XCTAssertEqual(calls.count, 2)
            XCTAssertEqual(calls[0].0, calls[1].0)
            XCTAssertEqual(calls[0].1, calls[1].1)
            XCTAssertEqual(calls[0].2, calls[1].2)
            XCTAssertEqual(calls[0].3, calls[1].3)
            XCTAssertEqual(model.draft.retryRejected, definitive)
            XCTAssertEqual(model.draft.texts["line_1"], "Copyable retained correction")
            XCTAssertFalse(model.canExport)
            if definitive { XCTAssertTrue(model.errorMessage?.contains("Copy the retained draft or use Discard draft") == true) }
            await model.select(row)
            XCTAssertEqual(model.draft.retryRejected, definitive)
            XCTAssertEqual(model.canRetrySave, !definitive)
            XCTAssertFalse(model.isLoading || model.isSaving)
            let receipt = ScarecrowRecordingMutationReceipt(mutationID: calls[0].0, revision: 1,
                sourceSHA256: calls[0].2, timestamp: Date(),
                requestDigest: try? ScarecrowRecordingIntent.edit(calls[0].3, revision: calls[0].1, source: calls[0].2), sessionID: row.canonicalDirectoryName)
            stored = Self.document(row, revision: 1, receipts: [receipt])
            await model.select(row)
            XCTAssertFalse(model.hasDraft)
            XCTAssertFalse(model.draft.retryRejected)
            XCTAssertTrue(model.canExport)
        }
    }

    func testFirstSaveDefiniteRejectionInvalidatesCachedExport() async {
        let model = ScarecrowRecordingDetailViewModel(load: { _ in Self.document() },
            edit: { _, _, _, _, _ in throw ScarecrowBridgeClientError.commandFailed("bad guard", code: "document_validation") },
            undo: { _, _, _ in throw ScarecrowBridgeClientError.invalidFrame })
        await model.select(Self.row())
        model.setText("Retained rejected correction", entry: Self.entry())
        await model.save()
        XCTAssertNil(model.document)
        XCTAssertNil(model.draft.mutationID)
        XCTAssertFalse(model.canExport)
        XCTAssertEqual(model.draft.texts["line_1"], "Retained rejected correction")
        model.cancel()
        XCTAssertFalse(model.hasDraft)
    }

    func testDiscardDuringSuspendedReloadCannotInvalidateGenerationOrStickSpinner() async {
        var count = 0
        var continuation: CheckedContinuation<ScarecrowRecordingDocument, Error>?
        let model = ScarecrowRecordingDetailViewModel(load: { _ in
            count += 1
            if count == 2 { return try await withCheckedThrowingContinuation { continuation = $0 } }
            return Self.document()
        }, edit: { _, _, _, _, _ in throw ScarecrowBridgeClientError.unavailable("pending") },
        undo: { _, _, _ in throw ScarecrowBridgeClientError.invalidFrame })
        await model.select(Self.row())
        model.setText("Pending draft", entry: Self.entry())
        await model.save()
        let mutation = model.draft.mutationID
        let reload = Task { await model.select(Self.row()) }
        for _ in 0..<100 where continuation == nil { await Task.yield() }
        guard let continuation else { XCTFail("Reload did not suspend"); reload.cancel(); return }
        XCTAssertTrue(model.isLoading)
        model.discardDraft()
        XCTAssertEqual(model.draft.mutationID, mutation)
        continuation.resume(returning: Self.document())
        await reload.value
        XCTAssertFalse(model.isLoading)
        model.discardDraft()
        XCTAssertFalse(model.hasDraft)
        XCTAssertNil(model.document)
    }

    func testRecoveryLabelsAndRefreshRerunsCurrentQuery() async throws {
        XCTAssertEqual(ScarecrowRecordingDetailView.recoveryLabel(.awaitingDecision), "Resume Decision")
        XCTAssertEqual(ScarecrowRecordingDetailView.recoveryLabel(.interrupted), "Reprocess")
        XCTAssertEqual(ScarecrowRecordingDetailView.recoveryLabel(.interruptedRecording), "Review Recovery")
        let blockedAudio = ScarecrowMacRecordingAudioInventory(channels: [
            .init(name: "mic", unavailableReason: "Audio source could not be verified."),
            .init(name: "sys", unavailableReason: "Audio source could not be verified.")
        ], blockedReason: "synthetic compaction failure")
        XCTAssertTrue(ScarecrowRecordingDetailView.offersAudioControls(for: blockedAudio))
        XCTAssertTrue(ScarecrowRecordingDetailView.offersAudioControls(
            for: .init(blockedReason: "synthetic compaction failure")))
        XCTAssertFalse(ScarecrowRecordingDetailView.offersAudioControls(for: .init()))
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let library = ScarecrowMacRecordingsViewModel(recordingsDirectory: root)
        var queries: [String] = []
        library.configureSearch { query, _ in queries.append(query); return .init(results: []) }
        library.search("current query")
        for _ in 0..<200 where library.isSearching { try await Task.sleep(for: .milliseconds(10)) }
        XCTAssertEqual(queries, ["current query"])
        library.refresh()
        for _ in 0..<200 where library.isRefreshing || library.isSearching { try await Task.sleep(for: .milliseconds(10)) }
        XCTAssertEqual(queries, ["current query", "current query"])
        XCTAssertEqual(library.query, "current query")
    }

    func testAudioControlVisibilityUsesChannelsOrVerifiedBlock() {
        let playable = ScarecrowMacRecordingAudioInventory(channels: [
            .init(name: "mic", segments: [
                .init(number: 1, url: URL(fileURLWithPath: "/synthetic/audio.wav"), duration: 1)
            ])
        ], unavailableReason: "unrelated inventory note")
        let unavailable = ScarecrowMacRecordingAudioInventory(channels: [
            .init(name: "mic", unavailableReason: "Audio source could not be verified.")
        ])

        XCTAssertTrue(ScarecrowRecordingDetailView.offersAudioControls(for: playable))
        XCTAssertTrue(ScarecrowRecordingDetailView.offersAudioControls(for: unavailable))
        XCTAssertTrue(ScarecrowRecordingDetailView.offersAudioControls(
            for: .init(blockedReason: "synthetic blocked compaction")))
        XCTAssertFalse(ScarecrowRecordingDetailView.offersAudioControls(
            for: .init(unavailableReason: "unrelated top-level inventory issue")))
    }

    func testAudioRetryFenceRejectsResultsAfterNavigationAndViewReuse() {
        var fence = ScarecrowRecordingAudioRetryFence()
        fence.select("recording-a")
        let firstRequest = fence.begin(for: "recording-a")
        XCTAssertTrue(fence.isRechecking)
        XCTAssertTrue(fence.accepts(firstRequest, for: "recording-a"))

        fence.select("recording-b")
        XCTAssertFalse(fence.isRechecking, "Navigation clears the visible retry spinner.")
        XCTAssertFalse(fence.accepts(firstRequest, for: "recording-a"))
        let secondRequest = fence.begin(for: "recording-b")
        XCTAssertTrue(fence.isRechecking)
        XCTAssertTrue(fence.accepts(secondRequest, for: "recording-b"))

        fence.invalidate()
        XCTAssertFalse(fence.isRechecking)
        XCTAssertFalse(fence.accepts(secondRequest, for: "recording-b"))
        fence.select("recording-a")
        XCTAssertFalse(fence.accepts(firstRequest, for: "recording-a"))
        let reusedRequest = fence.begin(for: "recording-a")
        XCTAssertTrue(fence.accepts(reusedRequest, for: "recording-a"))
        XCTAssertTrue(fence.finish(reusedRequest, for: "recording-a"))
        XCTAssertFalse(fence.isRechecking)
    }

}
