import Foundation
import XCTest
@testable import ScarecrowMac

final class ScarecrowSpeakerTurnTests: XCTestCase {
    func testDisplayBlocksPreserveIdentityWordsAndOriginalEditTargets() {
        func turn(_ id: String, _ text: String, source: String = "mic", speaker: String = "s1",
                  parent: String? = nil) -> ScarecrowSpeakerTurn {
            .init(id: id, elapsed: 10, source: source, text: text, speakerID: speaker,
                  speakerName: speaker, parentEntryID: parent)
        }
        let first = turn("line_1", "Hello,")
        let second = turn("line_2", "  world.  ")
        let initial = ScarecrowSpeakerBlock.group([first])[0]
        let appended = ScarecrowSpeakerBlock.group([first, second])[0]
        XCTAssertEqual(initial.id, appended.id)
        XCTAssertEqual(appended.text, "Hello, world.")
        XCTAssertEqual(appended.turns.map(\.id), ["line_1", "line_2"])
        XCTAssertEqual(appended.turns[1].text, "  world.  ")
        XCTAssertEqual(ScarecrowSpeakerBlock.group([first, second], breaksBefore: ["line_2"]).count, 2)
        XCTAssertEqual(ScarecrowSpeakerBlock.group([first, turn("line_2", "changed", speaker: "s2")]).count, 2)
        XCTAssertEqual(ScarecrowSpeakerBlock.group([first, turn("line_2", "system", source: "sys")]).count, 2)
        let split = turn("line_2~1", "split", parent: "line_2")
        XCTAssertEqual(ScarecrowSpeakerBlock.group([first, split, second]).count, 1,
                       "Split pieces from the same speaker and source merge into the run")
        XCTAssertEqual(ScarecrowSpeakerBlock.group([first, split, second])[0].turns.map(\.id),
                       ["line_1", "line_2~1", "line_2"])
        XCTAssertEqual(ScarecrowSpeakerBlock.group([first, second]).count, 1, "Rejoin rebuilds the display run")
    }

    /// A continuing speaker's split pieces form one row; a different speaker or source still breaks it.
    func testSplitPiecesOfContinuingSpeakerMergeIntoOneBlock() {
        func piece(_ id: String, _ text: String, speaker: String = "s1", source: String = "mic",
                   parent: String? = "line_1") -> ScarecrowSpeakerTurn {
            .init(id: id, elapsed: 10, source: source, text: text, speakerID: speaker,
                  speakerName: speaker, parentEntryID: parent)
        }
        let pieces = [piece("line_1~1", "One."), piece("line_1~2", "Two."), piece("line_1~3", "Three.")]
        let blocks = ScarecrowSpeakerBlock.group(pieces)
        XCTAssertEqual(blocks.count, 1)
        XCTAssertEqual(blocks[0].text, "One. Two. Three.")
        XCTAssertEqual(blocks[0].turns.map(\.parentEntryID), ["line_1", "line_1", "line_1"],
                       "Every split piece stays an editable original turn, so Rejoin is reachable")
        XCTAssertEqual(ScarecrowSpeakerBlock.group([pieces[0], piece("line_1~2", "Two.", speaker: "s2"), pieces[2]]).count, 3)
        XCTAssertEqual(ScarecrowSpeakerBlock.group([pieces[0], piece("line_1~2", "Two.", source: "sys")]).count, 2)
        XCTAssertEqual(ScarecrowSpeakerBlock.group(pieces, breaksBefore: ["line_1~2"]).count, 2)
    }

    /// Turn and block rows share one elapsed label: MM:SS, H:MM:SS from one hour.
    func testTurnAndBlockRowsShareElapsedLabel() {
        XCTAssertEqual(ScarecrowSpeakerTurnRow.elapsedLabel(nil), "00:00")
        XCTAssertEqual(ScarecrowSpeakerTurnRow.elapsedLabel(65), "01:05")
        XCTAssertEqual(ScarecrowSpeakerTurnRow.elapsedLabel(3599), "59:59")
        XCTAssertEqual(ScarecrowSpeakerTurnRow.elapsedLabel(3661), "1:01:01")
        for value in [0.0, 5, 65, 3599, 3600, 3661, 36_000] {
            XCTAssertEqual(ScarecrowSpeakerTurnRow.elapsedLabel(value), ScarecrowTranscriptBucket.elapsedLabel(value))
        }
    }

