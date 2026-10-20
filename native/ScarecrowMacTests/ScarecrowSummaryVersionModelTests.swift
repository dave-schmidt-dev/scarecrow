import Foundation
import XCTest
import ScarecrowShared
@testable import ScarecrowMac

@MainActor
private final class SummaryVersionModelBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var handler: (@MainActor (String, [String: Any], String) throws -> ScarecrowRecordingDocumentResponse)?

    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {}
    func sendDocumentCommand(name: String, payload: [String: Any], requestID: String) async throws -> ScarecrowRecordingDocumentResponse {
        guard let handler else { throw ScarecrowBridgeClientError.invalidFrame }
        return try handler(name, payload, requestID)
    }
}

@MainActor
final class ScarecrowSummaryVersionModelTests: XCTestCase {
    private let input = String(repeating: "a", count: 64)
    private let listHash = String(repeating: "b", count: 64)
    private let manifest = String(repeating: "c", count: 64)
    private let summary = String(repeating: "d", count: 64)
    private let source = String(repeating: "e", count: 64)

    private func version(_ selected: Bool, summaryDigest: String? = nil,
                         stale: Bool = false, inputDigest: String? = nil) -> ScarecrowSummaryVersion {
        .init(versionID: "v1", manifestDigest: manifest,
              summaryDigest: summaryDigest ?? summary, inputDigest: inputDigest ?? input,
              origin: "model", parent: nil, selected: selected, stale: stale,
              derivatives: [], qualification: .init(synthetic: nil, loaded: true))
    }

    private func versionList(_ address: String, revision: Int, selectedID: String? = nil,
                             summaryDigest: String? = nil, stale: Bool = false) -> ScarecrowSummaryVersionList {
        .init(recordingID: address, revision: revision, inputDigest: input,
              selectedVersionID: selectedID, listDigest: listHash,
              versions: [version(selectedID == "v1", summaryDigest: summaryDigest, stale: stale,
                                 inputDigest: stale ? String(repeating: "f", count: 64) : input)],
              legacyProvenanceUnknown: false)
    }

    private func recordingRow(_ address: String) -> ScarecrowMacRecordingRow {
        .init(id: address, canonicalDirectoryName: address,
              recordedAt: Date(timeIntervalSince1970: 1), source: .local, byteCount: 100,
              location: .mac, transferBadge: nil, enabledActions: [.rename],
              audioURL: URL(fileURLWithPath: "/synthetic/audio.wav"), processingState: .complete)
    }

    private func document(_ address: String, revision: Int = 3,
                          selectedID: String? = nil,
                          receipts: [ScarecrowRecordingMutationReceipt] = []) -> ScarecrowRecordingDocument {
        .init(sessionID: address, sourceSHA256: source, revision: revision,
              entries: [.init(id: "line-1", lineIndex: 1, sourceDigest: "line-digest",
                              entryType: "transcript", source: "mic", elapsed: 1,
                              timestamp: "2026-10-05T10:00:00Z", text: "Original transcript",
                              originalText: "Original transcript")],
              receipts: receipts, summaryText: "Original summary", inputDigest: input,
              selectedSummaryVersionID: selectedID, selectedSummaryInputDigest: input,
              selectedSummaryStale: false)
    }

    private func receipt(address: String, mutationID: String, revision: Int,
                         versionID: String = "v1") throws -> ScarecrowRecordingMutationReceipt {
        .init(mutationID: mutationID, revision: revision, sourceSHA256: source,
              timestamp: Date(timeIntervalSince1970: 1), action: "select_summary",
              requestDigest: try ScarecrowRecordingIntent.digest(["action": "select_summary",
                  "version_id": versionID, "recording_id": address]), sessionID: address)
    }

