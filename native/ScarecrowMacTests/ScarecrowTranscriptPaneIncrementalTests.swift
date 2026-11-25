import AppKit
import Foundation
import SwiftUI
import XCTest
@testable import ScarecrowMac

/// The pane's incremental paths give exactly what their full recomputes give.
@MainActor
final class ScarecrowTranscriptPaneIncrementalTests: XCTestCase {
    typealias Format = ScarecrowTranscriptFormat
    typealias Item = ScarecrowMacContentView.CaptureTimelineItem

    private func turn(_ index: Int, source: String, speaker: String, formatted: String? = nil,
                      parent: String? = nil) -> ScarecrowSpeakerTurn {
        .init(id: parent.map { "\($0)~\(index)" } ?? "line_\(index)", elapsed: Double(index), source: source,
              text: "words of line \(index)", speakerID: speaker, speakerName: "Speaker \(speaker)",
              parentEntryID: parent, formattedText: formatted)
    }

    /// The whole-transcript `display` the bounded lookup replaced.
    private func referenceDisplay(_ turns: [ScarecrowSpeakerTurn], cache: [String: Format.Window]) -> [ScarecrowSpeakerTurn] {
        guard !cache.isEmpty else { return turns }
        let positions = Dictionary(turns.enumerated().map { ($0.element.id, $0.offset) }, uniquingKeysWith: { first, _ in first })
        var textByID: [String: String] = [:]
        for window in cache.values {
            guard let first = window.members.first, let start = positions[first.entryID], start + window.members.count <= turns.count else { continue }
            let valid = window.members.enumerated().allSatisfy { index, member in
                let turn = turns[start + index]
                return turn.id == member.entryID && (turn.parentEntryID ?? turn.id) == member.parentID &&
                    (turn.source ?? "mic") == member.source && (turn.speakerID ?? "ls:\(turn.source ?? "mic")") == member.speakerID &&
                    turn.text == member.raw && Format.validates(raw: turn.text, formatted: window.texts[index])
            }
            if valid { for (index, member) in window.members.enumerated() { textByID[member.entryID] = window.texts[index] } }
        }
        return turns.map { turn in
            ScarecrowSpeakerTurn(id: turn.id, elapsed: turn.elapsed, source: turn.source, text: turn.text,
                speakerID: turn.speakerID, speakerName: turn.speakerName, isHumanLabel: turn.isHumanLabel,
                parentEntryID: turn.parentEntryID, formattedText: textByID[turn.id], colorIndex: turn.colorIndex)
        }
    }

    func testBoundedDisplayEqualsTheWholeTranscriptPass() {
        var rng = Rng(state: 7)
        for round in 0..<60 {
            let count = 1 + rng.next(300)
            let turns = (0..<count).map { index in
                turn(index, source: rng.chance(30) ? "sys" : "mic", speaker: "ls:\(1 + rng.next(3))",
                     formatted: rng.chance(3) ? "Stale." : nil)
            }
            var cache: [String: Format.Window] = [:]
            for window in 0..<rng.next(40) {
                let length = 1 + rng.next(4)
                // Most windows cover recent lines; some are stale or name lines that are gone.
                let start = rng.chance(80) ? max(0, count - 1 - rng.next(40)) : rng.next(count + 20)
                let members = (start..<(start + length)).map { index -> Format.Member in
                    let shown = index < count ? turns[index] : turn(index, source: "mic", speaker: "ls:1")
                    let edited = rng.chance(5)
                    return Format.Member(entryID: shown.id, parentID: shown.parentEntryID ?? shown.id,
                                         source: shown.source ?? "mic", speakerID: edited ? "ls:9" : shown.speakerID ?? "",
                                         raw: shown.text)
                }
                let texts = members.map { rng.chance(5) ? "different words" : "Words of line \($0.raw.split(separator: " ").last!)." }
                let id = String(repeating: String(window % 10), count: 63) + String(round % 10)
                cache[id] = Format.Window(id: id, members: members, texts: texts)
            }
            XCTAssertEqual(Format.display(turns, cache: cache), referenceDisplay(turns, cache: cache), "round \(round)")
        }
    }

    /// Production-shaped input: annotation rows and run breaks among the lines.
    private func items(_ turns: [ScarecrowSpeakerTurn], _ annotations: [ScarecrowMacSavedAnnotation],
                       breaks: Set<String>) -> [Item] {
        ScarecrowMacContentView.captureTimelineItems(turns: turns, annotations: annotations, breaks: breaks)
    }

