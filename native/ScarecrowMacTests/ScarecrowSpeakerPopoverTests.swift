import Foundation
import XCTest
@testable import ScarecrowMac

private final class PopoverTestFakeBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var lastCommandName: String?
    var lastCommandPayload: [String: Any]?
    var documentResponsePayload: [String: Any] = [:]

    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {}

    func sendDocumentCommand(
        name: String,
        payload: [String: Any],
        requestID: String
    ) async throws -> ScarecrowRecordingDocumentResponse {
        lastCommandName = name
        lastCommandPayload = payload
        return ScarecrowRecordingDocumentResponse(
            requestID: requestID,
            command: name,
            ok: true,
            state: "recording",
            payloadData: try JSONSerialization.data(withJSONObject: documentResponsePayload)
        )
    }
}

@MainActor
final class ScarecrowSpeakerPopoverTests: XCTestCase {
    private func makeModel(bridge: PopoverTestFakeBridge) -> ScarecrowLocalRecorderViewModel {
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge, microphonePermission: CaptureFakePermission())
        model.connectionState = .connected
        model.runtimeState = .recording
        return model
    }

    /// 1. Every encoded op equals corresponding entry in tests/fixtures/live_speaker_ops.json (ignoring server-assigned op_id/ts).
    func testEncodedOpsMatchFixture() throws {
        let testFileURL = URL(fileURLWithPath: #filePath)
        let fixtureURL = testFileURL
            .deletingLastPathComponent() // ScarecrowMacTests
            .deletingLastPathComponent() // native
            .deletingLastPathComponent() // root
            .appendingPathComponent("tests/fixtures/live_speaker_ops.json")

        let data = try Data(contentsOf: fixtureURL)
        guard let fixtureArray = try JSONSerialization.jsonObject(with: data) as? [[String: Any]] else {
            XCTFail("Could not parse fixture JSON array")
            return
        }

        XCTAssertEqual(fixtureArray.count, 6)

        let ops: [ScarecrowLiveSpeakerOp] = [
            .detect(entryID: "line_0", speakerID: "ls:1", name: "Alice", confidence: 0.95),
            .label(speakerID: "ls:1", name: "Bob"),
            .assign(entryID: "line_1", speakerID: "ls:2", scope: .following),
            .merge(fromSpeakerID: "ls:2", intoSpeakerID: "ls:1"),
            .undo(targetOpID: "00000000000000000000000000000003"),
            .snapshot()
        ]

        for (index, op) in ops.enumerated() {
            var encoded = op.encoded()
            var fixture = fixtureArray[index]

            encoded.removeValue(forKey: "op_id")
            encoded.removeValue(forKey: "ts")
            fixture.removeValue(forKey: "op_id")
            fixture.removeValue(forKey: "ts")

            XCTAssertEqual(
                NSDictionary(dictionary: encoded),
                NSDictionary(dictionary: fixture),
                "Mismatch for op at index \(index)"
            )
        }
    }

    /// 2. The Enter/save action sends exactly one label op and dismisses.
    func testSaveRenameSendsSingleLabelOpAndDismisses() {
        let turn = ScarecrowSpeakerTurn(
            id: "turn_0",
            elapsed: 1.0,
            source: "mic",
            text: "Hello",
            speakerID: "ls:1",
            speakerName: "Speaker 1"
        )
        var receivedOps: [ScarecrowLiveSpeakerOp] = []
        var dismissed = false

        let viewModel = ScarecrowSpeakerPopoverViewModel(
            turn: turn,
            otherSpeakers: [],
            lastHumanOpID: nil,
            newSpeakerID: "ls:2",
            onOp: { receivedOps.append($0) },
            onDismiss: { dismissed = true }
        )

        viewModel.nameText = "Alice"
        viewModel.saveRename()

        XCTAssertEqual(receivedOps.count, 1)
        if case let .label(speakerID, name, _, _) = receivedOps[0] {
            XCTAssertEqual(speakerID, "ls:1")
            XCTAssertEqual(name, "Alice")
        } else {
            XCTFail("Expected .label operation")
        }
        XCTAssertTrue(dismissed)
    }

    /// 3. Undo sends undo with the last human op_id.
    func testUndoSendsUndoWithLastHumanOpID() async throws {
        let bridge = PopoverTestFakeBridge()
        let model = makeModel(bridge: bridge)
        model.annotationSessionID = "sess_undo"

        bridge.documentResponsePayload = [
            "session_id": "sess_undo",
            "speakers": [["id": "ls:1", "name": "Renamed", "human": true, "color_index": 0]],
            "assignments": ["line_1": "ls:1"],
            "notices": 0,
            "op_id": "00000000000000000000000000000099"
        ]

        // Human op sets lastHumanOpID
        try await model.sendSpeakerOp(.label(speakerID: "ls:1", name: "Renamed"))
        XCTAssertEqual(model.lastHumanOpID, "00000000000000000000000000000099")
        XCTAssertTrue(model.canUndoSpeakerOp)

        // Trigger undo via popover view model
        let turn = ScarecrowSpeakerTurn(
            id: "line_1",
            elapsed: 0.0,
            source: "mic",
            text: "Turn text",
            speakerID: "ls:1",
            speakerName: "Renamed"
        )
        var undoOps: [ScarecrowLiveSpeakerOp] = []
        var dismissed = false

        let popoverVM = ScarecrowSpeakerPopoverViewModel(
            turn: turn,
            lastHumanOpID: model.lastHumanOpID,
            onOp: { undoOps.append($0) },
            onDismiss: { dismissed = true }
        )
        XCTAssertTrue(popoverVM.canUndo)
        popoverVM.undo()

        XCTAssertTrue(dismissed)
        XCTAssertEqual(undoOps.count, 1)
        guard case let .undo(targetOpID, _, _) = undoOps[0] else {
            XCTFail("Expected .undo op")
            return
        }
        XCTAssertEqual(targetOpID, "00000000000000000000000000000099")

        // Execute undo on model
        bridge.documentResponsePayload = [
            "session_id": "sess_undo",
            "speakers": [["id": "ls:1", "name": "Speaker 1", "human": false, "color_index": 0]],
            "assignments": ["line_1": "ls:1"],
            "notices": 0,
            "op_id": "00000000000000000000000000000100"
        ]
        try await model.sendSpeakerOp(undoOps[0])
        XCTAssertEqual(bridge.lastCommandName, "live_speaker_op")
        XCTAssertEqual(bridge.lastCommandPayload?["op"] as? String, "undo")
        XCTAssertEqual(bridge.lastCommandPayload?["target_op_id"] as? String, "00000000000000000000000000000099")
        XCTAssertNil(model.lastHumanOpID)
        XCTAssertFalse(model.canUndoSpeakerOp)
    }

    /// 4. A snapshot for another session is ignored.
    func testSnapshotForAnotherSessionIsIgnored() {
        let bridge = PopoverTestFakeBridge()
        let model = makeModel(bridge: bridge)
        model.annotationSessionID = "active_sess"

        let activeSnapshot = ScarecrowLiveSpeakers(
            sessionID: "active_sess",
            speakers: [ScarecrowLiveSpeaker(id: "ls:1", name: "Active Speaker", isHuman: false, colorIndex: 0)],
            assignments: ["line_0": "ls:1"]
        )
        model.applyLiveSpeakers(activeSnapshot)
        XCTAssertEqual(model.liveSpeakers?.sessionID, "active_sess")
        XCTAssertEqual(model.liveSpeakers?.speakers.first?.name, "Active Speaker")

        // Snapshot from another session
        let foreignSnapshot = ScarecrowLiveSpeakers(
            sessionID: "foreign_sess",
            speakers: [ScarecrowLiveSpeaker(id: "ls:2", name: "Foreign Speaker", isHuman: true, colorIndex: 1)],
            assignments: ["line_0": "ls:2"]
        )
        model.applyLiveSpeakers(foreignSnapshot)

        // Must still retain active snapshot
        XCTAssertEqual(model.liveSpeakers?.sessionID, "active_sess")
        XCTAssertEqual(model.liveSpeakers?.speakers.first?.name, "Active Speaker")
        XCTAssertEqual(model.liveSpeakers?.assignments["line_0"], "ls:1")
    }

    /// 5. A journal assignment overrides the default speaker name in captureSpeakerTurns.
    func testJournalAssignmentOverridesDefaultSpeakerName() throws {
        let bridge = PopoverTestFakeBridge()
        let model = makeModel(bridge: bridge)
        let sessionID = "session_journal_test"
        model.annotationSessionID = sessionID

        let update = try ScarecrowLiveUpdate.decode([
            "kind": "delta",
            "recording_id": sessionID,
            "address": sessionID,
            "seq": 1,
            "generation": 0,
            "count": 1,
            "prefix_digest": "p1",
            "base_count": 0,
            "base_prefix_digest": "p0",
            "status": "accepted",
            "suppressed": [],
            "delta": [
                "base_projection_digest": NSNull(),
                "projection_digest": "d1",
                "changed": [
                    [
                        "entry_id": "line_0",
                        "entry_type": "transcript",
                        "source": "mic",
                        "elapsed": 1.0,
                        "text": "Hello world",
                        "is_deleted": false
                    ] as [String: Any]
                ],
                "removed": [] as [String],
                "truncated": false
            ] as [String: Any]
        ])

        model.applyLive(update)

        let initialTurns = try XCTUnwrap(model.captureSpeakerTurns)
        XCTAssertEqual(initialTurns.count, 1)
        XCTAssertEqual(initialTurns[0].speakerName, "Speaker 1")
        XCTAssertNil(initialTurns[0].speakerID)
        XCTAssertFalse(initialTurns[0].isHumanLabel)

        // Journal assignment snapshot arrives
        let snapshot = ScarecrowLiveSpeakers(
            sessionID: sessionID,
            speakers: [ScarecrowLiveSpeaker(id: "ls:1", name: "Custom Name", isHuman: true, colorIndex: 0)],
            assignments: ["line_0": "ls:1"]
        )
        model.applyLiveSpeakers(snapshot)

        let updatedTurns = try XCTUnwrap(model.captureSpeakerTurns)
        XCTAssertEqual(updatedTurns.count, 1)
        XCTAssertEqual(updatedTurns[0].speakerName, "Custom Name")
        XCTAssertEqual(updatedTurns[0].speakerID, "ls:1")
        XCTAssertTrue(updatedTurns[0].isHumanLabel)
    }

    /// The runtime's session id is the full session path while the mirror's address is its folder name.
    func testFullPathSessionIDMatchesMirrorFolderAddress() throws {
        let model = makeModel(bridge: PopoverTestFakeBridge())
        model.annotationSessionID = "/Users/someone/recordings/2026-10-09_10-00-00_call"
        model.applyLive(try ScarecrowLiveUpdate.decode([
            "kind": "delta", "recording_id": "rec-stable-1", "address": "2026-10-09_10-00-00_call",
            "seq": 1, "generation": 0, "count": 1, "prefix_digest": "p1", "base_count": 0,
            "base_prefix_digest": "p0", "status": "accepted", "suppressed": [],
            "delta": [
                "base_projection_digest": NSNull(), "projection_digest": "d1",
                "changed": [[
                    "entry_id": "line_0", "entry_type": "transcript", "source": "mic",
                    "elapsed": 1.0, "text": "Hello", "is_deleted": false
                ] as [String: Any]],
                "removed": [] as [String], "truncated": false
            ] as [String: Any]
        ]))
        XCTAssertEqual(try XCTUnwrap(model.captureSpeakerTurns).map(\.id), ["line_0"])
    }
}
