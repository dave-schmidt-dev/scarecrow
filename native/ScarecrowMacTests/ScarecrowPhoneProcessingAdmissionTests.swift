import CryptoKit
import Foundation
import XCTest
@_spi(Testing) import ScarecrowMac
import ScarecrowShared

@MainActor
final class ScarecrowPhoneProcessingAdmissionTests: XCTestCase {
    func testPM1AndPM2CommitUnderPairADropsReceiptRestartsAndRejectsPairB() async throws {
        let destination = try temporaryDirectory(for: self)
        let pairA = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        let pairB = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
        let audio = Data("phone-admission-audio".utf8)
        let package = try makePackage(audio: audio, sessionSuffix: "a", createdAt: 1_777_100_100)

        let committer = ScarecrowMacCanonicalCommitter(recordingsDirectory: destination)
        let committed = try await committer.commit(package, pairID: pairA, onProgress: { _ in })
        XCTAssertEqual(committed.disposition, .imported)
        XCTAssertEqual(committed.pairID, pairA)
        let receiptURL = try XCTUnwrap(committed.receiptURL)
        let directory = receiptURL.deletingLastPathComponent()
        let admission = try XCTUnwrap(ScarecrowPhoneProcessingAdmissionDocument.load(from: directory))
        XCTAssertEqual(admission.pairID, pairA)
        XCTAssertEqual(admission.sessionID, package.document.sessionID)
        XCTAssertEqual(admission.directory, directory.lastPathComponent)

        // Drop the receipt before acknowledgement: the durable archive and
        // pair binding remain, and composition restart reconciles without
        // another upload.
        var admitCalls = 0
        var reconcileCalls = 0
        let owner = ScarecrowPhoneProcessingAdmission(recordingsDirectory: destination) { name, payload in
            if name == "phone_import_admit" {
                admitCalls += 1
                XCTAssertEqual(payload["pair_id"] as? String, pairA)
                return [
                    "directory": directory.lastPathComponent,
                    "session_id": package.document.sessionID,
                    "pair_id": pairA,
                    "intent_id": admission.intentID,
                    "intent_digest": admission.intentDigest,
                    "state": "processing",
                    "phase": "diarize",
                    "held": false,
                    "defer_reason": NSNull(),
                    "completed": false,
                    "transfer_received": true,
                ]
            }
            if name == "phone_import_reconcile" {
                reconcileCalls += 1
                return ["admitted": 1, "deferred": 0, "completed": 0, "skipped": 0, "results": []]
            }
            XCTFail("unexpected command \(name)")
            return [:]
        }
        owner.notePublished(pairID: pairA, result: committed)
        try await Task.sleep(nanoseconds: 200_000_000)
        XCTAssertEqual(admitCalls, 1)

        owner.reconcileOnStartup()
        try await Task.sleep(nanoseconds: 200_000_000)
        XCTAssertEqual(reconcileCalls, 1)

        let replay = try await committer.commit(package, pairID: pairB, onProgress: { _ in })
        XCTAssertEqual(replay.disposition, .duplicate)
        XCTAssertEqual(replay.pairID, pairA)
        let rebound = try XCTUnwrap(ScarecrowPhoneProcessingAdmissionDocument.load(from: directory))
        XCTAssertEqual(rebound.pairID, pairA)
        XCTAssertNotEqual(rebound.pairID, pairB)
    }