    func testHeldAppendPathEqualsTheFullReconcile() {
        var rng = Rng(state: 11)
        for round in 0..<20 {
            var turns: [ScarecrowSpeakerTurn] = []
            var annotations: [ScarecrowMacSavedAnnotation] = []
            var breaks = Set<String>()
            var next = 0
            func appendLine() {
                turns.append(turn(next, source: rng.chance(30) ? "sys" : "mic", speaker: "ls:\(1 + rng.next(3))"))
                if rng.chance(15) { breaks.insert(turns[turns.count - 1].id) }
                if rng.chance(8) {
                    let id = UUID(uuidString: String(format: "00000000-0000-0000-0000-%012d", annotations.count + 1000 * round))!
                    annotations.append(.init(id: id, command: "note", text: "Note \(next)", elapsed: Double(next) + 0.5))
                }
                next += 1
            }
            for _ in 0..<(5 + rng.next(30)) { appendLine() }
            var fast = ScarecrowHeldTranscriptTimeline().updating(items(turns, annotations, breaks: breaks),
                                                                  session: "s", following: true)
            var full = fast
            full.appendFastPath = false
            var appendOnlyHeld = 0
            for step in 0..<80 {
                let roll = rng.next(100)
                var appendOnly = false
                if roll < 60 {
                    for _ in 0...rng.next(3) { appendLine() }
                    appendOnly = true
                } else if roll < 70, !turns.isEmpty {
                    let index = rng.next(turns.count)
                    let old = turns[index]
                    turns[index] = .init(id: old.id, elapsed: old.elapsed, source: old.source, text: old.text,
                                         speakerID: "ls:7", speakerName: "Renamed", parentEntryID: old.parentEntryID)
                } else if roll < 76, turns.count > 1 {
                    turns.remove(at: rng.next(turns.count))
                } else if roll < 82, !turns.isEmpty {
                    // A late line lands before the newest ones.
                    let late = turn(next, source: "sys", speaker: "ls:2")
                    turns.insert(late, at: max(0, turns.count - 1 - rng.next(3)))
                    next += 1
                } else if roll < 88, let index = turns.indices.randomElement(using: &rng), turns[index].parentEntryID == nil {
                    let parent = turns[index]
                    turns.replaceSubrange(index...index, with: [
                        turn(1, source: parent.source ?? "mic", speaker: "ls:1", parent: parent.id),
                        turn(2, source: parent.source ?? "mic", speaker: "ls:2", parent: parent.id)])
                }
                let following = rng.chance(10)
                let incoming = items(turns, annotations, breaks: breaks)
                let before = fast.fastAppends
                fast = fast.updating(incoming, session: "s", following: following)
                full = full.updating(incoming, session: "s", following: following)
                XCTAssertEqual(fast.items, full.items, "round \(round) step \(step)")
                XCTAssertEqual(fast.queuedCount, full.queuedCount, "round \(round) step \(step)")
                if appendOnly, !following, fast.queuedCount == 0, fast.fastAppends > before { appendOnlyHeld += 1 }
            }
            XCTAssertEqual(full.fastAppends, 0)
            XCTAssertGreaterThan(appendOnlyHeld, 10, "round \(round): held appends take the append path")
        }
    }

    func testMountedTranscriptRowsKeepDistinctUtterancesInIntentionalSpeakerGroups() async throws {
        let turns = [
            ScarecrowSpeakerTurn(id: "synthetic-a", elapsed: 1, source: "mic",
                                 text: "First synthetic utterance.", speakerID: "speaker-a", speakerName: "Speaker A"),
            ScarecrowSpeakerTurn(id: "synthetic-b", elapsed: 2, source: "mic",
                                 text: "Second synthetic utterance.", speakerID: "speaker-a", speakerName: "Speaker A"),
            ScarecrowSpeakerTurn(id: "synthetic-c", elapsed: 3, source: "mic",
                                 text: "Third synthetic utterance.", speakerID: "speaker-a", speakerName: "Speaker A"),
            ScarecrowSpeakerTurn(id: "synthetic-d", elapsed: 4, source: "mic",
                                 text: "Fourth synthetic utterance.", speakerID: "speaker-b", speakerName: "Speaker B"),
        ]
        let items = ScarecrowMacContentView.captureTimelineItems(turns: turns, annotations: [])
        XCTAssertEqual(items.count, 2, "Consecutive same-speaker turns share one paragraph; a speaker change starts another")
        let blocks = items.compactMap { item -> ScarecrowSpeakerBlock? in
            guard case .block(let block) = item else { return nil }
            return block
        }
        guard blocks.count == 2 else { return }
        XCTAssertEqual(blocks.map { $0.turns.map(\.id) }, [["synthetic-a", "synthetic-b", "synthetic-c"], ["synthetic-d"]])

        let host = NSHostingView(rootView: VStack(alignment: .leading) {
            ForEach(items) { item in
                if case .block(let block) = item {
                    ScarecrowSpeakerBlockRow(block: block, otherSpeakers: [], lastHumanOpID: nil,
                                             newSpeakerID: nil, onSpeakerOp: nil)
                }
            }
        })
        host.frame = NSRect(x: 0, y: 0, width: 720, height: 280)
        let window = NSWindow(contentRect: host.frame, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        defer { window.contentView = nil; window.close() }

        for _ in 0..<12 {
            await Task.yield()
            layout(host)
        }
        let displayedText = try ScarecrowRenderedText.read(
            host, customWords: turns.flatMap { $0.text.split(separator: " ").map(String.init) })
        for utterance in turns.map(\.text) {
            XCTAssertTrue(displayedText.localizedCaseInsensitiveContains(utterance),
                          "The mounted transcript rows must render: \(utterance); rendered text: \(displayedText)")
        }
        XCTAssertTrue(displayedText.localizedCaseInsensitiveContains(blocks[0].text),
                      "The grouped speaker paragraph must retain each distinct utterance")
        XCTAssertTrue(displayedText.localizedCaseInsensitiveContains(blocks[1].text),
                      "The next speaker must remain visible in a separate paragraph")
    }

    private func layout(_ host: NSView) {
        host.layoutSubtreeIfNeeded()
        _ = RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.005))
    }
}

/// A seeded generator, so every failure replays.
private struct Rng: RandomNumberGenerator {
    var state: UInt64
    mutating func next() -> UInt64 {
        state = state &* 6364136223846793005 &+ 1442695040888963407
        return state
    }
    mutating func next(_ bound: Int) -> Int { Int((next() >> 33) % UInt64(bound)) }
    mutating func chance(_ percent: Int) -> Bool { next(100) < percent }
}