    func testInterveningMirrorDividerBreaksDisplayBlock() {
        let entries = [
            ScarecrowLiveEntry(entryID: "a", entryType: "transcript", source: "mic", text: "one"),
            ScarecrowLiveEntry(entryID: "divider", entryType: "pause", text: "pause"),
            ScarecrowLiveEntry(entryID: "b", entryType: "transcript", source: "mic", text: "two")]
        let breaks = ScarecrowSpeakerBlock.breaksBefore(in: entries)
        XCTAssertEqual(breaks, ["b"])
        XCTAssertEqual(ScarecrowSpeakerBlock.group(ScarecrowSpeakerTurn.turns(from: entries), breaksBefore: breaks).count, 2)
    }

    func testLateSysEntryRendersInEntryOrder() {
        let entry1 = ScarecrowLiveEntry(
            entryID: "mic-1",
            entryType: "transcript",
            source: "mic",
            elapsed: 10.0,
            text: "Hello from mic"
        )
        let entry2 = ScarecrowLiveEntry(
            entryID: "sys-1",
            entryType: "transcript",
            source: "sys",
            elapsed: 2.0,
            text: "Late arriving system entry"
        )

        let turns = ScarecrowSpeakerTurn.turns(from: [entry1, entry2])
        XCTAssertEqual(turns.count, 2)
        XCTAssertEqual(turns[0].id, "mic-1")
        XCTAssertEqual(turns[0].elapsed, 10.0)
        XCTAssertEqual(turns[0].text, "Hello from mic")
        XCTAssertEqual(turns[1].id, "sys-1")
        XCTAssertEqual(turns[1].elapsed, 2.0)
        XCTAssertEqual(turns[1].text, "Late arriving system entry")
    }

    func testDeletedEntryRendersNoRow() {
        let active = ScarecrowLiveEntry(
            entryID: "e-active",
            entryType: "transcript",
            source: "mic",
            elapsed: 1.0,
            text: "I am visible",
            isDeleted: false
        )
        let deleted = ScarecrowLiveEntry(
            entryID: "e-deleted",
            entryType: "transcript",
            source: "mic",
            elapsed: 2.0,
            text: "I am deleted",
            isDeleted: true
        )
        let nonTranscript = ScarecrowLiveEntry(
            entryID: "e-event",
            entryType: "annotation",
            source: "mic",
            elapsed: 3.0,
            text: "Not a transcript line",
            isDeleted: false
        )

        let turns = ScarecrowSpeakerTurn.turns(from: [active, deleted, nonTranscript])
        XCTAssertEqual(turns.count, 1)
        XCTAssertEqual(turns[0].id, "e-active")
        XCTAssertEqual(turns[0].text, "I am visible")
    }

    func testFallbackNamesFollowTheAudioSourceNotAppearanceOrder() {
        let entry1 = ScarecrowLiveEntry(
            entryID: "e1",
            entryType: "transcript",
            source: "mic",
            elapsed: 1.0,
            text: "Mic first"
        )
        let entry2 = ScarecrowLiveEntry(
            entryID: "e2",
            entryType: "transcript",
            source: "sys",
            elapsed: 2.0,
            text: "Sys second"
        )
        let entry3 = ScarecrowLiveEntry(
            entryID: "e3",
            entryType: "transcript",
            source: "mic",
            elapsed: 3.0,
            text: "Mic again"
        )

        let turns = ScarecrowSpeakerTurn.turns(from: [entry1, entry2, entry3])
        XCTAssertEqual(turns.count, 3)
        XCTAssertEqual(turns[0].speakerName, "Mic speaker")
        XCTAssertEqual(turns[1].speakerName, "System speaker")
        XCTAssertEqual(turns[2].speakerName, "Mic speaker")

        // Inverted first appearance: sys first, mic second
        let turnsInverted = ScarecrowSpeakerTurn.turns(from: [entry2, entry1])
        XCTAssertEqual(turnsInverted[0].speakerName, "System speaker")
        XCTAssertEqual(turnsInverted[1].speakerName, "Mic speaker")
    }

