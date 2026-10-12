import Foundation
import XCTest
@testable import ScarecrowMac

private final class SummaryAssemblyBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var commands: [String] = []
    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {}
    func sendDocumentCommand(name: String, payload: [String: Any], requestID: String) async throws -> ScarecrowRecordingDocumentResponse {
        commands.append(name)
        return ScarecrowRecordingDocumentResponse(requestID: requestID, command: name, ok: true,
            state: "recording", payloadData: Data(), errorCode: nil, error: nil)
    }
}

@MainActor
final class ScarecrowSummaryAssemblyTests: XCTestCase {
    private func payload(_ index: Int, count: Int = 3, identity: String = "snapshot", revision: Int = 2) -> [String: Any] {
        var sections: [String: Any] = ["key_points": [["text": "Point \(index)", "t": index, "id": "p\(index)"]],
            "decisions": [], "action_items": [], "open_questions": []]
        var value: [String: Any] = ["session_id": "s", "schema": 2, "revision": revision, "updated_at": 100,
            "summary_chunk": ["snapshot_id": identity, "index": index, "count": count]]
        if index == 0 { sections["overview"] = "Overview"; value["status"] = "ok" }
        value["sections"] = sections
        return value
    }

    private func part(_ index: Int, count: Int = 3, identity: String = "snapshot", revision: Int = 2) throws -> ScarecrowLiveSummary {
        try ScarecrowLiveSummary.decode(payload(index, count: count, identity: identity, revision: revision))
    }

    private func model(_ bridge: SummaryAssemblyBridge) -> ScarecrowLocalRecorderViewModel {
        let value = ScarecrowLocalRecorderViewModel(bridge: bridge, microphonePermission: CaptureFakePermission())
        value.connectionState = .connected
        value.runtimeState = .recording
        value.annotationSessionID = "s"
        value.liveSummary = ScarecrowLiveSummary(sessionID: "s", revision: 1,
            updatedAt: Date(timeIntervalSince1970: 90), overview: "Durable")
        return value
    }

    func testAtomicAssemblyOutOfOrderAndIdenticalDuplicates() throws {
        var assembly = ScarecrowLiveSummaryAssembly()
        let zero = try part(0)
        XCTAssertEqual(assembly.accept(zero), .waiting)
        XCTAssertEqual(assembly.accept(zero), .waiting)
        XCTAssertEqual(assembly.accept(try part(2)), .waiting)
        guard case .complete(let complete) = assembly.accept(try part(1)) else { return XCTFail("Expected complete snapshot") }
        XCTAssertEqual(complete.overview, "Overview")
        XCTAssertEqual(complete.keyPoints.map(\.text), ["Point 0", "Point 1", "Point 2"])
        XCTAssertEqual(complete.keyPoints.map(\.id), ["p0", "p1", "p2"])
        XCTAssertNil(complete.chunk)
        XCTAssertFalse(assembly.hasPending)
        XCTAssertEqual(assembly.accept(zero), .ignored)
    }

    func testConflictingDuplicateAndMismatchedMetadataInvalidatePending() throws {
        var assembly = ScarecrowLiveSummaryAssembly()
        XCTAssertEqual(assembly.accept(try part(0)), .waiting)
        var conflicting = payload(0)
        conflicting["status"] = "invalid_output"
        XCTAssertEqual(assembly.accept(try ScarecrowLiveSummary.decode(conflicting)), .recovery)
        XCTAssertFalse(assembly.hasPending)
        XCTAssertEqual(assembly.accept(try part(0)), .waiting)
        var mismatched = payload(1)
        mismatched["updated_at"] = 101
        XCTAssertEqual(assembly.accept(try ScarecrowLiveSummary.decode(mismatched)), .recovery)
        XCTAssertFalse(assembly.hasPending)
        XCTAssertEqual(assembly.accept(try part(1)), .recovery)
        XCTAssertEqual(assembly.accept(try part(0)), .waiting)
        var differentCount = payload(1, count: 4)
        XCTAssertEqual(assembly.accept(try ScarecrowLiveSummary.decode(differentCount)), .recovery)
        differentCount = payload(1)
        differentCount["schema"] = 1
        XCTAssertEqual(assembly.accept(try part(0)), .waiting)
        XCTAssertEqual(assembly.accept(try ScarecrowLiveSummary.decode(differentCount)), .recovery)
    }

    func testNewIdentitySupersedesOldAndStaleRevisionCannotReplacePending() throws {
        var assembly = ScarecrowLiveSummaryAssembly()
        XCTAssertEqual(assembly.accept(try part(0, identity: "old", revision: 2)), .waiting)
        XCTAssertEqual(assembly.accept(try part(0, identity: "new", revision: 3)), .waiting)
        XCTAssertEqual(assembly.accept(try part(1, identity: "old", revision: 2)), .ignored)
        XCTAssertEqual(assembly.snapshotID, "new")
        XCTAssertEqual(assembly.accept(try part(0, identity: "stale", revision: 1)), .ignored)
        XCTAssertEqual(assembly.snapshotID, "new")
    }