    private func model(load: @escaping ScarecrowRecordingDetailViewModel.Load,
                       list: @escaping ScarecrowRecordingDetailViewModel.SummaryList,
                       read: ScarecrowRecordingDetailViewModel.SummaryRead? = nil,
                       select: ScarecrowRecordingDetailViewModel.SummarySelect? = nil) -> ScarecrowRecordingDetailViewModel {
        .init(load: load,
              edit: { _, _, _, _, _ in throw ScarecrowBridgeClientError.invalidFrame },
              undo: { _, _, _ in throw ScarecrowBridgeClientError.invalidFrame },
              summaryList: list, summaryRead: read, summarySelect: select)
    }

    private func wireVersion(_ id: String = "v1", selected: Bool) -> [String: Any] {
        ["version_id": id, "manifest_digest": manifest, "summary_digest": summary,
         "input_digest": input, "origin": "model", "parent": NSNull(),
         "selected": selected, "stale": false, "derivatives": [:],
         "qualification": ["loaded": true, "synthetic": NSNull()]]
    }

    private func page(recording: String, cursor: Int, rows: [[String: Any]], more: Bool,
                      selectedID: Any, revision: Int,
                      requestID: String = "ignored") -> ScarecrowRecordingDocumentResponse {
        .init(requestID: requestID, command: "recording_summary_list", ok: true, state: "idle",
              payload: ["recording_id": recording, "revision": revision,
                       "input_digest": input, "list_digest": listHash,
                       "selected_version_id": selectedID, "versions": rows, "has_more": more,
                       "next_cursor": cursor + rows.count, "legacy_provenance": NSNull()])
    }


    func testExplicitSelectionReloadsCanonicalDocumentAndRetainsOriginalSummary() async throws {
        let address = "recording-a"
        var stored = document(address)
        var sentMutationIDs: [String] = []
        let model = model(load: { _ in stored }, list: { address, revision, _ in
            self.versionList(address, revision: revision, selectedID: stored.selectedSummaryVersionID)
        }, select: { address, versionID, revision, _, mutationID in
            sentMutationIDs.append(mutationID)
            let accepted = try self.receipt(address: address, mutationID: mutationID, revision: revision + 1, versionID: versionID)
            stored = self.document(address, revision: revision + 1, selectedID: versionID, receipts: [accepted])
            return accepted
        })
        await model.select(recordingRow(address))
        XCTAssertTrue(model.canSelectSummaryVersion("v1"))
        await model.selectSummaryVersion("v1")
        XCTAssertEqual(sentMutationIDs.count, 1)
        XCTAssertEqual(model.document?.revision, 4)
        XCTAssertEqual(model.document?.selectedSummaryVersionID, "v1")
        XCTAssertEqual(model.document?.summaryText, "Original summary")
        XCTAssertEqual(model.entries.first?.originalText, "Original transcript")
        XCTAssertEqual(model.summaryVersionList?.selectedVersionID, "v1")
        XCTAssertFalse(model.hasPendingSummarySelection)
    }

    func testStaleVersionRemainsPreviewableButCannotBeSelected() async {
        let address = "recording-stale-version"
        let staleInput = String(repeating: "f", count: 64)
        let model = model(load: { self.document($0) }, list: { address, revision, _ in
            self.versionList(address, revision: revision, stale: true)
        }, read: { list, _ in
            .init(recordingID: list.recordingID, revision: list.revision,
                  inputDigest: list.inputDigest,
                  version: self.version(false, stale: true, inputDigest: staleInput), text: "Prior input preview")
        }, select: { _, _, _, _, _ in
            XCTFail("Stale versions must not submit a selection request")
            throw ScarecrowBridgeClientError.invalidFrame
        })
        await model.select(recordingRow(address))
        XCTAssertTrue(model.summaryVersions.first?.stale == true)
        XCTAssertFalse(model.canSelectSummaryVersion("v1"))
        await model.previewSummaryVersion("v1")
        XCTAssertEqual(model.summaryPreview?.text, "Prior input preview")
        XCTAssertFalse(model.isLoadingSummaryPreview)
    }

