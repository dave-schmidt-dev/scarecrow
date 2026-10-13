import Foundation
import XCTest
@testable import ScarecrowMac

private final class PopoverTestFakeBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var lastCommandName: String?
    var lastCommandPayload: [String: Any]?
    var documentResponsePayload: [String: Any] = [:]
    var documentResponseError: String?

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
            ok: documentResponseError == nil,
            state: "recording",
            payloadData: try JSONSerialization.data(withJSONObject: documentResponsePayload),
            errorCode: documentResponseError == nil ? nil : "invalid_command",
            error: documentResponseError
        )
    }
}

@MainActor
final class ScarecrowSpeakerPopoverTests: XCTestCase {
    static let liveSpeakerOpsFixture = #"[{"op":"detect","op_id":"00000000000000000000000000000001","ts":1700000001.0,"entry_id":"line_0","speaker_id":"ls:1","name":"Alice","confidence":0.95},{"op":"label","op_id":"00000000000000000000000000000002","ts":1700000002.0,"speaker_id":"ls:1","name":"Bob"},{"op":"assign","op_id":"00000000000000000000000000000003","ts":1700000003.0,"entry_id":"line_1","speaker_id":"ls:2","scope":"following"},{"op":"merge","op_id":"00000000000000000000000000000004","ts":1700000004.0,"from_speaker_id":"ls:2","into_speaker_id":"ls:1"},{"op":"undo","op_id":"00000000000000000000000000000005","ts":1700000005.0,"target_op_id":"00000000000000000000000000000003"},{"op":"snapshot","op_id":"00000000000000000000000000000006","ts":1700000006.0}]"#

