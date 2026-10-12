import Foundation
import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowSpeakerAuthorityTests: XCTestCase {
    private func turn(_ id: String, speaker: String = "ls:1", name: String = "Alice") -> ScarecrowSpeakerTurn {
        ScarecrowSpeakerTurn(id: id, elapsed: 2, source: "mic", text: "Original \(id)", speakerID: speaker, speakerName: name)
    }

    private func confirmedSourceSpeaker() -> ScarecrowLiveSpeaker {
        ScarecrowLiveSpeaker(id: "ls:1", name: "Alice", isHuman: true, colorIndex: 1)
    }

    func testRegroupingCannotChangeOpenSourceOrFrozenMergeTarget() async {
        let target = ScarecrowLiveSpeaker(id: "ls:2", name: "Leo", isHuman: true, colorIndex: 2)
        var received: [ScarecrowLiveSpeakerOp] = []
        let editor = ScarecrowSpeakerPopoverViewModel(turn: turn("entry-a"),
            otherSpeakers: [confirmedSourceSpeaker(), target],
            onOp: { received.append($0) }, originalTurns: [turn("entry-a"), turn("entry-b")])
        let lifetime = editor.id
        editor.nameText = "Typed draft"
        editor.update(turn: turn("entry-c", speaker: "ls:9", name: "Moved"),
            otherSpeakers: [.init(id: "ls:8", name: "Different", isHuman: true, colorIndex: 8)],
            lastHumanOpID: nil, newSpeakerID: "ls:99", onOp: { received.append($0) }, onDismiss: nil)
        XCTAssertEqual(editor.id, lifetime)
        XCTAssertEqual(editor.turn.id, "entry-a")
        XCTAssertEqual(editor.speakerID, "ls:1")
        XCTAssertEqual(editor.nameText, "Typed draft")
        XCTAssertEqual(editor.mergeTargets, [target])
        await editor.merge(into: target.id)
        XCTAssertEqual(received, [.merge(fromSpeakerID: "ls:1", intoSpeakerID: "ls:2")])
        editor.selectTurn("entry-b")
        XCTAssertEqual(editor.turn.id, "entry-b")
        editor.selectTurn("not-an-original-turn")
        XCTAssertEqual(editor.turn.id, "entry-b")
    }

    func testMissingHandlerPreservesDraftAndErrorAndDoesNotDismiss() async {
        var dismissed = false
        let editor = ScarecrowSpeakerPopoverViewModel(turn: turn("entry-a"),
            otherSpeakers: [confirmedSourceSpeaker()], onDismiss: { dismissed = true })
        editor.nameText = "New name"
        await editor.saveRename()
        XCTAssertFalse(dismissed)
        XCTAssertEqual(editor.nameText, "New name")
        XCTAssertNotNil(editor.errorText)
        XCTAssertFalse(editor.isSending)
        editor.update(turn: turn("moved"), otherSpeakers: [], lastHumanOpID: nil, newSpeakerID: nil,
            onOp: nil, onDismiss: { dismissed = true })
        XCTAssertNotNil(editor.errorText)
        XCTAssertEqual(editor.turn.id, "entry-a")
    }

    func testSplitActionsExpressCreateIntentWithoutPredictedID() async {
        var received: [ScarecrowLiveSpeakerOp] = []
        let editor = ScarecrowSpeakerPopoverViewModel(turn: turn("entry-a"), newSpeakerID: "ls:999", onOp: { received.append($0) })
        await editor.splitTurn()
        await editor.splitFollowing()
        XCTAssertEqual(received, [.createAssignment(entryID: "entry-a", scope: .turn), .createAssignment(entryID: "entry-a", scope: .following)])
        for op in received {
            let encoded = op.encoded()
            XCTAssertEqual(encoded["op"] as? String, "assign")
            XCTAssertEqual(encoded["create_new"] as? Bool, true)
            XCTAssertNil(encoded["speaker_id"])
        }
    }

    func testExplicitProvisionalAndDefaultMetadataDecodeWithoutRenumberingNames() throws {
        let payload: [String: Any] = ["speakers": [
            ["id": "ls:mic", "name": "Speaker 1", "human": false, "color_index": 0, "default": true],
            ["id": "ls:2", "name": "Unidentified", "human": false, "color_index": 1, "provisional": true]],
            "assignments": ["entry-a": "ls:mic", "entry-b": "ls:2"], "truncated": true]
        let decoded = try ScarecrowLiveSpeakers.decode(payload)
        XCTAssertTrue(decoded.speakers[0].isDefault)
        XCTAssertTrue(decoded.speakers[1].isProvisional)
        XCTAssertEqual(decoded.speakers.map(\.name), ["Speaker 1", "Unidentified"])
    }

    func testTruncatedAndUnknownAssignmentsRemainUnidentifiedWithDistinctIDs() throws {
        let model = ScarecrowLocalRecorderViewModel(bridge: CaptureFakeBridge(), microphonePermission: CaptureFakePermission())
        model.connectionState = .connected
        model.runtimeState = .recording
        model.annotationSessionID = "session"
        let changed: [[String: Any]] = ["entry-a", "entry-b"].map { id in
            ["entry_id": id, "entry_type": "transcript", "source": "mic", "elapsed": 1.0,
             "text": "Original \(id)", "is_deleted": false]
        }
        model.applyLive(try ScarecrowLiveUpdate.decode([
            "kind": "delta", "recording_id": "session", "address": "session", "seq": 1,
            "generation": 0, "count": 2, "prefix_digest": "p1", "base_count": 0,
            "base_prefix_digest": "p0", "status": "accepted", "suppressed": [],
            "delta": ["base_projection_digest": NSNull(), "projection_digest": "d1",
                      "changed": changed, "removed": [] as [String], "truncated": false]]))
        model.applyLiveSpeakers(try ScarecrowLiveSpeakers.decode([
            "session_id": "session", "speakers": [["id": "ls:1", "name": "Speaker 3", "human": false, "color_index": 0]],
            "assignments": ["entry-a": "ls:99"], "truncated": true]))
        let turns = try XCTUnwrap(model.captureSpeakerTurns)
        XCTAssertEqual(turns.count, 2)
        XCTAssertEqual(turns.map(\.speakerName), ["Unidentified", "Unidentified"])
        XCTAssertEqual(Set(turns.compactMap(\.speakerID)).count, 2)
        XCTAssertFalse(turns.contains { $0.speakerID == "ls:1" })
    }
}