    func testUncertainSelectionReloadRetriesWithTheSameMutationID() async throws {
        let address = "recording-retry"
        var stored = document(address)
        var mutationIDs: [String] = []
        var attempts = 0
        let model = model(load: { _ in stored }, list: { address, revision, _ in
            self.versionList(address, revision: revision, selectedID: stored.selectedSummaryVersionID)
        }, select: { address, versionID, revision, _, mutationID in
            attempts += 1
            mutationIDs.append(mutationID)
            if attempts == 1 { throw ScarecrowBridgeClientError.unavailable("unknown transport outcome") }
            let accepted = try self.receipt(address: address, mutationID: mutationID, revision: revision + 1, versionID: versionID)
            stored = self.document(address, revision: revision + 1, selectedID: versionID, receipts: [accepted])
            return accepted
        })
        let row = recordingRow(address)
        await model.select(row)
        await model.selectSummaryVersion("v1")
        XCTAssertTrue(model.needsSummarySelectionReload)
        XCTAssertTrue(model.hasPendingSummarySelection)
        XCTAssertFalse(model.canSelectSummaryVersion("v1"))
        XCTAssertFalse(model.canEdit)
        XCTAssertFalse(model.canExport)
        XCTAssertFalse(model.canUndo)

        await model.select(row) // Canonical reread before retrying the uncertain intent.
        XCTAssertFalse(model.needsSummarySelectionReload)
        XCTAssertTrue(model.canRetrySummarySelection("v1"))
        XCTAssertFalse(model.canEdit)
        XCTAssertFalse(model.canExport)
        await model.selectSummaryVersion("v1")

        XCTAssertEqual(attempts, 2)
        XCTAssertEqual(mutationIDs.count, 2)
        XCTAssertEqual(mutationIDs[0], mutationIDs[1])
        XCTAssertEqual(model.document?.selectedSummaryVersionID, "v1")
        XCTAssertFalse(model.hasPendingSummarySelection)
        XCTAssertTrue(model.canEdit)
        XCTAssertTrue(model.canExport)
    }

    func testUnknownOutcomeReconcilesMatchingReceiptFromCanonicalReload() async throws {
        let address = "recording-receipt-reconcile"
        var stored = document(address)
        var sentID: String?
        let model = model(load: { _ in stored }, list: { address, revision, _ in
            self.versionList(address, revision: revision, selectedID: stored.selectedSummaryVersionID)
        }, select: { address, versionID, revision, _, mutationID in
            sentID = mutationID
            let accepted = try self.receipt(address: address, mutationID: mutationID,
                                            revision: revision + 1, versionID: versionID)
            stored = self.document(address, revision: revision + 1,
                                   selectedID: versionID, receipts: [accepted])
            throw ScarecrowBridgeClientError.unavailable("reply lost after durable selection")
        })
        let row = recordingRow(address)
        await model.select(row)
        await model.selectSummaryVersion("v1")
        XCTAssertTrue(model.hasPendingSummarySelection)
        XCTAssertTrue(model.needsSummarySelectionReload)
        await model.select(row)
        XCTAssertFalse(model.hasPendingSummarySelection)
        XCTAssertFalse(model.needsSummarySelectionReload)
        XCTAssertEqual(model.document?.selectedSummaryVersionID, "v1")
        XCTAssertEqual(model.summaryVersionList?.selectedVersionID, "v1")
        XCTAssertTrue(model.canEdit)
        XCTAssertNotNil(sentID)
    }