    /// Source spellings match the runtime; a line without a source is a microphone line there.
    func testFallbackNamePerSourceSpelling() {
        let expected: [(String?, String)] = [
            ("mic", "Mic speaker"), ("Microphone", "Mic speaker"), (nil, "Mic speaker"), ("", "Mic speaker"),
            ("sys", "System speaker"), ("SYSTEM", "System speaker"), ("line-in", "Speaker"),
        ]
        for (source, name) in expected {
            XCTAssertEqual(ScarecrowSpeakerTurn.defaultName(forSource: source), name, source ?? "nil")
        }
        let entries = ["line-in", "aux", "sys"].enumerated().map { offset, source in
            ScarecrowLiveEntry(entryID: "e\(offset)", entryType: "transcript", source: source, text: "Hi")
        } + [ScarecrowLiveEntry(entryID: "e3", entryType: "transcript", text: "No source")]
        let turns = ScarecrowSpeakerTurn.turns(from: entries)
        XCTAssertEqual(turns.map(\.speakerName), ["Speaker", "Speaker", "System speaker", "Mic speaker"],
                       "No counter: every unnamed line takes its source's name")
        XCTAssertTrue(turns.allSatisfy { $0.speakerID == nil && !$0.isHumanLabel })

        let split = ScarecrowSpeakerTurn.turns(from: [ScarecrowLiveEntry(
            entryID: "line_3", entryType: "transcript", source: "sys", elapsed: 1, text: "One two",
            words: [word(0.0, 0.5, "One"), word(0.5, 1.0, "two")])], splits: ["line_3": [1]])
        XCTAssertEqual(split.map(\.speakerName), ["System speaker", "System speaker"])
    }

    func testExplicitSpeakerFieldWins() {
        let entry1 = ScarecrowLiveEntry(
            entryID: "e1",
            entryType: "transcript",
            source: "mic",
            elapsed: 1.0,
            text: "Dave speaks",
            speaker: "Dave"
        )
        let entry2 = ScarecrowLiveEntry(
            entryID: "e2",
            entryType: "transcript",
            source: "mic",
            elapsed: 2.0,
            text: "Anonymous mic",
            speaker: nil
        )
        let entry3 = ScarecrowLiveEntry(
            entryID: "e3",
            entryType: "transcript",
            source: "sys",
            elapsed: 3.0,
            text: "Assistant speaks",
            speaker: "AI Assistant"
        )

        let turns = ScarecrowSpeakerTurn.turns(from: [entry1, entry2, entry3])
        XCTAssertEqual(turns.count, 3)
        XCTAssertEqual(turns[0].speakerName, "Dave")
        XCTAssertEqual(turns[0].speakerID, "Dave")
        XCTAssertEqual(turns[1].speakerName, "Mic speaker")
        XCTAssertNil(turns[1].speakerID)
        XCTAssertEqual(turns[2].speakerName, "AI Assistant")
        XCTAssertEqual(turns[2].speakerID, "AI Assistant")
    }

    func testMissingSourceAndElapsedDecodeToNilWithoutThrowing() throws {
        let rawMinimal: [String: Any] = [
            "entry_id": "line-minimal",
            "is_deleted": false
        ]
        let entry = try ScarecrowLiveUpdate.decodeEntry(rawMinimal)
        XCTAssertEqual(entry.entryID, "line-minimal")
        XCTAssertNil(entry.source)
        XCTAssertNil(entry.elapsed)
        XCTAssertFalse(entry.isDeleted)

        let rawFull: [String: Any] = [
            "entry_id": "line-full",
            "is_deleted": false,
            "source": "sys",
            "elapsed": 42.5,
            "text": "Detailed line",
            "speaker": "Speaker 9"
        ]
        let entryFull = try ScarecrowLiveUpdate.decodeEntry(rawFull)
        XCTAssertEqual(entryFull.entryID, "line-full")
        XCTAssertEqual(entryFull.source, "sys")
        XCTAssertEqual(entryFull.elapsed, 42.5)
        XCTAssertEqual(entryFull.text, "Detailed line")
        XCTAssertEqual(entryFull.speaker, "Speaker 9")
    }