    func testPM3CatalogExposesModelUnavailableHeldAndPendingDecisionTogether() async throws {
        let destination = try temporaryDirectory(for: self)
        let pairID = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
        let audio = Data("catalog-phone-audio".utf8)
        let package = try makePackage(audio: audio, sessionSuffix: "c", createdAt: 1_777_100_200)
        let committer = ScarecrowMacCanonicalCommitter(recordingsDirectory: destination)

        let committed = try await committer.commit(package, pairID: pairID, onProgress: { _ in })
        let directory = try XCTUnwrap(committed.receiptURL).deletingLastPathComponent()
        var admission = try XCTUnwrap(ScarecrowPhoneProcessingAdmissionDocument.load(from: directory))

        // model-unavailable
        admission.state = "deferred"
        admission.deferReason = "model_unavailable"
        try admission.canonicalData().writeOwnerOnly(
            to: directory.appendingPathComponent(ScarecrowPhoneProcessingAdmissionDocument.filename))
        var rows = try ScarecrowMacRecordingCatalog(recordingsDirectory: destination).load()
        var row = try XCTUnwrap(rows.first)
        XCTAssertEqual(row.transferBadge, .received)
        XCTAssertEqual(row.processingState, .interrupted)
        XCTAssertTrue(row.enabledActions.contains(.recover))
        XCTAssertTrue(row.enabledActions.contains(.trash), "A verified, idle iPhone import can be moved to Trash")
        XCTAssertTrue(row.isTrashableInterruptedPhoneImport)
        if case .phoneImportResume(_, let boundPair, _, _) = row.recoveryDisposition {
            XCTAssertEqual(boundPair, pairID)
        } else {
            XCTFail("expected phone import resume for model-unavailable")
        }

        // held
        admission.state = "held"
        admission.deferReason = nil
        try admission.canonicalData().writeOwnerOnly(
            to: directory.appendingPathComponent(ScarecrowPhoneProcessingAdmissionDocument.filename))
        let heldMarker: [String: Any] = [
            "owner": "local-capture",
            "origin": "phone-import",
            "intent_id": admission.intentID,
            "intent_digest": admission.intentDigest,
            "phase": "diarize",
            "import_held": true,
            "pid": getpid(),
            "create_time": Date().timeIntervalSince1970,
        ]
        try JSONSerialization.data(withJSONObject: heldMarker, options: [.sortedKeys])
            .writeOwnerOnly(to: directory.appendingPathComponent(".active"))
        rows = try ScarecrowMacRecordingCatalog(recordingsDirectory: destination).load()
        row = try XCTUnwrap(rows.first)
        XCTAssertEqual(row.transferBadge, .received)
        XCTAssertEqual(row.processingState, .interrupted)
        XCTAssertTrue(row.enabledActions.contains(.recover))
        XCTAssertFalse(row.enabledActions.contains(.trash), "A live held import owner keeps its files protected")

        // pending decision
        let decisionMarker: [String: Any] = [
            "owner": "local-capture",
            "origin": "phone-import",
            "intent_id": admission.intentID,
            "intent_digest": admission.intentDigest,
            "phase": "awaiting-decision",
            "import_held": false,
            "pid": getpid(),
            "create_time": Date().timeIntervalSince1970,
        ]
        try JSONSerialization.data(withJSONObject: decisionMarker, options: [.sortedKeys])
            .writeOwnerOnly(to: directory.appendingPathComponent(".active"))
        rows = try ScarecrowMacRecordingCatalog(recordingsDirectory: destination).load()
        row = try XCTUnwrap(rows.first)
        XCTAssertEqual(row.transferBadge, .received)
        XCTAssertEqual(row.processingState, .awaitingDecision)
        XCTAssertFalse(row.enabledActions.contains(.trash), "An unanswered speaker decision stays protected")
        if case .unavailable = row.recoveryDisposition {
            // Speakers stay on Mac; transfer success remains independent.
        } else {
            XCTFail("expected unavailable recovery while awaiting decision")
        }

        // Completion is written just before the pipeline releases .active.
        // A crash in that interval must remain recoverable in the catalog.
        var finalizingMarker = decisionMarker
        finalizingMarker["phase"] = "review"
        try JSONSerialization.data(withJSONObject: finalizingMarker, options: [.sortedKeys])
            .writeOwnerOnly(to: directory.appendingPathComponent(".active"))
        let completion: [String: Any] = [
            "version": 1,
            "pair_id": pairID,
            "session_id": admission.sessionID,
            "recording_id": admission.directory,
            "receipt_sha256": admission.receiptSHA256,
            "intent_id": admission.intentID,
            "intent_digest": admission.intentDigest,
            "completed_at": Date().timeIntervalSince1970,
        ]
        try JSONSerialization.data(withJSONObject: completion, options: [.sortedKeys])
            .writeOwnerOnly(to: directory.appendingPathComponent("phone_import_complete.json"))
        rows = try ScarecrowMacRecordingCatalog(recordingsDirectory: destination).load()
        row = try XCTUnwrap(rows.first)
        XCTAssertEqual(row.processingState, .processing)

        try FileManager.default.removeItem(at: directory.appendingPathComponent(".active"))
        rows = try ScarecrowMacRecordingCatalog(recordingsDirectory: destination).load()
        row = try XCTUnwrap(rows.first)
        XCTAssertEqual(row.processingState, .complete)
        var foreignProof = completion
        foreignProof["pair_id"] = "ffffffff-ffff-4fff-8fff-ffffffffffff"
        try JSONSerialization.data(withJSONObject: foreignProof, options: [.sortedKeys])
            .writeOwnerOnly(to: directory.appendingPathComponent("phone_import_complete.json"))
        let foreignRow = try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: destination).load().first)
        XCTAssertEqual(foreignRow.transferBadge, .received)
        XCTAssertNotEqual(foreignRow.processingState, .complete)
    }

    func testVerifiedInterruptedPhoneImportCanBeTrashedWithoutTranscriptButLiveOwnerCannot() async throws {
        let destination = try temporaryDirectory(for: self)
        let pairID = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
        let package = try makePackage(audio: Data("receipt-only-phone-import".utf8), sessionSuffix: "e", createdAt: 1_777_100_250)
        let committed = try await ScarecrowMacCanonicalCommitter(recordingsDirectory: destination)
            .commit(package, pairID: pairID, onProgress: { _ in })
        let directory = try XCTUnwrap(committed.receiptURL).deletingLastPathComponent()
        try FileManager.default.removeItem(at: directory.appendingPathComponent("transcript.jsonl"))
        let admission = try XCTUnwrap(ScarecrowPhoneProcessingAdmissionDocument.load(from: directory))
        let marker: [String: Any] = [
            "owner": "local-capture",
            "origin": "phone-import",
            "intent_id": admission.intentID,
            "intent_digest": admission.intentDigest,
            "phase": "diarize",
            "import_held": false,
            "pid": Int(Int32.max),
            "create_time": 1.0,
        ]
        let markerURL = directory.appendingPathComponent(".active")
        try JSONSerialization.data(withJSONObject: marker, options: [.sortedKeys]).writeOwnerOnly(to: markerURL)

        var row = try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: destination).load().first)
        XCTAssertEqual(row.processingState, .interrupted)
        XCTAssertTrue(row.enabledActions.contains(.trash))
        XCTAssertTrue(row.isTrashableInterruptedPhoneImport)
        XCTAssertEqual(row.artifacts.first(where: { $0.kind == .transcript }), nil)
        let receiptBytes = try Data(contentsOf: directory.appendingPathComponent("phone_import.json"))
        let receiptDigest = SHA256.hash(data: receiptBytes).map { String(format: "%02x", $0) }.joined()
        XCTAssertEqual(row.phoneImportReceiptSHA256, receiptDigest)

        var liveHeldMarker = marker
        liveHeldMarker["import_held"] = true
        liveHeldMarker["pid"] = Int(getpid())
        liveHeldMarker["create_time"] = Date().timeIntervalSince1970
        try JSONSerialization.data(withJSONObject: liveHeldMarker, options: [.sortedKeys]).writeOwnerOnly(to: markerURL)
        row = try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: destination).load().first)
        XCTAssertEqual(row.processingState, .interrupted)
        XCTAssertFalse(row.enabledActions.contains(.trash))
        XCTAssertFalse(row.isTrashableInterruptedPhoneImport)

        var liveMarker = liveHeldMarker
        liveMarker["import_held"] = false
        try JSONSerialization.data(withJSONObject: liveMarker, options: [.sortedKeys]).writeOwnerOnly(to: markerURL)
        row = try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: destination).load().first)
        XCTAssertEqual(row.processingState, .processing)
        XCTAssertTrue(row.enabledActions.contains(.rename), "Active rows keep their existing non-Trash actions")
        XCTAssertTrue(row.enabledActions.contains(.editDetails), "Active rows keep their existing non-Trash actions")
        XCTAssertFalse(row.enabledActions.contains(.trash))

        var foreignMarker = marker
        foreignMarker["owner"] = "foreign-owner"
        try JSONSerialization.data(withJSONObject: foreignMarker, options: [.sortedKeys]).writeOwnerOnly(to: markerURL)
        row = try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: destination).load().first)
        XCTAssertEqual(row.processingState, .interruptedRecordingManual)
        XCTAssertFalse(row.enabledActions.contains(.trash))
    }

    func testPublishedCallbackRunsBeforeReceiptAcknowledgementWindow() async throws {
        let destination = try temporaryDirectory(for: self)
        let pairID = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
        let audio = Data("published-before-receipt".utf8)
        let package = try makePackage(audio: audio, sessionSuffix: "d", createdAt: 1_777_100_300)
        let committer = ScarecrowMacCanonicalCommitter(recordingsDirectory: destination)
        let committed = try await committer.commit(package, pairID: pairID, onProgress: { _ in })

        var published = false
        let admission = ScarecrowPhoneProcessingAdmission(recordingsDirectory: destination) { name, _ in
            if name == "phone_import_admit" {
                published = true
            }
            return [
                "directory": committed.receiptURL!.deletingLastPathComponent().lastPathComponent,
                "session_id": package.document.sessionID,
                "pair_id": pairID,
                "intent_id": package.document.sessionID,
                "intent_digest": try! committed.receipt!.receiptDigest(),
                "state": "processing",
                "phase": "diarize",
                "held": false,
                "completed": false,
                "transfer_received": true,
            ]
        }
        // Durable publication alone is enough; receipt send can fail afterwards.
        admission.notePublished(pairID: pairID, result: committed)
        try await Task.sleep(nanoseconds: 200_000_000)
        XCTAssertTrue(published)
        XCTAssertNotNil(ScarecrowPhoneProcessingAdmissionDocument.load(
            from: committed.receiptURL!.deletingLastPathComponent()))
    }

    func testBusyAdmissionRetriesWhenMacBecomesIdleWithoutAnotherUpload() async throws {
        let destination = try temporaryDirectory(for: self)
        let pairID = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"
        let package = try makePackage(
            audio: Data("busy-retry-audio".utf8), sessionSuffix: "e", createdAt: 1_777_100_400)
        let committer = ScarecrowMacCanonicalCommitter(recordingsDirectory: destination)
        let committed = try await committer.commit(package, pairID: pairID, onProgress: { _ in })
        let directory = try XCTUnwrap(committed.receiptURL).deletingLastPathComponent()
        var admitCalls = 0
        let owner = ScarecrowPhoneProcessingAdmission(recordingsDirectory: destination) { name, payload in
            guard name == "phone_import_admit" else {
                XCTFail("unexpected command \(name)")
                return [:]
            }
            XCTAssertEqual(payload["resume"] as? Bool, false, "automatic publication must not request hold release")
            admitCalls += 1
            let busy = admitCalls == 1
            return [
                "directory": directory.lastPathComponent,
                "session_id": package.document.sessionID,
                "pair_id": pairID,
                "intent_id": package.document.sessionID,
                "intent_digest": try XCTUnwrap(committed.receipt).receiptDigest(),
                "state": busy ? "deferred" : "processing",
                "phase": NSNull(),
                "held": false,
                "defer_reason": busy ? "busy" : NSNull(),
                "completed": false,
                "transfer_received": true,
            ]
        }

        owner.notePublished(pairID: pairID, result: committed)
        try await Task.sleep(nanoseconds: 1_300_000_000)
        XCTAssertEqual(admitCalls, 2, "the published import should retry after temporary busy clears")
    }

    func testExplicitHoldDoesNotRetryAdmission() async throws {
        let destination = try temporaryDirectory(for: self)
        let pairID = "ffffffff-ffff-4fff-8fff-ffffffffffff"
        let package = try makePackage(
            audio: Data("held-import-audio".utf8), sessionSuffix: "f", createdAt: 1_777_100_500)
        let committer = ScarecrowMacCanonicalCommitter(recordingsDirectory: destination)
        let committed = try await committer.commit(package, pairID: pairID, onProgress: { _ in })
        let directory = try XCTUnwrap(committed.receiptURL).deletingLastPathComponent()
        var admitCalls = 0
        let owner = ScarecrowPhoneProcessingAdmission(recordingsDirectory: destination) { name, _ in
            guard name == "phone_import_admit" else {
                XCTFail("unexpected command \(name)")
                return [:]
            }
            admitCalls += 1
            return [
                "directory": directory.lastPathComponent,
                "session_id": package.document.sessionID,
                "pair_id": pairID,
                "intent_id": package.document.sessionID,
                "intent_digest": try XCTUnwrap(committed.receipt).receiptDigest(),
                "state": "held",
                "phase": NSNull(),
                "held": true,
                "defer_reason": NSNull(),
                "completed": false,
                "transfer_received": true,
            ]
        }

        owner.notePublished(pairID: pairID, result: committed)
        try await Task.sleep(nanoseconds: 1_300_000_000)
        XCTAssertEqual(admitCalls, 1, "an explicit hold must remain user controlled")
    }

    func testExplicitResumeRequestsHoldRelease() async throws {
        let destination = try temporaryDirectory(for: self)
        var commandName: String?
        var sentPayload: [String: Any]?
        let owner = ScarecrowPhoneProcessingAdmission(recordingsDirectory: destination) { name, payload in
            commandName = name
            sentPayload = payload
            return [
                "directory": "recording",
                "session_id": "11111111-1111-4111-8111-111111111111",
                "pair_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
                "intent_id": "11111111-1111-4111-8111-111111111111",
                "intent_digest": String(repeating: "a", count: 64),
                "state": "processing",
                "phase": NSNull(),
                "held": false,
                "defer_reason": NSNull(),
                "completed": false,
                "transfer_received": true,
            ]
        }

        _ = try await owner.resume(
            directory: "recording",
            pairID: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
            intentID: "11111111-1111-4111-8111-111111111111",
            intentDigest: String(repeating: "a", count: 64))
        XCTAssertEqual(commandName, "phone_import_resume")
        XCTAssertEqual(sentPayload?["resume"] as? Bool, true)
    }

    func testStartupReconcileRetriesAChangedIndexAfterBusyResponse() async throws {
        let destination = try temporaryDirectory(for: self)
        let retried = expectation(description: "Re-read the import index")
        var calls = 0
        let owner = ScarecrowPhoneProcessingAdmission(recordingsDirectory: destination) { name, _ in
            XCTAssertEqual(name, "phone_import_reconcile")
            calls += 1
            if calls == 1 {
                throw ScarecrowBridgeClientError.commandFailed("phone_import_busy", code: "busy")
            }
            retried.fulfill()
            return ["results": []]
        }
        owner.reconcileOnStartup()
        await fulfillment(of: [retried], timeout: 5)
        XCTAssertEqual(calls, 2)
    }

    func testStartupReconcileRetriesBusyImportUntilProcessorIsIdle() async throws {
        let destination = try temporaryDirectory(for: self)
        var reconcileCalls = 0
        let owner = ScarecrowPhoneProcessingAdmission(recordingsDirectory: destination) { name, _ in
            guard name == "phone_import_reconcile" else {
                XCTFail("unexpected command \(name)")
                return [:]
            }
            reconcileCalls += 1
            let busy = reconcileCalls == 1
            return [
                "admitted": busy ? 0 : 1,
                "deferred": busy ? 1 : 0,
                "completed": 0,
                "skipped": 0,
                "results": [[
                    "state": busy ? "deferred" : "processing",
                    "held": false,
                    "defer_reason": busy ? "busy" as Any : NSNull(),
                    "completed": false,
                ]],
            ]
        }

        owner.reconcileOnStartup()
        try await Task.sleep(nanoseconds: 1_300_000_000)
        XCTAssertEqual(reconcileCalls, 2, "startup reconciliation should retry transient busy imports")
    }

    private func makePackage(
        audio: Data,
        sessionSuffix: String,
        createdAt: TimeInterval
    ) throws -> ScarecrowMacCanonicalPackage {
        let digest = SHA256.hash(data: audio).map { String(format: "%02x", $0) }.joined()
        let made = try SessionManifestDocument.make(
            sessionID: "10000000-0000-4000-8000-00000000000\(sessionSuffix)",
            chunkSHA256: digest,
            chunkBytes: Int64(audio.count),
            createdAt: Date(timeIntervalSince1970: createdAt))
        return .init(
            document: made.document,
            manifestDigest: made.manifestDigest,
            audioData: audio,
            eventsData: nil)
    }
}