    func testMatchingSelectionReceiptClearsIntentAfterAnotherVersionBecomesCurrent() async throws {
        let address = "recording-receipt-followed-by-selection"
        var stored = document(address)
        var sentID: String?
        let model = model(load: { _ in stored }, list: { address, revision, _ in
            self.versionList(address, revision: revision, selectedID: stored.selectedSummaryVersionID)
        }, select: { address, versionID, revision, _, mutationID in
            sentID = mutationID
            let accepted = try self.receipt(address: address, mutationID: mutationID,
                                            revision: revision + 1, versionID: versionID)
            stored = self.document(address, revision: revision + 1,
                                   selectedID: versionID, receipts: [accepted])
            throw ScarecrowBridgeClientError.unavailable("selection reply lost")
        })
        let row = recordingRow(address)
        await model.select(row)
        await model.selectSummaryVersion("v1")
        let accepted = try receipt(address: address, mutationID: try XCTUnwrap(sentID),
                                   revision: 5, versionID: "v1")
        stored = document(address, revision: 5, selectedID: "v2", receipts: [accepted])

        await model.select(row)

        XCTAssertFalse(model.hasPendingSummarySelection)
        XCTAssertFalse(model.needsSummarySelectionReload)
        XCTAssertEqual(model.document?.selectedSummaryVersionID, "v2")
        XCTAssertEqual(model.summaryVersionList?.selectedVersionID, "v2")
        XCTAssertTrue(model.canEdit)
        XCTAssertTrue(model.canExport)
    }

    func testRevisionChangedWithoutReceiptCanDiscardIntentAndFenceLateList() async {
        let address = "recording-unresolved-discard"
        var stored = document(address)
        var holdNextList = false
        var pendingList: CheckedContinuation<ScarecrowSummaryVersionList, Error>?
        let model = model(load: { _ in stored }, list: { address, revision, _ in
            if holdNextList {
                holdNextList = false
                return try await withCheckedThrowingContinuation { pendingList = $0 }
            }
            return self.versionList(address, revision: revision, selectedID: stored.selectedSummaryVersionID)
        }, select: { _, _, _, _, _ in
            throw ScarecrowBridgeClientError.unavailable("selection outcome unknown")
        })
        let row = recordingRow(address)
        await model.select(row)
        await model.selectSummaryVersion("v1")
        XCTAssertTrue(model.hasPendingSummarySelection)

        stored = document(address, revision: 4)
        await model.select(row)
        XCTAssertTrue(model.needsSummarySelectionReload)
        XCTAssertTrue(model.hasPendingSummarySelection)
        XCTAssertNotNil(model.summaryVersionError)
        XCTAssertFalse(model.canEdit)
        XCTAssertFalse(model.canExport)

        holdNextList = true
        let listReload = Task { await model.reloadSummaryVersions() }
        for _ in 0..<200 where pendingList == nil { await Task.yield() }
        XCTAssertNotNil(pendingList)
        model.discardPendingSummarySelection()
        XCTAssertFalse(model.hasPendingSummarySelection)
        XCTAssertTrue(model.needsSummarySelectionReload)
        XCTAssertTrue(model.summaryVersionError?.contains("discarded locally") == true)
        XCTAssertNil(model.summaryVersionList)

        pendingList?.resume(returning: versionList(address, revision: 4))
        await listReload.value
        XCTAssertTrue(model.needsSummarySelectionReload)
        XCTAssertTrue(model.summaryVersionError?.contains("discarded locally") == true)
        XCTAssertNil(model.summaryVersionList)

        await model.select(row)
        XCTAssertFalse(model.hasPendingSummarySelection)
        XCTAssertFalse(model.needsSummarySelectionReload)
        XCTAssertTrue(model.canEdit)
        XCTAssertTrue(model.canExport)
    }

    func testFailedSummaryListCanBeExplicitlyRetried() async {
        let address = "recording-list-retry"
        var attempts = 0
        let model = model(load: { _ in self.document(address) }, list: { address, revision, _ in
            attempts += 1
            if attempts == 2 { throw ScarecrowBridgeClientError.unavailable("temporary list failure") }
            return self.versionList(address, revision: revision)
        })
        await model.select(recordingRow(address))
        XCTAssertEqual(model.summaryVersions.map(\.versionID), ["v1"])
        await model.reloadSummaryVersions()
        XCTAssertNil(model.summaryVersionList)
        XCTAssertFalse(model.isLoadingSummaryVersions)
        XCTAssertNotNil(model.summaryVersionError)
        await model.reloadSummaryVersions()
        XCTAssertEqual(attempts, 3)
        XCTAssertEqual(model.summaryVersions.map(\.versionID), ["v1"])
        XCTAssertNil(model.summaryVersionError)
    }

