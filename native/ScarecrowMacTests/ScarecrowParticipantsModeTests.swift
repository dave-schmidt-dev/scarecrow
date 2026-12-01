import AppKit
import SwiftUI
import XCTest
@testable import ScarecrowMac

/// Answers `live_speaker_op` the way the runtime's journal does for `exclude` and `undo`, and
/// records every op it receives. Synthetic participants only.
private final class RosterScriptBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    let sessionID: String
    var ops: [[String: Any]] = []
    var excluded: [String] = []
    var failNextWith: String?
    private var excludedByOp: [String: String] = [:]
    private var opCount = 0

    init(sessionID: String) { self.sessionID = sessionID }

    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {}

    func sendDocumentCommand(name: String, payload: [String: Any], requestID: String) async throws
        -> ScarecrowRecordingDocumentResponse {
        ops.append(payload)
        if let message = failNextWith {
            failNextWith = nil
            return ScarecrowRecordingDocumentResponse(
                requestID: requestID, command: name, ok: false, state: "recording",
                errorCode: "invalid_command", error: message)
        }
        opCount += 1
        let opID = "op-\(opCount)"
        switch payload["op"] as? String {
        case "exclude":
            if let entry = payload["entry_id"] as? String, !excluded.contains(entry) {
                excluded.append(entry)
                excludedByOp[opID] = entry
            }
        case "undo":
            if let target = payload["target_op_id"] as? String, let entry = excludedByOp[target] {
                excluded.removeAll { $0 == entry }
            }
        default:
            break
        }
        var snapshot = ScarecrowParticipantsModeTests.snapshotPayload(sessionID: sessionID)
        snapshot["op_id"] = opID
        if !excluded.isEmpty { snapshot["excluded"] = excluded }
        return ScarecrowRecordingDocumentResponse(
            requestID: requestID, command: name, ok: true, state: "recording",
            payloadData: try JSONSerialization.data(withJSONObject: snapshot))
    }
}

@MainActor
final class ScarecrowParticipantsModeTests: XCTestCase {
    /// The snapshot shape tests/test_live_speaker_roster.py asserts: three participants A, B, C.
    nonisolated static func snapshotPayload(sessionID: String) -> [String: Any] {
        func member(_ id: String, _ name: String, _ home: String, _ color: Int) -> [String: Any] {
            ["id": id, "name": name, "home": home, "color_index": color]
        }
        func speaker(_ id: String, _ name: String, _ color: Int) -> [String: Any] {
            ["id": id, "name": name, "human": false, "color_index": color, "default": false,
             "provisional": false, "roster": true]
        }
        return [
            "session_id": sessionID,
            "speakers": [speaker("ls:1", "A", 0), speaker("ls:2", "B", 1), speaker("ls:3", "C", 2)],
            "assignments": ["line_0": "ls:1", "line_1": "ls:2", "line_2": "ls:3"],
            "roster": [member("ls:1", "A", "mic", 0), member("ls:2", "B", "sys", 1), member("ls:3", "C", "sys", 2)],
            "roster_prior": ["mic": "ls:1", "sys": "ls:2"],
        ]
    }

    /// Embedded copy of the exclude entry in tests/fixtures/live_speaker_roster_ops.json: reading
    /// ~/Documents from the test host raises a TCC prompt that blocks headless gates.
    static let excludeFixture = #"{"op":"exclude","op_id":"x1","ts":5.0,"entry_id":"line_2"}"#

    private let sessionID = "session_roster_test"