    func testMalformedChunkCountIndexMetadataAndCapacityAreFailClosed() throws {
        for chunk in [["snapshot_id": "x", "index": 0, "count": 129] as [String: Any],
                      ["snapshot_id": "x", "index": true, "count": 3],
                      ["snapshot_id": "x", "index": 3, "count": 3],
                      ["snapshot_id": "x", "index": 0, "count": 0]] {
            var value = payload(0); value["summary_chunk"] = chunk
            let decoded = try ScarecrowLiveSummary.decode(value)
            XCTAssertNil(decoded.chunk)
            XCTAssertEqual(decoded.transportError, "invalid_chunk")
        }
        var extra = payload(1); extra["warnings"] = ["summary_gap"]
        XCTAssertEqual(try ScarecrowLiveSummary.decode(extra).transportError, "invalid_chunk")
        var invalidActivity = payload(0); invalidActivity["activity"] = ["phase": "unknown"]
        XCTAssertEqual(try ScarecrowLiveSummary.decode(invalidActivity).transportError, "invalid_chunk")
        var oversized = payload(0)
        oversized["sections"] = ["overview": String(repeating: "é", count: 140_000),
                                  "key_points": [], "decisions": [], "action_items": [], "open_questions": []]
        XCTAssertEqual(try ScarecrowLiveSummary.decode(oversized).transportError, "invalid_chunk")
        var assembly = ScarecrowLiveSummaryAssembly()
        let excessive = ScarecrowLiveSummary(sessionID: "s", revision: 2, updatedAt: Date(),
            chunk: ScarecrowLiveSummaryChunk(snapshotID: "x", index: 0, count: 1, schema: 2,
                encodedBytes: 256 * 1024 + 1, fingerprint: "synthetic"))
        XCTAssertEqual(assembly.accept(excessive), .recovery)
        XCTAssertFalse(assembly.hasPending)
    }

    func testAgeBoundAndCompletedDuplicateConflict() throws {
        var assembly = ScarecrowLiveSummaryAssembly()
        let start = Date(timeIntervalSince1970: 500)
        XCTAssertEqual(assembly.accept(try part(0), at: start), .waiting)
        XCTAssertFalse(assembly.expire(at: start.addingTimeInterval(29)))
        XCTAssertTrue(assembly.expire(at: start.addingTimeInterval(30)))
        XCTAssertFalse(assembly.hasPending)
        let single = try part(0, count: 1)
        guard case .complete = assembly.accept(single) else { return XCTFail("Expected single-part completion") }
        var conflict = payload(0, count: 1); conflict["status"] = "invalid_output"
        XCTAssertEqual(assembly.accept(try ScarecrowLiveSummary.decode(conflict)), .recovery)
    }

    func testViewModelRetainsGoodContentUntilCompleteAndFencesSession() throws {
        let value = model(SummaryAssemblyBridge())
        value.applyLiveSummary(try part(0))
        XCTAssertEqual(value.liveSummary?.overview, "Durable")
        XCTAssertNotNil(value.liveSummaryAssemblyTimeout)
        var wrong = payload(1); wrong["session_id"] = "other"
        value.applyLiveSummary(try ScarecrowLiveSummary.decode(wrong))
        XCTAssertEqual(value.liveSummaryAssembly.snapshotID, "snapshot")
        value.applyLiveSummary(try part(2))
        XCTAssertEqual(value.liveSummary?.keyPoints, [])
        value.applyLiveSummary(try part(1))
        XCTAssertEqual(value.liveSummary?.keyPoints.count, 3)
        XCTAssertNil(value.liveSummaryAssemblyTimeout)
        XCTAssertEqual(value.liveSummaryRecoveryAttempts, 0)
        value.resetLiveSummaryTransport()
    }

    func testOlderCompleteEventCannotDiscardNewerPendingSnapshot() throws {
        let value = model(SummaryAssemblyBridge())
        value.applyLiveSummary(try part(0, revision: 3))
        value.applyLiveSummary(ScarecrowLiveSummary(sessionID: "s", revision: 2, updatedAt: Date(), overview: "Older transfer"))
        XCTAssertEqual(value.liveSummary?.overview, "Durable")
        XCTAssertEqual(value.liveSummaryAssembly.pendingRevision, 3)
        XCTAssertEqual(value.liveSummaryAssembly.snapshotID, "snapshot")
        value.resetLiveSummaryTransport()
    }

    func testSameRevisionActivityUpdatesWithoutPartialContent() throws {
        let value = model(SummaryAssemblyBridge())
        var incoming = payload(0, revision: 1)
        incoming["updated_at"] = 90
        incoming["activity"] = ["phase": "inference", "reason": "new_conversation", "sampled_at": 100, "elapsed_seconds": 4]
        value.applyLiveSummary(try ScarecrowLiveSummary.decode(incoming))
        XCTAssertEqual(value.liveSummary?.overview, "Durable")
        XCTAssertEqual(value.liveSummary?.activity?.reasonText, "new conversation")
        value.resetLiveSummaryTransport()
    }