    func testModelPublishesOnlyContextMatchedSummaryPreviewAndEndsProgressOnMismatch() async {
        let address = "recording-preview-validation"
        let good = model(load: { self.document($0) }, list: { address, revision, _ in
            self.versionList(address, revision: revision)
        }, read: { list, _ in
            .init(recordingID: list.recordingID, revision: list.revision,
                  inputDigest: list.inputDigest, version: self.version(false), text: "Verified preview")
        })
        await good.select(recordingRow(address))
        await good.previewSummaryVersion("v1")
        XCTAssertEqual(good.summaryPreview?.text, "Verified preview")
        XCTAssertFalse(good.isLoadingSummaryPreview)

        let mismatched = model(load: { self.document($0) }, list: { address, revision, _ in
            self.versionList(address, revision: revision)
        }, read: { list, _ in
            .init(recordingID: list.recordingID, revision: list.revision + 1,
                  inputDigest: list.inputDigest, version: self.version(false), text: "Foreign revision")
        })
        await mismatched.select(recordingRow(address))
        await mismatched.previewSummaryVersion("v1")
        XCTAssertNil(mismatched.summaryPreview)
        XCTAssertFalse(mismatched.isLoadingSummaryPreview)
    }

    func testRecordingSwitchFencesLateListReply() async {
        let first = "recording-list-first", second = "recording-list-second"
        var firstList: CheckedContinuation<ScarecrowSummaryVersionList, Error>?
        let model = model(load: { self.document($0) }, list: { address, revision, _ in
            if address == first {
                return try await withCheckedThrowingContinuation { firstList = $0 }
            }
            return self.versionList(address, revision: revision)
        })
        let firstLoad = Task { await model.select(recordingRow(first)) }
        for _ in 0..<200 where firstList == nil { await Task.yield() }
        XCTAssertNotNil(firstList)
        await model.select(recordingRow(second))
        firstList?.resume(returning: versionList(first, revision: 3))
        await firstLoad.value
        XCTAssertEqual(model.row?.canonicalDirectoryName, second)
        XCTAssertEqual(model.document?.sessionID, second)
        XCTAssertEqual(model.summaryVersionList?.recordingID, second)
        XCTAssertFalse(model.isLoadingSummaryVersions)
    }

    func testRecordingSwitchFencesLatePreviewReply() async {
        let first = "recording-preview-first", second = "recording-preview-second"
        var preview: CheckedContinuation<ScarecrowSummaryVersionPreview, Error>?
        let model = model(load: { self.document($0) }, list: { address, revision, _ in
            self.versionList(address, revision: revision)
        }, read: { list, _ in
            if list.recordingID == first {
                return try await withCheckedThrowingContinuation { preview = $0 }
            }
            return .init(recordingID: list.recordingID, revision: list.revision,
                         inputDigest: list.inputDigest, version: self.version(false), text: "new")
        })
        await model.select(recordingRow(first))
        let read = Task { await model.previewSummaryVersion("v1") }
        for _ in 0..<200 where preview == nil { await Task.yield() }
        XCTAssertNotNil(preview)
        await model.select(recordingRow(second))
        preview?.resume(returning: .init(recordingID: first, revision: 3, inputDigest: input,
                                         version: version(false), text: "old"))
        await read.value
        XCTAssertEqual(model.row?.canonicalDirectoryName, second)
        XCTAssertNil(model.summaryPreview)
        XCTAssertFalse(model.isLoadingSummaryPreview)
    }