    private func makeModel(bridge: PopoverTestFakeBridge) -> ScarecrowLocalRecorderViewModel {
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge, microphonePermission: CaptureFakePermission())
        model.connectionState = .connected
        model.runtimeState = .recording
        return model
    }

    /// 1. Every encoded op equals corresponding entry in tests/fixtures/live_speaker_ops.json (ignoring server-assigned op_id/ts).
    func testEncodedOpsMatchFixture() throws {
        // Embedded copy of tests/fixtures/live_speaker_ops.json (kept identical by
        // tests/test_live_speaker_labels.py): reading ~/Documents from the test host
        // triggers a TCC Documents-folder prompt that blocks headless gates.
        let data = Data(Self.liveSpeakerOpsFixture.utf8)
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
    func testSaveRenameSendsSingleLabelOpAndDismisses() async {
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
            otherSpeakers: [ScarecrowLiveSpeaker(id: "ls:1", name: "Speaker 1", isHuman: false,
                                                 colorIndex: 0, isDefault: true)],
            lastHumanOpID: nil,
            newSpeakerID: "ls:2",
            onOp: { receivedOps.append($0) },
            onDismiss: { dismissed = true }
        )

        viewModel.nameText = "Alice"
        await viewModel.saveRename()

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
        await popoverVM.undo()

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
        XCTAssertEqual(initialTurns[0].speakerName, "Mic speaker")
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

    /// After the stop-time rename the mirror is rebound to the new folder; the old address is stale.
    /// The old session id must still resolve the mirror, or Capture falls back to the lane grid.
    func testSpeakerTurnsSurviveStopTimeRebind() throws {
        let model = makeModel(bridge: PopoverTestFakeBridge())
        let oldFolder = "2026-10-09_10-00-00_call"
        model.annotationSessionID = "/Users/someone/recordings/\(oldFolder)"
        model.applyLive(try ScarecrowLiveUpdate.decode([
            "kind": "delta", "recording_id": "rec-stable-1", "address": oldFolder,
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
        XCTAssertNotNil(model.captureSpeakerTurns)
        model.applyLive(try ScarecrowLiveUpdate.decode([
            "kind": "rebind", "recording_id": "rec-stable-1", "address": "2026-10-09_10-00-00_renamed-call",
            "seq": 2, "generation": 0
        ]))
        XCTAssertEqual(try XCTUnwrap(model.captureSpeakerTurns).map(\.id), ["line_0"])
        XCTAssertEqual(model.captureLiveMirror?.address, "2026-10-09_10-00-00_renamed-call")
        model.annotationSessionID = "/Users/someone/recordings/2026-10-09_10-00-00_renamed-call"
        XCTAssertEqual(try XCTUnwrap(model.captureSpeakerTurns).map(\.id), ["line_0"])
    }

    private func turn(speakerID: String?, source: String?, name: String = "Speaker 2") -> ScarecrowSpeakerTurn {
        ScarecrowSpeakerTurn(
            id: "line_1", elapsed: 1.0, source: source, text: "Hi", speakerID: speakerID, speakerName: name)
    }

    /// Defaults and unconfirmed candidates cannot change an identity globally, but remain correctable per entry.
    func testUnconfirmedTurnsOnlyAllowPerTurnAssignment() async {
        let known = ScarecrowLiveSpeaker(id: "ls:2", name: "Matt", isHuman: true, colorIndex: 1)
        let provisional = ScarecrowLiveSpeaker(id: "ls:1", name: "Speaker 1", isHuman: false,
                                               colorIndex: 0, isDefault: true, isProvisional: true)
        var sent: [ScarecrowLiveSpeakerOp] = []
        let viewModel = ScarecrowSpeakerPopoverViewModel(
            turn: turn(speakerID: "ls:1", source: "mic", name: "Speaker 1"),
            otherSpeakers: [provisional, known],
            onOp: { sent.append($0) },
            onDismiss: {})
        XCTAssertFalse(viewModel.canRenameSpeakerGlobally)
        XCTAssertFalse(viewModel.canMergeSpeakerGlobally)
        XCTAssertTrue(viewModel.mergeTargets.isEmpty)
        XCTAssertEqual(viewModel.assignableSpeakers.map(\.id), ["ls:2"])
        viewModel.nameText = "AP"
        await viewModel.saveRename()
        await viewModel.merge(into: "ls:2")
        XCTAssertEqual(sent, [.createAssignment(entryID: "line_1", scope: .turn, name: "AP")],
                       "A provisional voice is named from this line, never renamed or merged globally")
        await viewModel.assignTurn(to: "ls:2")
        guard case let .assign(entryID, speakerID, scope, _, _) = sent.last else {
            return XCTFail("Expected a per-turn assignment")
        }
        XCTAssertEqual(entryID, "line_1")
        XCTAssertEqual(speakerID, "ls:2")
        XCTAssertEqual(scope, .turn)

        let unknown = ScarecrowSpeakerPopoverViewModel(
            turn: turn(speakerID: "unidentified:line_1", source: "sys", name: "Unidentified"),
            otherSpeakers: [known], onOp: { sent.append($0) })
        XCTAssertFalse(unknown.canRenameSpeakerGlobally)
        XCTAssertFalse(unknown.canMergeSpeakerGlobally)
        unknown.nameText = "AP"
        await unknown.saveRename()
        await unknown.assignTurn(to: "ls:2")
        guard case let .assign(unknownEntry, unknownTarget, unknownScope, _, _) = sent.last else {
            return XCTFail("Unknown turns must still support per-turn assignment")
        }
        XCTAssertEqual(unknownEntry, "line_1")
        XCTAssertEqual(unknownTarget, "ls:2")
        XCTAssertEqual(unknownScope, .turn)

        // A pending candidate remains selectable as an explicit per-entry correction target.
        let pendingTarget = ScarecrowLiveSpeaker(id: "ls:3", name: "Speaker 3", isHuman: false,
                                                  colorIndex: 2, isDefault: true, isProvisional: true)
        let unassigned = ScarecrowSpeakerPopoverViewModel(
            turn: turn(speakerID: nil, source: "sys"), otherSpeakers: [pendingTarget])
        XCTAssertFalse(unassigned.canRenameSpeakerGlobally)
        XCTAssertFalse(unassigned.canMergeSpeakerGlobally)
        XCTAssertEqual(unassigned.assignableSpeakers.map(\.id), ["ls:3"])
        XCTAssertEqual(ScarecrowSpeakerPopoverViewModel(turn: turn(speakerID: nil, source: nil)).speakerID, "ls:mic")
        XCTAssertEqual(ScarecrowSpeakerPopoverViewModel(turn: turn(speakerID: "ls:3", source: "mic")).speakerID, "ls:3")
    }

    func testKnownSourceDefaultsCanBeRenamedGlobally() async {
        let defaults = [
            ScarecrowLiveSpeaker(id: "ls:mic", name: "Speaker 1", isHuman: false,
                                 colorIndex: 0, isDefault: true),
            ScarecrowLiveSpeaker(id: "ls:sys", name: "Speaker 2", isHuman: false,
                                 colorIndex: 1, isDefault: true),
        ]
        for source in defaults {
            var sent: [ScarecrowLiveSpeakerOp] = []
            let viewModel = ScarecrowSpeakerPopoverViewModel(
                turn: ScarecrowSpeakerTurn(id: "entry-\(source.id)", elapsed: 1, source: nil,
                                           text: "Hello", speakerID: source.id, speakerName: source.name),
                otherSpeakers: [source], onOp: { sent.append($0) })
            XCTAssertTrue(viewModel.canRenameSpeakerGlobally, source.id)
            XCTAssertFalse(viewModel.canMergeSpeakerGlobally, source.id)
            viewModel.nameText = "AP"
            await viewModel.saveRename()
            XCTAssertEqual(sent, [.label(speakerID: source.id, name: "AP")])
        }
    }

    func testKnownSourceDefaultCannotMergeButKeepsPerTurnCorrection() async {
        let source = ScarecrowLiveSpeaker(id: "ls:mic", name: "Speaker 1", isHuman: false,
                                          colorIndex: 0, isDefault: true)
        let confirmedTarget = ScarecrowLiveSpeaker(id: "ls:2", name: "Matt", isHuman: true, colorIndex: 1)
        var sent: [ScarecrowLiveSpeakerOp] = []
        let viewModel = ScarecrowSpeakerPopoverViewModel(
            turn: ScarecrowSpeakerTurn(id: "entry-mic", elapsed: 1, source: "mic", text: "Hello",
                                       speakerID: source.id, speakerName: source.name),
            otherSpeakers: [source, confirmedTarget], onOp: { sent.append($0) })
        XCTAssertFalse(viewModel.canRenameSpeakerGlobally, "Detection is on: naming is per line")
        XCTAssertTrue(viewModel.namesVoiceFromThisLine)
        XCTAssertFalse(viewModel.canMergeSpeakerGlobally)
        XCTAssertTrue(viewModel.mergeTargets.isEmpty)
        XCTAssertEqual(viewModel.assignableSpeakers.map(\.id), ["ls:2"])
        await viewModel.merge(into: "ls:2")
        XCTAssertTrue(sent.isEmpty, "Source defaults cannot be merged globally")
        await viewModel.assignTurn(to: "ls:2")
        XCTAssertEqual(sent, [.assign(entryID: "entry-mic", speakerID: "ls:2", scope: .turn)])
    }

    func testDefaultSourceWithoutRosterCannotBeRenamed() async {
        var sent: [ScarecrowLiveSpeakerOp] = []
        let viewModel = ScarecrowSpeakerPopoverViewModel(
            turn: ScarecrowSpeakerTurn(id: "entry-mic", elapsed: 1, source: "mic", text: "Hello",
                                       speakerID: "ls:mic", speakerName: "Speaker 1"),
            onOp: { sent.append($0) })
        XCTAssertFalse(viewModel.canRenameSpeakerGlobally)
        XCTAssertFalse(viewModel.canMergeSpeakerGlobally)
        viewModel.nameText = "AP"
        await viewModel.saveRename()
        XCTAssertTrue(sent.isEmpty, "The source default must be present in the current roster")
    }

    func testPromotedNumberedCandidateCanBeRenamedAndMergedGlobally() async {
        let promoted = ScarecrowLiveSpeaker(id: "ls:1", name: "Speaker 1", isHuman: false,
                                            colorIndex: 0, isDefault: true, isProvisional: false)
        let other = ScarecrowLiveSpeaker(id: "ls:2", name: "Matt", isHuman: true, colorIndex: 1)
        var sent: [ScarecrowLiveSpeakerOp] = []
        let viewModel = ScarecrowSpeakerPopoverViewModel(
            turn: turn(speakerID: "ls:1", source: "mic"), otherSpeakers: [promoted, other],
            onOp: { sent.append($0) })
        XCTAssertTrue(viewModel.canRenameSpeakerGlobally)
        XCTAssertTrue(viewModel.canMergeSpeakerGlobally)
        XCTAssertEqual(viewModel.mergeTargets.map(\.id), ["ls:2"])
        viewModel.nameText = "AP"
        await viewModel.saveRename()
        await viewModel.merge(into: "ls:2")
        XCTAssertEqual(sent.count, 2)
        guard case .label = sent[0], case .merge = sent[1] else {
            return XCTFail("Promoted voice should retain global rename and merge actions")
        }
    }

    /// A rejected op keeps the popover open with the error inline; a retry that succeeds dismisses.
    func testFailedRenameStaysOpenWithInlineError() async {
        let bridge = PopoverTestFakeBridge()
        let model = makeModel(bridge: bridge)
        model.annotationSessionID = "sess_fail"
        bridge.documentResponseError = "unexpected field for op 'label'"
        var dismissed = false
        let viewModel = ScarecrowSpeakerPopoverViewModel(
            turn: turn(speakerID: "ls:1", source: "mic"),
            otherSpeakers: [ScarecrowLiveSpeaker(id: "ls:1", name: "Speaker 1", isHuman: false,
                                                 colorIndex: 0, isDefault: true)],
            onOp: { _ = try await model.sendSpeakerOp($0) },
            onDismiss: { dismissed = true })
        viewModel.nameText = "Alice"

        await viewModel.saveRename()
        XCTAssertFalse(dismissed)
        XCTAssertEqual(viewModel.errorText, "unexpected field for op 'label'")
        XCTAssertEqual(viewModel.nameText, "Alice")
        XCTAssertFalse(viewModel.isSending)
        XCTAssertEqual(bridge.lastCommandName, "live_speaker_op")
        XCTAssertEqual(bridge.lastCommandPayload?["speaker_id"] as? String, "ls:1")

        bridge.documentResponseError = nil
        bridge.documentResponsePayload = [
            "session_id": "sess_fail",
            "speakers": [["id": "ls:1", "name": "Alice", "human": true, "color_index": 0]],
            "assignments": ["line_1": "ls:1"], "notices": 0, "op_id": "00000000000000000000000000000007"
        ]
        await viewModel.saveRename()
        XCTAssertTrue(dismissed)
        XCTAssertNil(viewModel.errorText)
    }

    /// Enter and the default-action Save button can both fire; one in-flight save sends one op.
    func testConcurrentSavesSendOneOp() async {
        var sent = 0
        let viewModel = ScarecrowSpeakerPopoverViewModel(
            turn: turn(speakerID: "ls:1", source: "mic"),
            otherSpeakers: [ScarecrowLiveSpeaker(id: "ls:1", name: "Speaker 1", isHuman: false,
                                                 colorIndex: 0, isDefault: true)],
            onOp: { _ in
                sent += 1
                try await Task.sleep(nanoseconds: 50_000_000)
            })
        viewModel.nameText = "Alice"
        async let first: Void = viewModel.saveRename()
        async let second: Void = viewModel.saveRename()
        _ = await (first, second)
        XCTAssertEqual(sent, 1)
    }

    /// Live lines re-render the row; refreshed inputs must not reset the name being typed.
    func testUpdateKeepsTypedNameWhileRefreshingInputs() async {
        var dismissedBy = ""
        let viewModel = ScarecrowSpeakerPopoverViewModel(
            turn: turn(speakerID: "ls:1", source: "mic"),
            otherSpeakers: [ScarecrowLiveSpeaker(id: "ls:1", name: "Speaker 1", isHuman: false,
                                                 colorIndex: 0, isDefault: true)],
            onOp: { _ in }, onDismiss: { dismissedBy = "first" })
        viewModel.nameText = "Ali"

        let other = ScarecrowLiveSpeaker(id: "ls:2", name: "Speaker 2", isHuman: false, colorIndex: 1)
        viewModel.update(
            turn: turn(speakerID: "ls:2", source: "mic"), otherSpeakers: [other],
            lastHumanOpID: "op9", newSpeakerID: "ls:1",
            onOp: { _ in }, onDismiss: { dismissedBy = "second" })

        XCTAssertEqual(viewModel.nameText, "Ali")
        XCTAssertEqual(viewModel.speakerID, "ls:1")
        XCTAssertTrue(viewModel.mergeTargets.isEmpty) // Targets are frozen when editing begins.
        XCTAssertTrue(viewModel.canUndo)
        XCTAssertEqual(viewModel.newSpeakerID, "ls:1")

        await viewModel.saveRename()
        XCTAssertEqual(dismissedBy, "second")
    }

    func testWrongSessionAcknowledgementPreservesEditorDraftAndUndo() async {
        let bridge = PopoverTestFakeBridge()
        let model = makeModel(bridge: bridge)
        model.annotationSessionID = "current"
        model.lastHumanOpID = "previous-good-op"
        bridge.documentResponsePayload = ["session_id": "previous", "speakers": [],
            "assignments": [:] as [String: String], "op_id": "late-op"]
        var dismissed = false
        let editor = ScarecrowSpeakerPopoverViewModel(turn: turn(speakerID: "ls:1", source: "mic"),
            otherSpeakers: [ScarecrowLiveSpeaker(id: "ls:1", name: "Speaker 1", isHuman: false,
                                                 colorIndex: 0, isDefault: true)],
            onOp: { _ = try await model.sendSpeakerOp($0) }, onDismiss: { dismissed = true })
        editor.nameText = "Draft"
        await editor.saveRename()
        XCTAssertFalse(dismissed)
        XCTAssertEqual(editor.nameText, "Draft")
        XCTAssertNotNil(editor.errorText)
        XCTAssertEqual(model.lastHumanOpID, "previous-good-op")
        XCTAssertNil(model.liveSpeakers)
    }

    // MARK: Naming a voice from one line

    private static let micDefault = ScarecrowLiveSpeaker(id: "ls:mic", name: "Mic speaker", isHuman: false,
                                                         colorIndex: 0, isDefault: true)
    private static let sysDefault = ScarecrowLiveSpeaker(id: "ls:sys", name: "System speaker", isHuman: false,
                                                         colorIndex: 1, isDefault: true)
    private static let confirmed = ScarecrowLiveSpeaker(id: "ls:2", name: "Matt", isHuman: true, colorIndex: 2)
    private static let pending = ScarecrowLiveSpeaker(id: "ls:3", name: "Speaker 3", isHuman: false,
                                                      colorIndex: 3, isProvisional: true)

    private func editor(
        _ speakerID: String?, source: String = "sys", speakers: [ScarecrowLiveSpeaker], id: String = "line_1",
        name: String = "System speaker", onOp: ScarecrowSpeakerOpHandler?
    ) -> ScarecrowSpeakerPopoverViewModel {
        ScarecrowSpeakerPopoverViewModel(
            turn: ScarecrowSpeakerTurn(id: id, elapsed: 1, source: source, text: "Hi",
                                       speakerID: speakerID, speakerName: name),
            otherSpeakers: speakers, onOp: onOp)
    }

    /// Enter on the untouched prefill must not move the line to a new speaker.
    func testLineNamingIgnoresAnUntouchedPrefill() async {
        var sent: [ScarecrowLiveSpeakerOp] = []
        let rows: [(id: String, name: String, speakers: [ScarecrowLiveSpeaker])] = [
            ("ls:3", "Speaker 3", [Self.sysDefault, Self.pending]),
            ("ls:sys", "System speaker", [Self.sysDefault, Self.confirmed]),
            ("unidentified:line_1", "Unidentified", [Self.confirmed]),
        ]
        for row in rows {
            let viewModel = editor(row.id, speakers: row.speakers, name: row.name) { sent.append($0) }
            XCTAssertTrue(viewModel.namesVoiceFromThisLine, row.name)
            XCTAssertEqual(viewModel.nameText, row.name)
            await viewModel.saveRename()
            viewModel.nameText = "  \(row.name)  "
            await viewModel.saveRename()
        }
        XCTAssertEqual(sent, [], "The untouched prefill is not a name")
    }

    /// Naming a voice from a line never creates a speaker under a placeholder name.
    func testLineNamingNeverCreatesAPlaceholderName() async {
        var sent: [ScarecrowLiveSpeakerOp] = []
        let viewModel = editor("ls:3", speakers: [Self.sysDefault, Self.pending], name: "Speaker 3") { sent.append($0) }
        XCTAssertTrue(viewModel.namesVoiceFromThisLine)
        for reserved in ["Mic speaker", "System speaker", "Speaker", "Unidentified", "  MIC SPEAKER  ", "unidentified",
                         "speaker 3", "SPEAKER 12", "Speaker  7"] {
            viewModel.nameText = reserved
            await viewModel.saveRename()
            XCTAssertEqual(sent, [], reserved)
        }
        viewModel.nameText = "Speaker Ann"
        await viewModel.saveRename()
        XCTAssertEqual(sent, [.createAssignment(entryID: "line_1", scope: .turn, name: "Speaker Ann")])
    }

    /// Two people on one audio source must not end up with one name: while detection is on,
    /// naming a source-default line creates a named voice for that line only.
    func testSourceDefaultWithDetectionActiveNamesTheVoiceFromThisLine() async {
        let cases: [(label: String, id: String, source: String, speakers: [ScarecrowLiveSpeaker])] = [
            ("confirmed voice", "ls:sys", "sys", [Self.micDefault, Self.sysDefault, Self.confirmed]),
            ("pending voice", "ls:sys", "sys", [Self.micDefault, Self.sysDefault, Self.pending]),
            ("mic default", "ls:mic", "mic", [Self.micDefault, Self.sysDefault, Self.confirmed]),
        ]
        for item in cases {
            var sent: [ScarecrowLiveSpeakerOp] = []
            let viewModel = editor(item.id, source: item.source, speakers: item.speakers) { sent.append($0) }
            XCTAssertTrue(viewModel.isDetectionActive, item.label)
            XCTAssertTrue(viewModel.namesVoiceFromThisLine, item.label)
            XCTAssertTrue(viewModel.canNameSpeaker, item.label)
            XCTAssertFalse(viewModel.canRenameSpeakerGlobally, item.label)
            XCTAssertFalse(viewModel.canMergeSpeakerGlobally, item.label)
            viewModel.nameText = "  Alice  "
            await viewModel.saveRename()
            XCTAssertEqual(sent, [.createAssignment(entryID: "line_1", scope: .turn, name: "Alice")], item.label)
        }
    }

    /// The bridge receives one create-new assign carrying the name, and no source-default label.
    func testLineNamingReachesTheBridgeAsOneCreateNewAssign() async throws {
        let bridge = PopoverTestFakeBridge()
        let model = makeModel(bridge: bridge)
        model.annotationSessionID = "sess_name"
        bridge.documentResponsePayload = [
            "session_id": "sess_name",
            "speakers": [["id": "ls:4", "name": "Alice", "human": true, "color_index": 4]],
            "assignments": ["line_1": "ls:4"], "notices": 0, "op_id": "00000000000000000000000000000011"
        ]
        var dismissed = false
        let viewModel = ScarecrowSpeakerPopoverViewModel(
            turn: ScarecrowSpeakerTurn(id: "line_1", elapsed: 1, source: "sys", text: "Hi",
                                       speakerID: "ls:sys", speakerName: "System speaker"),
            otherSpeakers: [Self.sysDefault, Self.confirmed],
            onOp: { _ = try await model.sendSpeakerOp($0) }, onDismiss: { dismissed = true })
        viewModel.nameText = "Alice"
        await viewModel.saveRename()
        XCTAssertTrue(dismissed)
        XCTAssertEqual(bridge.lastCommandName, "live_speaker_op")
        let payload = try XCTUnwrap(bridge.lastCommandPayload)
        XCTAssertEqual(NSDictionary(dictionary: payload), NSDictionary(dictionary: [
            "op": "assign", "entry_id": "line_1", "scope": "turn", "create_new": true, "name": "Alice"]))
        XCTAssertEqual(model.lastHumanOpID, "00000000000000000000000000000011")
    }

    /// Without detection the source default is the only way to name anyone, so it is renamed.
    func testSourceDefaultWithoutDetectionStillRenamesTheSource() async {
        var sent: [ScarecrowLiveSpeakerOp] = []
        let viewModel = editor("ls:sys", speakers: [Self.micDefault, Self.sysDefault]) { sent.append($0) }
        XCTAssertFalse(viewModel.isDetectionActive)
        XCTAssertFalse(viewModel.namesVoiceFromThisLine)
        XCTAssertTrue(viewModel.canRenameSpeakerGlobally)
        XCTAssertTrue(viewModel.canNameSpeaker)
        viewModel.nameText = "Alice"
        await viewModel.saveRename()
        XCTAssertEqual(sent, [.label(speakerID: "ls:sys", name: "Alice")])
    }

    /// Pending, runtime-unknown, client-unidentified and unlisted voices are all named per line.
    func testProvisionalAndUnidentifiedRowsNameTheVoiceFromThisLine() async {
        let cases: [(label: String, id: String?, speakers: [ScarecrowLiveSpeaker])] = [
            ("provisional", "ls:3", [Self.sysDefault, Self.pending]),
            ("runtime unknown", "ls:unknown:0123456789abcdef0123", [Self.micDefault, Self.sysDefault]),
            ("truncated snapshot", "unidentified:line_1", [Self.confirmed]),
            ("unlisted source default", nil, [Self.pending]),
        ]
        for item in cases {
            var sent: [ScarecrowLiveSpeakerOp] = []
            let viewModel = editor(item.id, speakers: item.speakers) { sent.append($0) }
            XCTAssertTrue(viewModel.namesVoiceFromThisLine, item.label)
            XCTAssertTrue(viewModel.canNameSpeaker, item.label)
            XCTAssertFalse(viewModel.canRenameSpeakerGlobally, item.label)
            viewModel.nameText = "Alice"
            await viewModel.saveRename()
            XCTAssertEqual(sent, [.createAssignment(entryID: "line_1", scope: .turn, name: "Alice")], item.label)
        }
    }

    /// A confirmed numbered voice keeps its rename-everywhere Save even while detection is on.
    func testConfirmedNumberedVoiceStillRenamesEverywhere() async {
        var sent: [ScarecrowLiveSpeakerOp] = []
        let viewModel = editor("ls:2", speakers: [Self.sysDefault, Self.confirmed, Self.pending]) { sent.append($0) }
        XCTAssertFalse(viewModel.namesVoiceFromThisLine)
        XCTAssertTrue(viewModel.canRenameSpeakerGlobally)
        viewModel.nameText = "Matthew"
        await viewModel.saveRename()
        XCTAssertEqual(sent, [.label(speakerID: "ls:2", name: "Matthew")])
    }

    /// Roster mode offers no naming, and a line without an id cannot be named from that line.
    func testRosterModeAndLinesWithoutAnIDSendNoName() async {
        var sent: [ScarecrowLiveSpeakerOp] = []
        let member = ScarecrowRosterMember(id: "ls:1", name: "A", home: "sys", colorIndex: 0).asSpeaker
        let roster = editor("ls:sys", speakers: [member, Self.sysDefault, Self.pending]) { sent.append($0) }
        XCTAssertTrue(roster.isRosterMode)
        XCTAssertFalse(roster.namesVoiceFromThisLine)
        XCTAssertFalse(roster.canNameSpeaker)
        roster.nameText = "Alice"
        await roster.saveRename()

        let noID = editor("ls:sys", speakers: [Self.sysDefault, Self.confirmed], id: "") { sent.append($0) }
        XCTAssertFalse(noID.namesVoiceFromThisLine)
        XCTAssertFalse(noID.canRenameSpeakerGlobally, "Detection is on, so the source is never renamed")
        noID.nameText = "Alice"
        await noID.saveRename()
        XCTAssertEqual(sent, [])
    }

    func testCreateAssignmentEncodesNameOnlyWhenSet() {
        let plain = ScarecrowLiveSpeakerOp.createAssignment(entryID: "line_1", scope: .turn).encoded()
        XCTAssertEqual(NSDictionary(dictionary: plain), NSDictionary(dictionary: [
            "op": "assign", "entry_id": "line_1", "scope": "turn", "create_new": true]))
        let empty = ScarecrowLiveSpeakerOp.createAssignment(entryID: "line_1", scope: .following, name: "")
        XCTAssertNil(empty.encoded()["name"])
        let named = ScarecrowLiveSpeakerOp.createAssignment(entryID: "line_1", scope: .turn, name: "Alice")
        XCTAssertEqual(NSDictionary(dictionary: named.encoded()), NSDictionary(dictionary: [
            "op": "assign", "entry_id": "line_1", "scope": "turn", "create_new": true, "name": "Alice"]))
    }
}
