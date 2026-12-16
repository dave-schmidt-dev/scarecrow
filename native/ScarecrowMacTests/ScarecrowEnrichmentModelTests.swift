import Foundation
@testable import ScarecrowMac
import XCTest

@MainActor
final class ScarecrowEnrichmentModelTests: XCTestCase {
    private func settle(_ condition: @escaping @MainActor () -> Bool) async {
        let end = Date().addingTimeInterval(3)
        while Date() < end {
            if condition() { return }
            try? await Task.sleep(for: .milliseconds(5))
        }
        XCTFail("bounded model progress did not settle")
    }
    func testConfigurationRetainsUnknownCommandIDAndRequiresMatchingReceipt() async throws {
        let bridge = EnrichmentTestBridge()
        var attempts: [String] = []
        var fail = true
        bridge.handler = { fields in
            switch fields["action"] as? String {
            case "catalog_read":
                var raw = EnrichmentFixture.configuration(); raw["entries"] = []; raw["next_cursor"] = NSNull(); return raw
            case "settings_update":
                let id = fields["command_id"] as! String; attempts.append(id)
                if fail { fail = false; throw ScarecrowBridgeClientError.unavailable("synthetic timeout") }
                var raw = EnrichmentFixture.configuration(mode: "off", revision: 2)
                raw["receipt"] = ["command_id": id, "action": "settings_update", "revision": 2,
                    "request_digest": try ScarecrowEnrichmentConfigurationModel.intentDigest("settings_update", fields)]
                return raw
            default: return EnrichmentFixture.configuration()
            }
        }
        let model = ScarecrowEnrichmentConfigurationModel(); model.configure(bridge: bridge)
        await settle { model.configuration != nil && !model.isBusy }
        let unconfirmed = await model.setMode(.off)
        XCTAssertFalse(unconfirmed)
        XCTAssertTrue(model.hasPending); XCTAssertTrue(model.isEnabled)
        let restored = ScarecrowEnrichmentConfigurationModel(); restored.configure(bridge: bridge)
        await settle { restored.configuration != nil && !restored.isBusy }
        restored.restorePending(model.pendingArchive)
        let retried = await restored.retryPending()
        XCTAssertTrue(retried)
        XCTAssertEqual(attempts.count, 2); XCTAssertEqual(attempts[0], attempts[1])
        XCTAssertFalse(restored.hasPending); XCTAssertFalse(restored.isEnabled)
    }
    func testOldConfiguredClientCannotDisconnectReplacement() async throws {
        let old = EnrichmentTestBridge()
        var resumeOld: CheckedContinuation<[String: Any], Never>?
        old.handler = { _ in await withCheckedContinuation { resumeOld = $0 } }
        let model = ScarecrowEnrichmentConfigurationModel(); model.configure(bridge: old)
        await settle { resumeOld != nil }
        let replacement = EnrichmentTestBridge()
        replacement.handler = { fields in
            var raw = EnrichmentFixture.configuration(); raw["entries"] = []; raw["next_cursor"] = NSNull(); return raw
        }
        model.configure(bridge: replacement)
        await settle { model.configuration != nil && !model.isBusy }
        let calls = replacement.calls.count
        old.connected(false)
        XCTAssertNotNil(model.configuration)
        XCTAssertEqual(replacement.calls.count, calls)
        resumeOld?.resume(returning: EnrichmentFixture.configuration())
    }
    func testLateAResponseCannotReplaceBSelection() async throws {
        let bridge = EnrichmentTestBridge()
        var resumeA: CheckedContinuation<[String: Any], Never>?
        bridge.handler = { fields in
            switch fields["action"] as? String {
            case "resolve":
                let address = fields["address"] as! String
                if address == "a" { return await withCheckedContinuation { resumeA = $0 } }
                return ["recording_id": address, "address": address, "status": "current"]
            case "snapshot": return EnrichmentFixture.snapshot(id: fields["recording_id"] as! String)
            default: return EnrichmentFixture.configuration()
            }
        }
        let model = ScarecrowEnrichmentModel(); model.configure(bridge: bridge)
        model.select(address: "a")
        await settle { resumeA != nil }
        model.select(address: "b")
        await settle { model.snapshot?.binding.recordingID == "b" }
        resumeA?.resume(returning: ["recording_id": "a", "address": "a", "status": "current"])
        try? await Task.sleep(for: .milliseconds(15))
        XCTAssertEqual(model.snapshot?.binding.recordingID, "b")
    }
    func testUndoCanRestoreAcceptedDecisionRatherThanAlwaysProposed() async throws {
        let bridge = EnrichmentTestBridge()
        var undone = false
        bridge.handler = { fields in
            switch fields["action"] as? String {
            case "resolve": return ["recording_id": "recording", "address": "recording", "status": "current"]
            case "snapshot": return EnrichmentFixture.snapshot(state: undone ? "accepted" : "rejected", revision: undone ? 3 : 2)
            case "receipt": return ["receipt": NSNull()]
            case "undo":
                undone = true
                return ["receipt": ["command_id": fields["command_id"]!, "kind": "undo", "document_revision": 3,
                    "reference_id": "ref_one", "decision_revision": 3, "result_state": "accepted",
                    "request_digest": try ScarecrowRecordingIntent.digest(["kind": "undo", "reference_id": "ref_one", "expected": 2, "state": NSNull()])]]
            default: return EnrichmentFixture.configuration()
            }
        }
        let model = ScarecrowEnrichmentModel(); model.configure(bridge: bridge); model.select(address: "recording")
        await settle { !model.items.isEmpty && !model.isBusy }
        await model.decide(model.items[0], action: "undo")
        await settle { model.items.first?.state == .accepted && !model.isBusy }
        XCTAssertNil(model.pendingReferenceID)
        XCTAssertNil(model.errorMessage)
    }
    func testProgressEventsFenceSequenceGenerationAndOperation() async throws {
        let bridge = EnrichmentTestBridge()
        var revision = 0
        bridge.handler = { fields in
            switch fields["action"] as? String {
            case "resolve": return ["recording_id": "recording", "address": "recording", "status": "current"]
            case "snapshot": return EnrichmentFixture.snapshot(revision: revision)
            default: return EnrichmentFixture.configuration()
            }
        }
        let model = ScarecrowEnrichmentModel(); model.configure(bridge: bridge); model.select(address: "recording")
        await settle { model.snapshot != nil && !model.isBusy }
        func progress(_ sequence: Int, _ generation: Int, _ operation: String) throws {
            let update = try ScarecrowEnrichmentUpdate.decode(["sequence": sequence,
                "payload": ["recording_id": "recording", "operation_id": operation,
                    "generation": generation, "status": "running"]])
            for handler in Array(bridge.listeners.values) { handler(.update(update, bridge.epoch)) }
        }
        revision = 1
        try progress(10, 2, "operation-two")
        await settle { model.snapshot?.binding.revision == 1 && !model.isBusy }
        let calls = bridge.calls.count
        try progress(9, 3, "operation-three")
        try progress(11, 1, "operation-one")
        try progress(12, 2, "wrong-operation")
        XCTAssertEqual(bridge.calls.count, calls)
        revision = 2
        try progress(13, 3, "operation-three")
        await settle { model.snapshot?.binding.revision == 2 && !model.isBusy }
    }
    func testReconcileRetryKeepsOperationID() async throws {
        let bridge = EnrichmentTestBridge()
        var ids: [String] = []
        bridge.handler = { fields in
            switch fields["action"] as? String {
            case "resolve": return ["recording_id": "recording", "address": "recording", "status": "current"]
            case "snapshot": return EnrichmentFixture.snapshot()
            case "reconcile":
                let id = fields["command_id"] as! String; ids.append(id)
                if ids.count == 1 { throw ScarecrowBridgeClientError.unavailable("synthetic lost reply") }
                return ["operation_id": id, "generation": 4]
            default: return EnrichmentFixture.configuration()
            }
        }
        let model = ScarecrowEnrichmentModel(); model.configure(bridge: bridge); model.select(address: "recording")
        await settle { model.snapshot != nil && !model.isBusy }
        await model.reconcile()
        XCTAssertNotNil(model.errorMessage)
        await model.reconcile()
        await settle { !model.isBusy }
        XCTAssertEqual(ids.count, 2); XCTAssertEqual(ids[0], ids[1])
    }
    private static let staleRefusal = ScarecrowBridgeClientError.commandFailed("enrichment transcript identity changed", code: "transcript_changed")
    func testStaleReconcileRereadsBindingAndRetriesOnceWithSameID() async throws {
        let bridge = EnrichmentTestBridge()
        var reconciles: [[String: Any]] = []
        var transcriptRevision = 0
        bridge.handler = { fields in
            switch fields["action"] as? String {
            case "resolve": return ["recording_id": "recording", "address": "recording", "status": "current"]
            case "snapshot":
                var raw = EnrichmentFixture.snapshot(); raw["transcript_revision"] = transcriptRevision; return raw
            case "reconcile":
                reconciles.append(fields)
                if reconciles.count == 1 { transcriptRevision = 7; throw Self.staleRefusal }
                return ["operation_id": fields["command_id"]!, "generation": 4]
            default: return EnrichmentFixture.configuration()
            }
        }
        let model = ScarecrowEnrichmentModel(); model.configure(bridge: bridge); model.select(address: "recording")
        await settle { model.snapshot != nil && !model.isBusy }
        await model.reconcile()
        await settle { !model.isBusy }
        XCTAssertNil(model.errorMessage)
        XCTAssertEqual(reconciles.count, 2)
        XCTAssertEqual(reconciles.first?["command_id"] as? String, reconciles.last?["command_id"] as? String)
        XCTAssertEqual(reconciles.first?["expected_transcript_revision"] as? Int, 0)
        XCTAssertEqual(reconciles.last?["expected_transcript_revision"] as? Int, 7)
    }
    func testRepeatedStaleReconcileReloadsWithoutRawError() async throws {
        let bridge = EnrichmentTestBridge()
        var reconciles = 0
        var snapshots = 0
        bridge.handler = { fields in
            switch fields["action"] as? String {
            case "resolve": return ["recording_id": "recording", "address": "recording", "status": "current"]
            case "snapshot": snapshots += 1; return EnrichmentFixture.snapshot()
            case "reconcile": reconciles += 1; throw Self.staleRefusal
            default: return EnrichmentFixture.configuration()
            }
        }
        let model = ScarecrowEnrichmentModel(); model.configure(bridge: bridge); model.select(address: "recording")
        await settle { model.snapshot != nil && !model.isBusy }
        let before = snapshots
        await model.reconcile()
        // One reread for the retry, then one reload after the second refusal.
        await settle { snapshots >= before + 2 && !model.isBusy }
        XCTAssertEqual(reconciles, 2)
        XCTAssertEqual(model.errorMessage, "The transcript is still changing. Try Refresh references again in a moment.")
        XCTAssertNotNil(model.snapshot)
    }
    func testOtherStaleReconcileRefusalStaysVisible() async throws {
        let bridge = EnrichmentTestBridge()
        var reconciles = 0
        bridge.handler = { fields in
            switch fields["action"] as? String {
            case "resolve": return ["recording_id": "recording", "address": "recording", "status": "current"]
            case "snapshot": return EnrichmentFixture.snapshot()
            case "reconcile":
                reconciles += 1
                throw ScarecrowBridgeClientError.commandFailed("reconciliation waits for capture marker release", code: "stale")
            default: return EnrichmentFixture.configuration()
            }
        }
        let model = ScarecrowEnrichmentModel(); model.configure(bridge: bridge); model.select(address: "recording")
        await settle { model.snapshot != nil && !model.isBusy }
        await model.reconcile()
        await settle { !model.isBusy }
        XCTAssertEqual(reconciles, 1)
        XCTAssertNotNil(model.errorMessage)
    }
    func testStaleLoadMoreReloadsWithoutRawError() async throws {
        let bridge = EnrichmentTestBridge()
        var snapshots = 0
        bridge.handler = { fields in
            switch fields["action"] as? String {
            case "resolve": return ["recording_id": "recording", "address": "recording", "status": "current"]
            case "snapshot":
                snapshots += 1
                var raw = EnrichmentFixture.snapshot(); raw["next_cursor"] = 1; raw["total"] = 2; return raw
            case "read": throw Self.staleRefusal
            default: return EnrichmentFixture.configuration()
            }
        }
        let model = ScarecrowEnrichmentModel(); model.configure(bridge: bridge); model.select(address: "recording")
        await settle { model.hasMore && !model.isBusy }
        let before = snapshots
        await model.loadMore()
        await settle { snapshots > before && !model.isBusy }
        XCTAssertNil(model.errorMessage)
    }
    func testUnknownDecisionRecoversReceiptWithoutDuplicateApply() async throws {
        let bridge = EnrichmentTestBridge()
        var applied = false
        var receipt: [String: Any]?
        var decisions = 0
        bridge.handler = { fields in
            switch fields["action"] as? String {
            case "resolve": return ["recording_id": "recording", "address": "recording", "status": "current"]
            case "snapshot": return EnrichmentFixture.snapshot(state: applied ? "accepted" : "proposed", revision: applied ? 1 : 0)
            case "receipt": return ["receipt": receipt as Any? ?? NSNull()]
            case "accept":
                decisions += 1; applied = true
                receipt = ["command_id": fields["command_id"]!, "kind": "decision", "document_revision": 1,
                    "reference_id": "ref_one", "decision_revision": 1, "result_state": "accepted",
                    "request_digest": try ScarecrowRecordingIntent.digest(["kind": "decision", "reference_id": "ref_one", "expected": 0, "state": "accepted"])]
                throw ScarecrowBridgeClientError.unavailable("synthetic timeout after durable apply")
            default: return EnrichmentFixture.configuration()
            }
        }
        let model = ScarecrowEnrichmentModel(); model.configure(bridge: bridge); model.select(address: "recording")
        await settle { !model.items.isEmpty }
        await model.decide(model.items[0], action: "accept")
        XCTAssertNotNil(model.pendingReferenceID)
        let restored = ScarecrowEnrichmentModel(); restored.configure(bridge: bridge)
        restored.select(address: "recording")
        await settle { !restored.items.isEmpty }
        restored.restorePending(model.pendingArchive)
        XCTAssertEqual(restored.pendingReferenceID, "ref_one")
        await restored.retryPending()
        await settle { restored.items.first?.state == .accepted }
        XCTAssertEqual(decisions, 1); XCTAssertNil(restored.pendingReferenceID)
    }
}