    func testRecordingSwitchFencesLateSelectionAndKeepsPendingIntentForOriginalRoot() async throws {
        let first = "recording-select-first", second = "recording-select-second"
        var pendingSelection: CheckedContinuation<ScarecrowRecordingMutationReceipt, Error>?
        let model = model(load: { self.document($0) }, list: { address, revision, _ in
            self.versionList(address, revision: revision)
        }, select: { address, _, revision, _, mutationID in
            if address == first {
                return try await withCheckedThrowingContinuation { pendingSelection = $0 }
            }
            return try self.receipt(address: address, mutationID: mutationID, revision: revision + 1)
        })
        await model.select(recordingRow(first))
        let selection = Task { await model.selectSummaryVersion("v1") }
        for _ in 0..<200 where pendingSelection == nil { await Task.yield() }
        XCTAssertNotNil(pendingSelection)
        await model.select(recordingRow(second))
        pendingSelection?.resume(returning: try receipt(address: first, mutationID: "accepted-late", revision: 4))
        await selection.value
        XCTAssertEqual(model.document?.sessionID, second)
        XCTAssertNil(model.document?.selectedSummaryVersionID)
        XCTAssertFalse(model.isSelectingSummaryVersion)

        await model.select(recordingRow(first))
        XCTAssertTrue(model.hasPendingSummarySelection)
        XCTAssertTrue(model.canRetrySummarySelection("v1"))
    }

    func testPendingSelectionIntentIsScopedToRecordingsRoot() async throws {
        let address = "Renamed Café"
        var oldMutationID: String?
        let oldModel = model(load: { self.document($0) }, list: { address, revision, _ in
            self.versionList(address, revision: revision)
        }, select: { _, _, _, _, mutationID in
            oldMutationID = mutationID
            throw ScarecrowBridgeClientError.unavailable("uncertain")
        })
        await oldModel.select(recordingRow(address))
        await oldModel.selectSummaryVersion("v1")
        XCTAssertTrue(oldModel.hasPendingSummarySelection)

        let bridge = SummaryVersionModelBridge()
        var newRootMutationID: String?
        var sentSourceSHA256: String?
        bridge.handler = { name, payload, requestID in
            if name == "recording_document" {
                return .init(requestID: requestID, command: name, ok: true, state: "idle", payload: [
                    "session_id": address, "source_sha256": self.source, "revision": 3,
                    "has_conflict": false, "is_read_only": false, "has_more": false,
                    "entries": [], "history": [], "receipts": [], "summary_chunks": [],
                    "retained_corrections": [], "summary_available": false,
                    "input_digest": self.input, "selected_summary_version_id": NSNull(),
                ])
            }
            if name == "recording_summary_list" {
                return self.page(recording: address, cursor: 0,
                                 rows: [self.wireVersion(selected: false)], more: false,
                                 selectedID: NSNull(), revision: 3, requestID: requestID)
            }
            if name == "recording_summary_select" {
                newRootMutationID = payload["mutation_id"] as? String
                sentSourceSHA256 = payload["expected_source_sha256"] as? String
                return .init(requestID: requestID, command: name, ok: false, state: "idle",
                             payload: [:], errorCode: "timeout", error: "uncertain")
            }
            throw ScarecrowBridgeClientError.invalidFrame
        }
        let newClient = ScarecrowRecordingDocumentClient(bridge: bridge,
            recordingsDirectory: URL(fileURLWithPath: "/different-library-root"))
        oldModel.reconfigure(client: newClient)
        await oldModel.select(recordingRow(address))
        XCTAssertFalse(oldModel.hasPendingSummarySelection)
        XCTAssertTrue(oldModel.canSelectSummaryVersion("v1"))
        XCTAssertNotNil(oldMutationID)
        await oldModel.selectSummaryVersion("v1")
        XCTAssertNotNil(newRootMutationID)
        XCTAssertNotEqual(oldMutationID, newRootMutationID)
        XCTAssertEqual(sentSourceSHA256, source, "Selection must fence on the loaded transcript digest")
    }
}
