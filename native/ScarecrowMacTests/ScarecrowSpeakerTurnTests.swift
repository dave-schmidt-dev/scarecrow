import Foundation
import XCTest
@testable import ScarecrowMac

final class ScarecrowSpeakerTurnTests: XCTestCase {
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

    func testFirstAppearanceDefaultsAreSpeaker1ThenSpeaker2() {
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
        XCTAssertEqual(turns[0].speakerName, "Speaker 1")
        XCTAssertEqual(turns[1].speakerName, "Speaker 2")
        XCTAssertEqual(turns[2].speakerName, "Speaker 1")

        // Inverted first appearance: sys first, mic second
        let turnsInverted = ScarecrowSpeakerTurn.turns(from: [entry2, entry1])
        XCTAssertEqual(turnsInverted[0].speakerName, "Speaker 1")
        XCTAssertEqual(turnsInverted[1].speakerName, "Speaker 2")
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
        XCTAssertEqual(turns[1].speakerName, "Speaker 1")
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
        XCTAssertEqual(turns[1].speakerName, "Speaker 1")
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
}
