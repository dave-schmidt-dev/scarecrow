import Foundation
import XCTest
@testable import ScarecrowMac

final class ScarecrowSpeakerTurnOrderTests: XCTestCase {
    private func entry(_ id: String, _ elapsed: Double, source: String = "mic",
                       type: String = "transcript") -> ScarecrowLiveEntry {
        .init(entryID: id, entryType: type, source: source, elapsed: elapsed, text: id)
    }

    func testLateCrossSourceRowsLandAtTheirTimeAndSameSourceOrderStaysIntact() {
        let entries = [entry("mic-10", 10), entry("mic-18", 18),
                       entry("sys-4", 4, source: "sys"), entry("sys-14", 14, source: "sys")]
        let turns = ScarecrowSpeakerTurn.turns(from: entries)
        XCTAssertEqual(turns.map(\.id), ["sys-4", "mic-10", "sys-14", "mic-18"])
        for source in ["mic", "sys"] {
            XCTAssertEqual(turns.filter { $0.source == source }.map(\.id),
                           entries.filter { $0.source == source }.map(\.entryID))
        }
    }

    func testEqualElapsedKeepsParentArrivalThenSegmentIndex() {
        let parent = ScarecrowLiveEntry(
            entryID: "parent", entryType: "transcript", source: "mic", elapsed: 10,
            text: "One two", words: [.init(start: 0, end: 0, text: "One"),
                                     .init(start: 0, end: 1, text: "two")])
        let rows = ScarecrowSpeakerTurn.turns(
            from: [entry("first", 10, source: "sys"), parent, entry("last", 10, source: "sys"), entry("late", 4, source: "sys")],
            splits: ["parent": [1]])
        XCTAssertEqual(rows.map(\.id), ["late", "first", "parent~1", "parent~2", "last"])
    }

    @MainActor
    func testNoteArrivingBetweenLinesButTimedAfterBothDoesNotSplitTheirBlock() {
        let entries = [entry("first", 10), entry("note", 20, type: "annotation"), entry("second", 18)]
        let turns = ScarecrowSpeakerTurn.turns(from: entries)
        let breaks = ScarecrowSpeakerBlock.breaksBefore(in: entries)
        XCTAssertTrue(breaks.isEmpty)
        let items = ScarecrowMacContentView.captureTimelineItems(
            turns: turns, annotations: [.init(command: "note", text: "Synthetic note", elapsed: 20)],
            breaks: breaks)
        XCTAssertEqual(items.count, 2)
        guard case .block(let block) = items[0], case .annotation = items[1] else {
            return XCTFail("Both lines must precede the note in one block")
        }
        XCTAssertEqual(block.turns.map(\.id), ["first", "second"])
    }

    @MainActor
    func testSplitExpansionInterleavesOtherSourceAndNoteBeforeLaterSegment() {
        let parent = ScarecrowLiveEntry(
            entryID: "parent", entryType: "transcript", source: "mic", elapsed: 10,
            text: "One two", words: [.init(start: 0, end: 1, text: "One"),
                                     .init(start: 8, end: 9, text: "two")])
        let entries = [parent, entry("system", 14, source: "sys"), entry("note", 16, type: "annotation")]
        let splits = ["parent": [1]]
        let turns = ScarecrowSpeakerTurn.turns(from: entries, splits: splits)
        XCTAssertEqual(turns.map(\.elapsed), [10, 14, 18])
        XCTAssertEqual(ScarecrowSpeakerBlock.breaksBefore(in: entries, splits: splits), ["parent~2"])
        let items = ScarecrowMacContentView.captureTimelineItems(
            turns: turns, annotations: [.init(command: "note", text: "Synthetic note", elapsed: 16)],
            breaks: ScarecrowSpeakerBlock.breaksBefore(in: entries, splits: splits))
        XCTAssertEqual(items.map { item -> Double in
            switch item {
            case .block(let block): return block.first.elapsed ?? 0
            case .annotation(let note): return note.elapsed
            }
        }, [10, 14, 16, 18])
    }

    func testDividerInsideSplitBreaksTheLaterSegmentWithoutAnotherSource() {
        let parent = ScarecrowLiveEntry(
            entryID: "parent", entryType: "transcript", source: "mic", elapsed: 10,
            text: "One two", words: [.init(start: 0, end: 1, text: "One"),
                                     .init(start: 8, end: 9, text: "two")])
        let entries = [parent, entry("pause", 16, type: "pause")]
        let splits = ["parent": [1]]
        let breaks = ScarecrowSpeakerBlock.breaksBefore(in: entries, splits: splits)
        XCTAssertEqual(breaks, ["parent~2"])
        XCTAssertEqual(ScarecrowSpeakerBlock.group(
            ScarecrowSpeakerTurn.turns(from: entries, splits: splits), breaksBefore: breaks).count, 2)
    }
}