    private func makeModel(_ bridge: ScarecrowBridgeServing) -> ScarecrowLocalRecorderViewModel {
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge, microphonePermission: CaptureFakePermission())
        model.connectionState = .connected
        model.runtimeState = .recording
        model.annotationSessionID = sessionID
        return model
    }

    /// Mounts transcript lines into the model's live mirror. Entries are (id, source, text, words).
    private func mount(_ model: ScarecrowLocalRecorderViewModel,
                       _ entries: [(String, String, String, [[Any]]?)]) throws {
        let changed: [[String: Any]] = entries.enumerated().map { offset, entry in
            var item: [String: Any] = [
                "entry_id": entry.0, "entry_type": "transcript", "source": entry.1,
                "elapsed": Double(offset) + 1, "text": entry.2, "is_deleted": false,
            ]
            if let words = entry.3 { item["words"] = words }
            return item
        }
        model.applyLive(try ScarecrowLiveUpdate.decode([
            "kind": "delta", "recording_id": sessionID, "address": sessionID, "seq": 1, "generation": 0,
            "count": entries.count, "prefix_digest": "p1", "base_count": 0, "base_prefix_digest": "p0",
            "status": "accepted", "suppressed": [],
            "delta": ["base_projection_digest": NSNull(), "projection_digest": "d1", "changed": changed,
                      "removed": [] as [String], "truncated": false] as [String: Any],
        ]))
    }

    private func roster(_ model: ScarecrowLocalRecorderViewModel, truncated: Bool = false,
                        assignments: [String: String] = ["line_0": "ls:1", "line_1": "ls:2", "line_2": "ls:3"],
                        excluded: [String] = []) throws {
        var payload = Self.snapshotPayload(sessionID: sessionID)
        payload["assignments"] = assignments
        payload["truncated"] = truncated
        if !excluded.isEmpty { payload["excluded"] = excluded }
        model.applyLiveSpeakers(try ScarecrowLiveSpeakers.decode(payload))
    }

    private func turn(_ id: String = "line_0", speaker: String? = "ls:1", name: String = "A",
                      parent: String? = nil, colorIndex: Int? = 0) -> ScarecrowSpeakerTurn {
        ScarecrowSpeakerTurn(id: id, elapsed: 1, source: "mic", text: "Hello", speakerID: speaker,
                             speakerName: name, parentEntryID: parent, colorIndex: colorIndex)
    }

    // MARK: Decode

    func testSnapshotDecodesRosterPriorAndExcludedKeys() throws {
        var payload = Self.snapshotPayload(sessionID: sessionID)
        payload["excluded"] = ["line_2"]
        let snapshot = try ScarecrowLiveSpeakers.decode(payload)
        XCTAssertTrue(snapshot.isRosterActive)
        XCTAssertEqual(snapshot.roster.map(\.name), ["A", "B", "C"])
        XCTAssertEqual(snapshot.roster.map(\.home), ["mic", "sys", "sys"])
        XCTAssertEqual(snapshot.roster.map(\.colorIndex), [0, 1, 2])
        XCTAssertEqual(snapshot.rosterPrior, ["mic": "ls:1", "sys": "ls:2"])
        XCTAssertEqual(snapshot.excluded, ["line_2"])
        XCTAssertTrue(snapshot.speakers.allSatisfy(\.isRoster))
        XCTAssertEqual(snapshot.pickerSpeakers.map(\.id), ["ls:1", "ls:2", "ls:3"])
        XCTAssertEqual(snapshot.colorIndexes, ["ls:1": 0, "ls:2": 1, "ls:3": 2])
    }

    func testConfiguredMicIdentityIsAssignableBesideSystemOnlyRoster() throws {
        var payload = Self.snapshotPayload(sessionID: sessionID)
        payload["roster"] = [["id": "ls:1", "name": "Jordan", "home": "sys", "color_index": 0]]
        payload["roster_prior"] = ["mic": "ls:mic", "sys": "ls:1"]
        payload["speakers"] = [
            ["id": "ls:1", "name": "Jordan", "human": false, "color_index": 0,
             "default": false, "provisional": false, "roster": true],
            ["id": "ls:mic", "name": "Dave", "human": false, "color_index": 1,
             "default": true, "configured": true, "provisional": false, "roster": false],
            ["id": "ls:sys", "name": "System speaker", "human": false, "color_index": 2,
             "default": true, "configured": false, "provisional": false, "roster": false],
        ]

        let snapshot = try ScarecrowLiveSpeakers.decode(payload)

        XCTAssertEqual(snapshot.roster.map(\.id), ["ls:1"], "The fallback does not join Participants")
        XCTAssertEqual(snapshot.pickerSpeakers.map(\.id), ["ls:1", "ls:mic"])
        XCTAssertEqual(snapshot.pickerSpeakers.last?.name, "Dave")
    }

    func testSnapshotWithoutRosterKeysDecodesAsOpenSet() throws {
        let snapshot = try ScarecrowLiveSpeakers.decode([
            "session_id": sessionID,
            "speakers": [["id": "ls:1", "name": "Speaker 1", "human": false, "color_index": 4]],
            "assignments": ["line_0": "ls:1"],
        ])
        XCTAssertFalse(snapshot.isRosterActive)
        XCTAssertEqual(snapshot.roster, [])
        XCTAssertEqual(snapshot.rosterPrior, [:])
        XCTAssertEqual(snapshot.excluded, [])
        XCTAssertFalse(snapshot.speakers[0].isRoster)
        XCTAssertEqual(snapshot.pickerSpeakers, snapshot.speakers)
        XCTAssertEqual(snapshot.colorIndexes, ["ls:1": 4])
    }

    func testMalformedRosterMemberIsDroppedNotFatal() throws {
        var payload = Self.snapshotPayload(sessionID: sessionID)
        payload["roster"] = [["id": "ls:1", "name": "A", "color_index": 0], ["name": "no id"], ["id": "ls:9", "name": ""]]
        let snapshot = try ScarecrowLiveSpeakers.decode(payload)
        XCTAssertEqual(snapshot.roster.map(\.id), ["ls:1"])
        XCTAssertEqual(snapshot.roster[0].home, "any")
    }

    func testExcludeOpEncodesLikeThePythonFixture() throws {
        let fixture = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(Self.excludeFixture.utf8)) as? [String: Any])
        let encoded = ScarecrowLiveSpeakerOp.exclude(entryID: "line_2", opID: "x1", ts: 5.0).encoded()
        XCTAssertEqual(NSDictionary(dictionary: encoded), NSDictionary(dictionary: fixture))
        XCTAssertEqual(ScarecrowLiveSpeakerOp.exclude(entryID: "line_2").encoded().keys.sorted(), ["entry_id", "op"])
    }

    // MARK: Popover

    func testRosterPopoverListsOnlyMembersAndAssignsTheTurn() async throws {
        var ops: [ScarecrowLiveSpeakerOp] = []
        var dismissed = false
        let members = try ScarecrowLiveSpeakers.decode(Self.snapshotPayload(sessionID: sessionID)).pickerSpeakers
        let viewModel = ScarecrowSpeakerPopoverViewModel(
            turn: turn(), otherSpeakers: members, lastHumanOpID: nil, newSpeakerID: "ls:4",
            onOp: { ops.append($0) }, onDismiss: { dismissed = true })

        XCTAssertTrue(viewModel.isRosterMode)
        XCTAssertEqual(viewModel.rosterMembers.map(\.name), ["A", "B", "C"])
        XCTAssertEqual(viewModel.assignableSpeakers.map(\.name), ["B", "C"], "The current member is checked, not offered")
        await viewModel.assignTurn(to: "ls:2")
        XCTAssertEqual(ops, [.assign(entryID: "line_0", speakerID: "ls:2", scope: .turn)])
        XCTAssertTrue(dismissed)

        ops = []
        await viewModel.assignTurn(to: "ls:1")
        await viewModel.assignTurn(to: "ls:99")
        XCTAssertEqual(ops, [], "Re-picking the current member and a non-member send nothing")
    }

    func testRosterPopoverBlocksRenameMergeAndManualSplitButAllowsRejoin() async throws {
        var ops: [ScarecrowLiveSpeakerOp] = []
        let members = try ScarecrowLiveSpeakers.decode(Self.snapshotPayload(sessionID: sessionID)).pickerSpeakers
        let piece = turn("line_1~2", speaker: "ls:3", name: "C", parent: "line_1", colorIndex: 2)
        let viewModel = ScarecrowSpeakerPopoverViewModel(
            turn: piece, otherSpeakers: members, onOp: { ops.append($0) })

        XCTAssertFalse(viewModel.canRenameSpeakerGlobally)
        XCTAssertFalse(viewModel.canMergeSpeakerGlobally)
        XCTAssertEqual(viewModel.mergeTargets, [])
        XCTAssertTrue(viewModel.canJoinWithLineAbove)
        viewModel.nameText = "Z"
        await viewModel.saveRename()
        await viewModel.merge(into: "ls:1")
        await viewModel.splitTurn()
        await viewModel.splitFollowing()
        XCTAssertEqual(ops, [], "Roster mode never sends label, merge, create_new or split_following")
        await viewModel.joinWithLineAbove()
        XCTAssertEqual(ops, [.unsplit(entryID: "line_1")], "Rejoin only unsplits the parent line")
    }

    func testRosterPopoverUndoesTheLastPick() async throws {
        var ops: [ScarecrowLiveSpeakerOp] = []
        let members = try ScarecrowLiveSpeakers.decode(Self.snapshotPayload(sessionID: sessionID)).pickerSpeakers
        let viewModel = ScarecrowSpeakerPopoverViewModel(
            turn: turn(), otherSpeakers: members, lastHumanOpID: "op-7", onOp: { ops.append($0) })
        XCTAssertTrue(viewModel.canUndo)
        await viewModel.undo()
        XCTAssertEqual(ops, [.undo(targetOpID: "op-7")])
    }

    func testOpenSetPopoverKeepsItsToolsAndRemoveLineWorksInBothModes() async throws {
        let open = ScarecrowSpeakerPopoverViewModel(
            turn: turn(speaker: "ls:1", name: "Speaker 1"),
            otherSpeakers: [ScarecrowLiveSpeaker(id: "ls:1", name: "Speaker 1", isHuman: false, colorIndex: 0)])
        XCTAssertFalse(open.isRosterMode)
        XCTAssertTrue(open.canRenameSpeakerGlobally)

        for (label, speakers) in [
            ("open-set", open.otherSpeakers),
            ("roster", try ScarecrowLiveSpeakers.decode(Self.snapshotPayload(sessionID: sessionID)).pickerSpeakers),
        ] {
            var ops: [ScarecrowLiveSpeakerOp] = []
            var dismissed = false
            let viewModel = ScarecrowSpeakerPopoverViewModel(
                turn: turn("line_5"), otherSpeakers: speakers,
                onOp: { ops.append($0) }, onDismiss: { dismissed = true })
            XCTAssertTrue(viewModel.canRemoveLine, label)
            await viewModel.removeLine()
            XCTAssertEqual(ops, [.exclude(entryID: "line_5")], label)
            XCTAssertTrue(dismissed, label)
        }
    }

    /// The roster popover and the eight-badge strip lay out with real content. Set
    /// SCARECROW_PARTICIPANTS_RENDER_DIR to an absolute directory to keep PNGs for a visual check.
    func testRosterPopoverAndBadgeStripRender() throws {
        let members = try ScarecrowLiveSpeakers.decode(Self.snapshotPayload(sessionID: sessionID)).pickerSpeakers
        let popover = NSHostingView(rootView: ScarecrowSpeakerPopover(
            turn: turn(), otherSpeakers: members, lastHumanOpID: "op-3")
            .background(Color.scarecrowSurface).environment(\.colorScheme, .dark))
        popover.frame = NSRect(x: 0, y: 0, width: 260, height: 240)
        popover.layoutSubtreeIfNeeded()
        XCTAssertGreaterThan(popover.fittingSize.height, 120, "Members, Remove line and Undo all take room")
        try retainPNG(popover, name: "roster-popover")

        let rows = ["A", "B", "C", "D", "E", "F", "G", "H"].enumerated().map { offset, name in
            turn("line_\(offset)", speaker: "ls:\(offset + 1)", name: name, colorIndex: offset)
        }
        let strip = NSHostingView(rootView: VStack(alignment: .leading, spacing: 6) {
            ForEach(rows) { ScarecrowSpeakerTurnRow(turn: $0, onRemoveLine: { _ in }) }
        }
        .padding(12).frame(width: 420).background(Color.scarecrowBackground).environment(\.colorScheme, .dark))
        // Eight rows need more than a fixed 320 pt; a frame that is too short centres the overflow
        // and clips the first row, so the host takes the content's own height.
        strip.frame = NSRect(x: 0, y: 0, width: 420, height: strip.fittingSize.height)
        strip.layoutSubtreeIfNeeded()
        XCTAssertGreaterThan(strip.fittingSize.height, 8 * 16)
        try retainPNG(strip, name: "badge-strip")
    }

    private func retainPNG(_ host: NSView, name: String) throws {
        guard let path = ProcessInfo.processInfo.environment["SCARECROW_PARTICIPANTS_RENDER_DIR"] else { return }
        XCTAssertTrue((path as NSString).isAbsolutePath, "Render output must be an explicit absolute directory")
        guard (path as NSString).isAbsolutePath else { return }
        let directory = URL(fileURLWithPath: path, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        host.layoutSubtreeIfNeeded()
        let bitmap = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
        host.effectiveAppearance.performAsCurrentDrawingAppearance { host.cacheDisplay(in: host.bounds, to: bitmap) }
        try XCTUnwrap(bitmap.representation(using: .png, properties: [:])).write(
            to: directory.appendingPathComponent("participants-\(name).png"), options: .atomic)
    }

    // MARK: Remove line and Undo

    func testRemoveLineSendsExcludeHidesTheRowAndUndoRestoresIt() async throws {
        let bridge = RosterScriptBridge(sessionID: sessionID)
        let model = makeModel(bridge)
        try mount(model, [("line_0", "mic", "One", nil), ("line_1", "sys", "Two", nil), ("line_2", "sys", "Three", nil)])
        try roster(model)
        XCTAssertEqual(try XCTUnwrap(model.captureSpeakerTurns).map(\.id), ["line_0", "line_1", "line_2"])

        await model.removeLine("line_1")

        XCTAssertEqual(bridge.ops.count, 1)
        XCTAssertEqual(bridge.ops[0]["op"] as? String, "exclude")
        XCTAssertEqual(bridge.ops[0]["entry_id"] as? String, "line_1")
        XCTAssertEqual(model.liveExcludedEntries, ["line_1"])
        XCTAssertEqual(try XCTUnwrap(model.captureSpeakerTurns).map(\.id), ["line_0", "line_2"])
        XCTAssertEqual(model.removedLines, [ScarecrowRemovedLine(entryID: "line_1", opID: "op-1")])
        XCTAssertNil(model.errorMessage)

        await model.undoRemovedLine()

        XCTAssertEqual(bridge.ops.last?["op"] as? String, "undo")
        XCTAssertEqual(bridge.ops.last?["target_op_id"] as? String, "op-1")
        XCTAssertEqual(model.liveExcludedEntries, [])
        XCTAssertEqual(try XCTUnwrap(model.captureSpeakerTurns).map(\.id), ["line_0", "line_1", "line_2"])
        XCTAssertEqual(model.removedLines, [], "A restored line no longer needs its notice")
    }

    func testRemoveLineIsIdempotentAndFailureHidesNothing() async throws {
        let bridge = RosterScriptBridge(sessionID: sessionID)
        let model = makeModel(bridge)
        try mount(model, [("line_0", "mic", "One", nil), ("line_1", "sys", "Two", nil)])
        try roster(model)

        bridge.failNextWith = "No such line"
        await model.removeLine("line_1")
        XCTAssertEqual(model.liveExcludedEntries, [])
        XCTAssertEqual(model.removedLines, [])
        XCTAssertEqual(model.errorMessage, "No such line")
        XCTAssertEqual(try XCTUnwrap(model.captureSpeakerTurns).count, 2)

        await model.removeLine("line_1")
        await model.removeLine("line_1")
        XCTAssertEqual(bridge.ops.count, 2, "A line already removed is not removed twice")
        XCTAssertEqual(model.removedLines.count, 1)
    }

    func testDismissingTheNoticeKeepsTheLineRemoved() async throws {
        let bridge = RosterScriptBridge(sessionID: sessionID)
        let model = makeModel(bridge)
        try mount(model, [("line_0", "mic", "One", nil)])
        try roster(model)
        await model.removeLine("line_0")
        model.dismissRemovedLines()
        XCTAssertEqual(model.removedLines, [])
        XCTAssertEqual(model.liveExcludedEntries, ["line_0"])
        XCTAssertEqual(try XCTUnwrap(model.captureSpeakerTurns).count, 0)
    }

    func testEndedSessionClearsTheRemovedLineNotice() async throws {
        let bridge = RosterScriptBridge(sessionID: sessionID)
        let model = makeModel(bridge)
        try mount(model, [("line_0", "mic", "One", nil)])
        try roster(model)
        await model.removeLine("line_0")
        XCTAssertEqual(model.removedLines.count, 1)
        model.resetSessionTelemetry()
        XCTAssertEqual(model.removedLines, [], "The notice must not outlive its transcript")
        XCTAssertNil(model.lastHumanOpID)
    }

    func testRemovedLineNoticeHidesItselfAndTheLineStaysRemoved() async throws {
        XCTAssertEqual(makeModel(RosterScriptBridge(sessionID: sessionID)).removedLinesClearDelay, .seconds(15))
        let bridge = RosterScriptBridge(sessionID: sessionID)
        let model = makeModel(bridge)
        model.removedLinesClearDelay = .milliseconds(50)
        try mount(model, [("line_0", "mic", "One", nil)])
        try roster(model)
        await model.removeLine("line_0")
        XCTAssertEqual(model.removedLines.count, 1)
        for _ in 0..<100 where !model.removedLines.isEmpty {
            try await Task.sleep(for: .milliseconds(20))
        }
        XCTAssertEqual(model.removedLines, [], "The notice must hide itself after the delay")
        XCTAssertTrue(model.liveExcludedEntries.contains("line_0"), "Hiding the notice must not restore the line")
    }

    func testSplitPartCannotBeRemovedAndItsPopoverSendsNothing() async throws {
        XCTAssertTrue(turn("line_5").canRemoveLine)
        XCTAssertFalse(turn("line_5~1", parent: "line_5").canRemoveLine)
        XCTAssertFalse(turn("line_5~2", parent: "line_5").canRemoveLine)
        XCTAssertEqual(ScarecrowSpeakerTurn.rejoinToRemoveHelp, "Rejoin the line to remove it")

        let members = try ScarecrowLiveSpeakers.decode(Self.snapshotPayload(sessionID: sessionID)).pickerSpeakers
        for (label, speakers) in [("open-set", [ScarecrowLiveSpeaker]()), ("roster", members)] {
            var ops: [ScarecrowLiveSpeakerOp] = []
            let part = ScarecrowSpeakerPopoverViewModel(
                turn: turn("line_5~2", parent: "line_5"), otherSpeakers: speakers,
                onOp: { ops.append($0) }, onDismiss: {})
            XCTAssertFalse(part.canRemoveLine, label)
            await part.removeLine()
            XCTAssertEqual(ops, [], label)

            let whole = ScarecrowSpeakerPopoverViewModel(
                turn: turn("line_5"), otherSpeakers: speakers, onOp: { ops.append($0) }, onDismiss: {})
            XCTAssertTrue(whole.canRemoveLine, label)
            await whole.removeLine()
            XCTAssertEqual(ops, [.exclude(entryID: "line_5")], label)
        }
    }

    func testSplitPartIdsAreRecognisedLikeTheRuntime() {
        for (id, parent) in [("line_1~1", "line_1"), ("line_1~4", "line_1")] {
            XCTAssertEqual(ScarecrowSpeakerTurn.splitParentID(of: id), parent, id)
        }
        for id in ["line_1", "line_1~0", "line_1~5", "line_1~", "~1", "line_1~a", "line_1~-1", "line_1~٣", "a~b~2", ""] {
            XCTAssertNil(ScarecrowSpeakerTurn.splitParentID(of: id), id)
        }
    }

    func testRemoveLineNeverSendsASplitPartButStillRemovesTheWholeLine() async throws {
        let bridge = RosterScriptBridge(sessionID: sessionID)
        let model = makeModel(bridge)
        try mount(model, [("line_0", "mic", "One", nil), ("line_1", "sys", "Two", nil)])
        try roster(model)

        await model.removeLine("line_1~2")
        await model.removeLine("line_1~1")
        XCTAssertEqual(bridge.ops.count, 0, "A split part is never journaled as an exclude")
        XCTAssertNil(model.errorMessage)
        XCTAssertEqual(model.removedLines, [])

        await model.removeLine("line_1")
        XCTAssertEqual(bridge.ops.compactMap { $0["entry_id"] as? String }, ["line_1"])
        XCTAssertEqual(model.liveExcludedEntries, ["line_1"])
    }

    func testExcludedSegmentAndWholeLineLeaveTheTurnsAndBlocks() {
        let words: [ScarecrowLiveWord] = [("One", 0.0), ("two", 0.5), ("three", 1.0), ("four", 1.5)]
            .map { ScarecrowLiveWord(start: $0.1, end: $0.1 + 0.4, text: $0.0) }
        let entries = [
            ScarecrowLiveEntry(entryID: "line_0", entryType: "transcript", source: "mic", elapsed: 1, text: "Zero"),
            ScarecrowLiveEntry(entryID: "line_1", entryType: "transcript", source: "mic", elapsed: 2,
                               text: "One two three four", words: words),
            ScarecrowLiveEntry(entryID: "line_2", entryType: "transcript", source: "mic", elapsed: 9, text: "Two"),
        ]
        let turns = ScarecrowSpeakerTurn.turns(
            from: entries, splits: ["line_1": [2]], excluded: ["line_1~1", "line_2"])
        XCTAssertEqual(turns.map(\.id), ["line_0", "line_1~2"])
        XCTAssertEqual(turns[1].text, "three four", "Removing a segment keeps the other segment's words")

        let whole = ScarecrowSpeakerTurn.turns(from: entries, splits: ["line_1": [2]], excluded: ["line_1"])
        XCTAssertEqual(whole.map(\.id), ["line_0", "line_2"])

        let divided = entries[0...0] + [ScarecrowLiveEntry(
            entryID: "pause", entryType: "pause", elapsed: 5, text: "pause")]
            + entries[2...2]
        XCTAssertEqual(ScarecrowSpeakerBlock.breaksBefore(in: Array(divided)), ["line_2"])
        XCTAssertEqual(ScarecrowSpeakerBlock.breaksBefore(in: Array(divided), excluded: ["line_2"]), [])
    }

    // MARK: Badge colors

    func testTurnsCarryTheSnapshotColorIndex() throws {
        let bridge = RosterScriptBridge(sessionID: sessionID)
        let model = makeModel(bridge)
        try mount(model, [("line_0", "mic", "One", nil), ("line_1", "sys", "Two", nil), ("line_2", "sys", "Three", nil)])
        try roster(model)
        let turns = try XCTUnwrap(model.captureSpeakerTurns)
        XCTAssertEqual(turns.map(\.speakerName), ["A", "B", "C"])
        XCTAssertEqual(turns.map(\.colorIndex), [0, 1, 2])

        let bare = ScarecrowSpeakerTurn.turns(from: [
            ScarecrowLiveEntry(entryID: "x", entryType: "transcript", source: "mic", text: "Hi"),
        ])
        XCTAssertNil(bare[0].colorIndex, "Without a snapshot there is no index to carry")
    }

    func testPaletteHasEightDistinctReadableInks() throws {
        let palette = Color.scarecrowSpeakerPalette
        XCTAssertEqual(palette.count, 8)
        func srgb(_ color: Color) throws -> [Double] {
            let ns = try XCTUnwrap(NSColor(color).usingColorSpace(.sRGB))
            return [Double(ns.redComponent), Double(ns.greenComponent), Double(ns.blueComponent)]
        }
        func linear(_ c: Double) -> Double { c <= 0.04045 ? c / 12.92 : pow((c + 0.055) / 1.055, 2.4) }
        func luminance(_ rgb: [Double]) -> Double {
            let v = rgb.map(linear)
            return v[0] * 0.2126 + v[1] * 0.7152 + v[2] * 0.0722
        }
        func lab(_ rgb: [Double]) -> [Double] {
            let v = rgb.map(linear)
            let x = (0.4124 * v[0] + 0.3576 * v[1] + 0.1805 * v[2]) / 0.95047
            let y = 0.2126 * v[0] + 0.7152 * v[1] + 0.0722 * v[2]
            let z = (0.0193 * v[0] + 0.1192 * v[1] + 0.9505 * v[2]) / 1.08883
            func f(_ t: Double) -> Double { t > 0.008856 ? cbrt(t) : 7.787 * t + 16.0 / 116.0 }
            return [116 * f(y) - 16, 500 * (f(x) - f(y)), 200 * (f(y) - f(z))]
        }
        let inks = try (palette + [Color.scarecrowSpeakerNeutral]).map(srgb)
        for base in [Color.scarecrowBackground, Color.scarecrowSurface] {
            let ground = try srgb(base)
            for (index, ink) in inks.enumerated() {
                let badge = zip(ink, ground).map { $0 * 0.12 + $1 * 0.88 }
                let contrast = (luminance(ink) + 0.05) / (luminance(badge) + 0.05)
                XCTAssertGreaterThanOrEqual(contrast, 4.5, "Ink \(index) on its badge")
            }
        }
        for i in 0..<8 {
            for j in (i + 1)..<8 {
                let a = lab(inks[i]), b = lab(inks[j])
                let distance = sqrt(zip(a, b).map { ($0 - $1) * ($0 - $1) }.reduce(0, +))
                XCTAssertGreaterThanOrEqual(distance, 20, "Inks \(i) and \(j) must be tellable apart")
            }
        }
        XCTAssertEqual(try srgb(Color.scarecrowSpeakerColor(index: 9)), try srgb(palette[1]), "An index past the palette wraps")
        XCTAssertEqual(try srgb(Color.scarecrowSpeakerColor(index: -1)), try srgb(palette[7]), "A negative index counts from the end")
    }

    func testBadgeColorPrefersIndexThenNameThenNeutral() throws {
        func rgb(_ color: Color) throws -> [CGFloat] {
            let ns = try XCTUnwrap(NSColor(color).usingColorSpace(.sRGB))
            return [ns.redComponent, ns.greenComponent, ns.blueComponent]
        }
        let indexed = turn(speaker: "ls:1", name: "A", colorIndex: 5)
        XCTAssertEqual(try rgb(ScarecrowSpeakerTurnRow.badgeColor(for: indexed)),
                       try rgb(Color.scarecrowSpeakerColor(index: 5)))
        let named = turn(speaker: "ls:1", name: "A", colorIndex: nil)
        XCTAssertEqual(try rgb(ScarecrowSpeakerTurnRow.badgeColor(for: named)),
                       try rgb(ScarecrowSpeakerTurnRow.speakerColor("ls:1")))
        for unidentified in [turn(speaker: nil, name: "Speaker 1", colorIndex: nil),
                             turn(speaker: "unidentified:line_3", name: "Unidentified", colorIndex: nil)] {
            XCTAssertEqual(try rgb(ScarecrowSpeakerTurnRow.badgeColor(for: unidentified)),
                           try rgb(Color.scarecrowSpeakerNeutral))
        }
    }

    // MARK: Truncation

    func testTruncatedRosterSnapshotFallsBackToTheSourcePriorMember() throws {
        let bridge = RosterScriptBridge(sessionID: sessionID)
        let model = makeModel(bridge)
        try mount(model, [("line_0", "mic", "One", nil), ("line_1", "sys", "Two", nil)])
        try roster(model, truncated: true, assignments: [:])
        let turns = try XCTUnwrap(model.captureSpeakerTurns)
        XCTAssertEqual(turns.map(\.speakerName), ["A", "B"], "mic falls back to A and sys to B, not Unidentified")
        XCTAssertEqual(turns.map(\.speakerID), ["ls:1", "ls:2"])
        XCTAssertEqual(turns.map(\.colorIndex), [0, 1])
    }

    func testTruncatedSplitSegmentsAndOpenSetKeepTheirOwnFallbacks() throws {
        let bridge = RosterScriptBridge(sessionID: sessionID)
        let model = makeModel(bridge)
        let words: [[Any]] = [[0.0, 0.4, "One"], [0.5, 0.9, "two"], [1.0, 1.4, "three"]]
        try mount(model, [("line_0", "sys", "One two three", words)])
        var payload = Self.snapshotPayload(sessionID: sessionID)
        payload["assignments"] = [:] as [String: String]
        payload["truncated"] = true
        payload["splits"] = ["line_0": [1]]
        model.applyLiveSpeakers(try ScarecrowLiveSpeakers.decode(payload))
        XCTAssertEqual(try XCTUnwrap(model.captureSpeakerTurns).map(\.speakerName), ["B", "B"],
                       "A trimmed split line shows the prior member on both segments")

        let openSet = makeModel(bridge)
        try mount(openSet, [("line_0", "mic", "One", nil)])
        openSet.applyLiveSpeakers(try ScarecrowLiveSpeakers.decode([
            "session_id": sessionID, "speakers": [] as [[String: Any]], "assignments": [:] as [String: String],
            "truncated": true,
        ]))
        XCTAssertEqual(try XCTUnwrap(openSet.captureSpeakerTurns).map(\.speakerName), ["Unidentified"])
    }
}