    func testSpeakersMapCustomizesLabels() {
        let entryMic = ScarecrowLiveEntry(
            entryID: "m1",
            entryType: "transcript",
            source: "mic",
            text: "Mic turn"
        )
        let entrySys = ScarecrowLiveEntry(
            entryID: "s1",
            entryType: "transcript",
            source: "sys",
            text: "Sys turn"
        )
        let entrySpk = ScarecrowLiveEntry(
            entryID: "p1",
            entryType: "transcript",
            source: "mic",
            text: "Mapped turn",
            speaker: "SPEAKER_00"
        )

        let turns = ScarecrowSpeakerTurn.turns(
            from: [entryMic, entrySys, entrySpk],
            speakers: ["mic": "Local Host", "SPEAKER_00": "Interviewee"]
        )
        XCTAssertEqual(turns[0].speakerName, "Local Host")
        XCTAssertEqual(turns[1].speakerName, "System speaker")
        XCTAssertEqual(turns[2].speakerName, "Interviewee")
        XCTAssertEqual(turns[2].speakerID, "SPEAKER_00")
    }

    func testContinuationNeedsSameSpeakerAndSource() {
        func turn(_ id: String, _ speakerID: String?, _ name: String, _ source: String) -> ScarecrowSpeakerTurn {
            ScarecrowSpeakerTurn(id: id, elapsed: 0, source: source, text: "", speakerID: speakerID, speakerName: name)
        }
        let first = turn("a", "ls:1", "Speaker 1", "sys")
        XCTAssertFalse(first.continues(nil))
        XCTAssertTrue(turn("b", "ls:1", "Speaker 1", "sys").continues(first))
        XCTAssertFalse(turn("c", "ls:2", "Speaker 2", "sys").continues(first))
        XCTAssertFalse(turn("d", "ls:1", "Speaker 1", "mic").continues(first))
        XCTAssertTrue(turn("e", nil, "Speaker 1", "sys").continues(turn("f", nil, "Speaker 1", "sys")))
        XCTAssertFalse(turn("g", nil, "Speaker 1", "sys").continues(first))
        XCTAssertFalse(first.continues(turn("h", nil, "Speaker 1", "sys")))
    }

    private func word(_ start: Double, _ end: Double, _ text: String) -> ScarecrowLiveWord {
        ScarecrowLiveWord(start: start, end: end, text: text)
    }

    private func splitEntry(words: [ScarecrowLiveWord], elapsed: Double? = 10.0) -> ScarecrowLiveEntry {
        ScarecrowLiveEntry(
            entryID: "line_3",
            entryType: "transcript",
            source: "mic",
            elapsed: elapsed,
            text: words.map(\.text).joined(separator: " "),
            words: words
        )
    }

    func testSplitEntryWithWordsRendersSubTurns() {
        let entry = splitEntry(words: [
            word(0.1, 0.4, "Hello"),
            word(0.4, 0.8, "there"),
            word(0.8, 1.1, "general"),
            word(1.1, 1.5, "Kenobi")
        ])
        let turns = ScarecrowSpeakerTurn.turns(
            from: [entry],
            journalAssignments: [
                "line_3~1": (speakerID: "ls:1", name: "Alice"),
                "line_3~2": (speakerID: "ls:2", name: "Bob")
            ],
            splits: ["line_3": [2]]
        )

        XCTAssertEqual(turns.count, 2)
        XCTAssertEqual(turns.map(\.id), ["line_3~1", "line_3~2"])
        XCTAssertEqual(turns.map(\.parentEntryID), ["line_3", "line_3"])
        XCTAssertEqual(turns[0].text, "Hello there")
        XCTAssertEqual(turns[1].text, "general Kenobi")
        XCTAssertEqual(turns[0].elapsed, 10.1)
        XCTAssertEqual(turns[1].elapsed, 10.8)
        XCTAssertEqual(turns[0].speakerID, "ls:1")
        XCTAssertEqual(turns[0].speakerName, "Alice")
        XCTAssertTrue(turns[0].isHumanLabel)
        XCTAssertEqual(turns[1].speakerID, "ls:2")
        XCTAssertEqual(turns[1].speakerName, "Bob")
    }