    func testMetadataLessPartsAndCapacityDoNotClearNoteStateBeforeCompletion() throws {
        let value = model(SummaryAssemblyBridge())
        var first = payload(0, revision: 1)
        first["updated_at"] = 90
        first["status"] = "annotations_unavailable"
        first["annotation_status"] = [["status": "pending"], ["status": "failed"]]
        value.applyLiveSummary(try ScarecrowLiveSummary.decode(first))
        XCTAssertTrue(value.liveSummary?.annotationRefreshPending == true)
        XCTAssertTrue(value.liveSummary?.annotationRefreshFailed == true)
        var second = payload(1, revision: 1); second["updated_at"] = 90
        value.applyLiveSummary(try ScarecrowLiveSummary.decode(second))
        XCTAssertEqual(value.liveSummary?.status, "annotations_unavailable")
        XCTAssertTrue(value.liveSummary?.annotationRefreshPending == true)
        XCTAssertTrue(value.liveSummary?.annotationRefreshFailed == true)
        var third = payload(2, revision: 1); third["updated_at"] = 90
        value.applyLiveSummary(try ScarecrowLiveSummary.decode(third))
        XCTAssertEqual(value.liveSummary?.keyPoints.count, 3)
        XCTAssertTrue(value.liveSummary?.annotationRefreshPending == true)
        XCTAssertTrue(value.liveSummary?.annotationRefreshFailed == true)
        value.applyLiveSummary(ScarecrowLiveSummary(sessionID: "s", revision: 1,
            updatedAt: Date(timeIntervalSince1970: 90), transportError: "capacity"))
        XCTAssertEqual(value.liveSummary?.status, "annotations_unavailable")
        XCTAssertTrue(value.liveSummary?.annotationRefreshPending == true)
        XCTAssertTrue(value.liveSummary?.annotationRefreshFailed == true)
        value.applyLiveSummary(ScarecrowLiveSummary(sessionID: "s", revision: 2, updatedAt: Date(), overview: "Complete"))
        XCTAssertFalse(value.liveSummary?.annotationRefreshPending == true)
        XCTAssertFalse(value.liveSummary?.annotationRefreshFailed == true)
    }

    func testFiniteRecoveryNoCommandStormAndCapacityNeverAutoRetries() async throws {
        let bridge = SummaryAssemblyBridge(), value = model(bridge)
        let invalid = try part(1)
        for _ in 0..<10 { value.applyLiveSummary(invalid) }
        try await Task.sleep(nanoseconds: 400_000_000)
        XCTAssertEqual(bridge.commands, ["live_summary_snapshot"])
        for _ in 0..<10 { value.applyLiveSummary(invalid) }
        try await Task.sleep(nanoseconds: 1_200_000_000)
        XCTAssertEqual(bridge.commands.count, 2)
        for _ in 0..<10 { value.applyLiveSummary(invalid) }
        try await Task.sleep(nanoseconds: 300_000_000)
        XCTAssertEqual(bridge.commands.count, 2)
        XCTAssertEqual(value.liveSummary?.overview, "Durable")
        XCTAssertTrue(value.liveSummary?.warnings.contains("summary_transport_unavailable") == true)
        value.applyLiveSummary(ScarecrowLiveSummary(sessionID: "s", revision: 3, updatedAt: Date(), transportError: "capacity"))
        XCTAssertEqual(value.liveSummaryRecoveryAttempts, 2)
        XCTAssertNil(value.liveSummaryAssemblyTimeout)
        try await Task.sleep(nanoseconds: 300_000_000)
        XCTAssertEqual(bridge.commands.count, 2)
        value.applyLiveSummary(ScarecrowLiveSummary(sessionID: "s", revision: 3, updatedAt: Date(), overview: "Recovered"))
        XCTAssertEqual(value.liveSummaryRecoveryAttempts, 0)
    }

    func testTimeoutAndDisconnectCancelPendingAssemblyAndRecovery() async throws {
        let bridge = SummaryAssemblyBridge(), value = model(bridge)
        let incoming = try part(0)
        value.applyLiveSummary(incoming)
        value.expireLiveSummaryAssembly(at: Date().addingTimeInterval(31), incoming: incoming)
        XCTAssertFalse(value.liveSummaryAssembly.hasPending)
        XCTAssertNil(value.liveSummaryAssemblyTimeout)
        XCTAssertNotNil(value.liveSummaryRecoveryTask)
        value.apply(connection: .disconnected)
        XCTAssertNil(value.liveSummaryRecoveryTask)
        XCTAssertEqual(value.liveSummaryRecoveryAttempts, 0)
        try await Task.sleep(nanoseconds: 400_000_000)
        XCTAssertTrue(bridge.commands.isEmpty)
        XCTAssertEqual(value.liveSummary?.overview, "Durable")
        value.connectionState = .connected
        value.applyLiveSummary(try part(0, identity: "next"))
        value.resetSessionTelemetry()
        XCTAssertFalse(value.liveSummaryAssembly.hasPending)
        XCTAssertNil(value.liveSummaryAssemblyTimeout)
        XCTAssertNil(value.liveSummaryRecoveryTask)
    }
}