    func testSplitEntryWithTwoBoundariesRendersThreeSubTurns() {
        let entry = splitEntry(words: [
            word(0.0, 0.5, "One"),
            word(0.5, 1.0, "two"),
            word(1.0, 1.5, "three"),
            word(1.5, 2.0, "four"),
            word(2.0, 2.5, "five")
        ])
        let turns = ScarecrowSpeakerTurn.turns(from: [entry], splits: ["line_3": [2, 4]])

        XCTAssertEqual(turns.map(\.id), ["line_3~1", "line_3~2", "line_3~3"])
        XCTAssertEqual(turns.map(\.text), ["One two", "three four", "five"])
        XCTAssertEqual(turns.map(\.elapsed), [10.0, 11.0, 12.0])
        XCTAssertEqual(turns.map(\.parentEntryID), ["line_3", "line_3", "line_3"])
    }

    func testSplitEntryFallsBackToParentSpeakerAndNilElapsed() {
        let entry = ScarecrowLiveEntry(
            entryID: "line_3",
            entryType: "transcript",
            source: "mic",
            elapsed: nil,
            text: "Alpha beta",
            words: [word(0.2, 0.6, "Alpha"), word(0.6, 1.0, "beta")],
            speaker: "SPEAKER_00"
        )
        let turns = ScarecrowSpeakerTurn.turns(
            from: [entry],
            speakers: ["SPEAKER_00": "Vendor"],
            splits: ["line_3": [1]]
        )

        XCTAssertEqual(turns.count, 2)
        XCTAssertNil(turns[0].elapsed)
        XCTAssertNil(turns[1].elapsed)
        XCTAssertEqual(turns[0].speakerID, "SPEAKER_00")
        XCTAssertEqual(turns[0].speakerName, "Vendor")
        XCTAssertEqual(turns[1].speakerID, "SPEAKER_00")
        XCTAssertEqual(turns[1].speakerName, "Vendor")
    }

    func testSplitWithoutWordsRendersWholeLine() {
        let entry = ScarecrowLiveEntry(
            entryID: "line_3",
            entryType: "transcript",
            source: "mic",
            elapsed: 4.0,
            text: "No word timings"
        )
        let turns = ScarecrowSpeakerTurn.turns(from: [entry], splits: ["line_3": [2]])

        XCTAssertEqual(turns.count, 1)
        XCTAssertEqual(turns[0].id, "line_3")
        XCTAssertNil(turns[0].parentEntryID)
        XCTAssertEqual(turns[0].text, "No word timings")
    }

    func testSplitOutOfRangeIndexRendersWholeLine() {
        let entry = splitEntry(words: [word(0.0, 0.5, "Two"), word(0.5, 1.0, "words")])
        let turns = ScarecrowSpeakerTurn.turns(from: [entry], splits: ["line_3": [2]])

        XCTAssertEqual(turns.count, 1)
        XCTAssertEqual(turns[0].id, "line_3")
        XCTAssertNil(turns[0].parentEntryID)
        XCTAssertEqual(turns[0].text, "Two words")
    }

    func testUnsplitOpEncodesEntryID() {
        let encoded = ScarecrowLiveSpeakerOp.unsplit(entryID: "line_3").encoded()
        XCTAssertEqual(encoded["op"] as? String, "unsplit")
        XCTAssertEqual(encoded["entry_id"] as? String, "line_3")
        XCTAssertNil(encoded["op_id"])
        XCTAssertNil(encoded["ts"])

        let stamped = ScarecrowLiveSpeakerOp.unsplit(entryID: "line_9", opID: "op-1", ts: 1.5).encoded()
        XCTAssertEqual(stamped["op_id"] as? String, "op-1")
        XCTAssertEqual(stamped["ts"] as? Double, 1.5)
        XCTAssertEqual(stamped["entry_id"] as? String, "line_9")
    }

    func testWordsDecodeLeniently() throws {
        let raw: [String: Any] = [
            "entry_id": "line_3",
            "is_deleted": false,
            "words": [[0.0, 0.5, "Hello"], [0.5, 1.0, "there"]]
        ]
        let entry = try ScarecrowLiveUpdate.decodeEntry(raw)
        XCTAssertEqual(entry.words, [word(0.0, 0.5, "Hello"), word(0.5, 1.0, "there")])
        XCTAssertNil(entry.text)

        let malformed: [String: Any] = [
            "entry_id": "line_4",
            "is_deleted": false,
            "words": [["not a word"]]
        ]
        XCTAssertNil(try ScarecrowLiveUpdate.decodeEntry(malformed).words)

        let absent: [String: Any] = ["entry_id": "line_5", "is_deleted": false]
        XCTAssertNil(try ScarecrowLiveUpdate.decodeEntry(absent).words)
    }

    func testSplitsDecodeLeniently() throws {
        let snapshot = try ScarecrowLiveSpeakers.decode([
            "speakers": [] as [[String: Any]],
            "assignments": ["line_3~1": "ls:1"],
            "splits": ["line_3": [2, 5]]
        ])
        XCTAssertEqual(snapshot.splits, ["line_3": [2, 5]])

        let withoutSplits = try ScarecrowLiveSpeakers.decode([
            "speakers": [] as [[String: Any]],
            "assignments": [:]
        ])
        XCTAssertEqual(withoutSplits.splits, [:])

        let malformed = try ScarecrowLiveSpeakers.decode([
            "speakers": [] as [[String: Any]],
            "assignments": [:],
            "splits": ["line_3": [2, "x"], "line_4": [1]]
        ])
        XCTAssertEqual(malformed.splits, ["line_4": [1]])
    }
}

@MainActor
final class ScarecrowSpeakerJoinLineTests: XCTestCase {
    func testJoinActionEmitsUnsplitForSubTurn() async {
        let turn = ScarecrowSpeakerTurn(
            id: "line_3~2",
            elapsed: 4.0,
            source: "mic",
            text: "second half",
            speakerID: "ls:2",
            speakerName: "Bob",
            parentEntryID: "line_3"
        )
        var receivedOps: [ScarecrowLiveSpeakerOp] = []
        var dismissed = false
        let viewModel = ScarecrowSpeakerPopoverViewModel(
            turn: turn,
            onOp: { receivedOps.append($0) },
            onDismiss: { dismissed = true })

        XCTAssertTrue(viewModel.canJoinWithLineAbove)
        await viewModel.joinWithLineAbove()

        XCTAssertEqual(receivedOps.count, 1)
        guard case let .unsplit(entryID, _, _) = receivedOps[0] else {
            return XCTFail("Expected .unsplit op")
        }
        XCTAssertEqual(entryID, "line_3")
        XCTAssertTrue(dismissed)
    }

    func testJoinIsHiddenForFirstSubTurnAndWholeLines() {
        let first = ScarecrowSpeakerTurn(
            id: "line_3~1",
            elapsed: 4.0,
            source: "mic",
            text: "first half",
            speakerID: "ls:1",
            speakerName: "Alice",
            parentEntryID: "line_3"
        )
        XCTAssertFalse(ScarecrowSpeakerPopoverViewModel(turn: first).canJoinWithLineAbove)

        let whole = ScarecrowSpeakerTurn(
            id: "line_3",
            elapsed: 4.0,
            source: "mic",
            text: "whole",
            speakerID: "ls:1",
            speakerName: "Alice"
        )
        XCTAssertFalse(ScarecrowSpeakerPopoverViewModel(turn: whole).canJoinWithLineAbove)
    }
}
