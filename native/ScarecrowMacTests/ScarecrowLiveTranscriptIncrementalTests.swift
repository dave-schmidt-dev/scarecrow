import Foundation
import XCTest
@testable import ScarecrowMac

/// Deterministic generator so a failure replays exactly.
private struct SeededGenerator: RandomNumberGenerator {
    var state: UInt64
    mutating func next() -> UInt64 {
        state &+= 0x9E37_79B9_7F4A_7C15
        var z = state
        z = (z ^ (z >> 30)) &* 0xBF58_476D_1CE4_E5B9
        z = (z ^ (z >> 27)) &* 0x94D0_49BB_1331_11EB
        return z ^ (z >> 31)
    }
}

/// The mirror storage before it kept its order incrementally, frozen as the reference.
private struct ReferenceMirror {
    var entries: [String: ScarecrowLiveEntry] = [:]
    var order: [String] = []
    var orderedEntries: [ScarecrowLiveEntry] { order.compactMap { entries[$0] } }

    mutating func replace(_ document: [ScarecrowLiveEntry]) {
        entries = Dictionary(document.map { ($0.entryID, $0) }, uniquingKeysWith: { $1 })
        order = []
        for entry in document where !order.contains(entry.entryID) { order.append(entry.entryID) }
    }

    mutating func apply(changed: [ScarecrowLiveEntry], removed: [String]) {
        for entry in changed {
            if entries[entry.entryID] == nil { order.append(entry.entryID) }
            entries[entry.entryID] = entry
        }
        for id in removed { entries[id] = nil }
        order.removeAll { entries[$0] == nil }
    }
}

/// The capture timeline grouping before runs were built in place, frozen as the reference.
private enum ReferenceTimeline {
    enum Item: Equatable {
        case block([ScarecrowSpeakerTurn])
        case annotation(ScarecrowMacSavedAnnotation)
    }

    static func items(
        turns: [ScarecrowSpeakerTurn], annotations: [ScarecrowMacSavedAnnotation], breaks: Set<String>
    ) -> [Item] {
        let sortedAnnotations = annotations.enumerated().sorted { first, second in
            if first.element.elapsed != second.element.elapsed {
                return first.element.elapsed < second.element.elapsed
            }
            return first.offset < second.offset
        }.map(\.element)
        var items: [Item] = []
        var annIndex = 0
        for turn in turns {
            let turnElapsed = turn.elapsed ?? 0
            while annIndex < sortedAnnotations.count && sortedAnnotations[annIndex].elapsed < turnElapsed {
                items.append(.annotation(sortedAnnotations[annIndex]))
                annIndex += 1
            }
            if case .block(let last) = items.last, !breaks.contains(turn.id),
               let previous = last.last, turn.continues(previous) {
                items[items.count - 1] = .block(last + [turn])
            } else {
                items.append(.block([turn]))
            }
        }
        while annIndex < sortedAnnotations.count {
            items.append(.annotation(sortedAnnotations[annIndex]))
            annIndex += 1
        }
        return items
    }

    static func flatten(_ items: [ScarecrowMacContentView.CaptureTimelineItem]) -> [Item] {
        items.map { item in
            switch item {
            case .block(let block): return .block(block.turns)
            case .annotation(let annotation): return .annotation(annotation)
            }
        }
    }
}

private final class IncrementalTestBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {}
    func sendDocumentCommand(
        name: String, payload: [String: Any], requestID: String
    ) async throws -> ScarecrowRecordingDocumentResponse {
        ScarecrowRecordingDocumentResponse(
            requestID: requestID, command: name, ok: false, state: "recording",
            payloadData: Data("{}".utf8), errorCode: "invalid_command", error: "unused")
    }
}

/// Synthetic live stream: appends, in-place refreshes, removals, dividers, splits and resyncs.
private struct LiveStream {
    static let recordingID = "rec-incremental"
    var random: SeededGenerator
    var seq = 0
    var digest: String?
    var next = 0
    var live: [String] = []
    var clock = 0.0

    init(seed: UInt64) { random = SeededGenerator(state: seed) }

    mutating func entry(_ id: String) -> ScarecrowLiveEntry {
        clock += Double.random(in: 0.2...2.0, using: &random)
        let roll = Int.random(in: 0..<100, using: &random)
        let type: String? = roll < 4 ? "pause" : roll < 7 ? "annotation" : roll < 9 ? nil : "transcript"
        // Late arrivals exercise the elapsed sort; a few lines carry no time at all.
        let elapsed: Double? = roll == 50 ? nil : clock - (roll < 15 ? Double(roll) : 0)
        let words = (0..<Int.random(in: 1...4, using: &random)).map { index in
            ScarecrowLiveWord(start: Double(index), end: Double(index) + 0.5, text: "w\(index)\(id)")
        }
        let speaker: String? = roll % 3 == 0 ? nil : "s\(roll % 4)"
        return ScarecrowLiveEntry(
            entryID: id, entryType: type, source: roll % 5 == 0 ? "sys" : "mic", elapsed: elapsed,
            text: words.map(\.text).joined(separator: " "), words: words, speaker: speaker,
            isDeleted: roll == 99)
    }

    /// One accepted delta and the changes the reference applies for it.
    mutating func delta() -> (ScarecrowLiveUpdate, [ScarecrowLiveEntry], [String]) {
        var changed: [ScarecrowLiveEntry] = []
        var removed: [String] = []
        let roll = Int.random(in: 0..<100, using: &random)
        if roll < 70 || live.isEmpty {
            let id = "line_\(next)"
            next += 1
            live.append(id)
            changed.append(entry(id))
        } else if roll < 92 {
            // Refresh, sometimes twice in one delta.
            let id = live.randomElement(using: &random)!
            changed.append(entry(id))
            if roll % 4 == 0 { changed.append(entry(id)) }
        } else {
            for _ in 0..<Int.random(in: 1...3, using: &random) {
                guard let id = live.randomElement(using: &random) else { break }
                live.removeAll { $0 == id }
                removed.append(id)
            }
            removed.append("never-seen")
        }
        seq += 1
        let projection = "d\(seq)"
        let update = ScarecrowLiveUpdate(
            kind: .delta, recordingID: Self.recordingID, address: Self.recordingID, seq: seq, generation: 0,
            count: seq, prefixDigest: "p\(seq)", baseCount: seq - 1, basePrefixDigest: "p\(seq - 1)",
            status: "accepted", suppressedCount: 0,
            delta: ScarecrowLiveDelta(baseProjectionDigest: digest, projectionDigest: projection,
                                      changed: changed, removed: removed, truncated: false),
            reason: nil, projectionDigest: nil)
        digest = projection
        return (update, changed, removed)
    }

    /// A resync baseline and the full document (with one repeated id) it names.
    mutating func resync() -> (ScarecrowLiveUpdate, [ScarecrowLiveEntry]) {
        seq += 1
        let projection = "doc\(seq)"
        var document = live.map { entry($0) }
        if let repeated = live.first { document.append(entry(repeated)) }
        let update = ScarecrowLiveUpdate(
            kind: .resync, recordingID: Self.recordingID, address: Self.recordingID, seq: seq, generation: 0,
            count: seq, prefixDigest: "p\(seq)", baseCount: nil, basePrefixDigest: nil, status: nil,
            suppressedCount: 0, delta: nil, reason: "requested", projectionDigest: projection)
        digest = projection
        return (update, document)
    }
}

@MainActor
final class ScarecrowLiveTranscriptIncrementalTests: XCTestCase {
    func testMirrorMatchesFrozenReferenceOverLongRandomStream() {
        var stream = LiveStream(seed: 7)
        var mirror = ScarecrowLiveMirror(recordingID: LiveStream.recordingID, address: LiveStream.recordingID)
        var reference = ReferenceMirror()
        for step in 0..<3_000 {
            if step % 700 == 699 {
                let (update, document) = stream.resync()
                // A document read that lands before its resync event is held, then adopted.
                mirror.markReconnected()
                XCTAssertFalse(mirror.adoptDocument(entries: document, projectionDigest: update.projectionDigest!))
                XCTAssertEqual(mirror.apply(update), .applied)
                reference.replace(document)
            } else {
                let (update, changed, removed) = stream.delta()
                XCTAssertEqual(mirror.apply(update), .applied)
                reference.apply(changed: changed, removed: removed)
                XCTAssertEqual(mirror.apply(update), .duplicate)
            }
            XCTAssertEqual(mirror.orderedEntries, reference.orderedEntries, "step \(step)")
            XCTAssertEqual(mirror.entries, reference.entries, "step \(step)")
        }
        XCTAssertGreaterThan(mirror.orderedEntries.count, 1_500)
    }

    func testTimelineAndGroupingMatchFrozenReferenceOnLongTranscript() {
        var stream = LiveStream(seed: 11)
        var random = SeededGenerator(state: 5)
        var mirror = ScarecrowLiveMirror(recordingID: LiveStream.recordingID, address: LiveStream.recordingID)
        // Deltas also update and remove, so grow until the transcript itself is long.
        while mirror.orderedEntries.count < 2_400 { _ = mirror.apply(stream.delta().0) }
        let entries = mirror.orderedEntries
        let ids = entries.map(\.entryID)
        let splits = Dictionary(uniqueKeysWithValues: ids.filter { _ in Int.random(in: 0..<20, using: &random) == 0 }
            .map { ($0, [1]) })
        let excluded = Set(ids.filter { _ in Int.random(in: 0..<40, using: &random) == 0 })
        let assignments = Dictionary(uniqueKeysWithValues: ids.filter { _ in Bool.random(using: &random) }
            .map { ($0, (speakerID: "ls:\($0.count % 3)", name: "Synthetic \($0.count % 3)")) })
        let annotations = (0..<60).map { index in
            ScarecrowMacSavedAnnotation(command: "note", text: "Synthetic \(index)",
                                        elapsed: Double.random(in: 0...stream.clock, using: &random))
        }

        let (turns, breaks) = ScarecrowSpeakerTurn.timeline(
            from: entries, journalAssignments: assignments, splits: splits, excluded: excluded)
        XCTAssertEqual(turns, ScarecrowSpeakerTurn.turns(
            from: entries, journalAssignments: assignments, splits: splits, excluded: excluded))
        XCTAssertEqual(breaks, ScarecrowSpeakerBlock.breaksBefore(in: entries, excluded: excluded, splits: splits))
        XCTAssertGreaterThan(turns.count, 2_000)
        XCTAssertFalse(breaks.isEmpty)

        let items = ScarecrowMacContentView.captureTimelineItems(
            turns: turns, annotations: annotations, breaks: breaks)
        XCTAssertEqual(ReferenceTimeline.flatten(items),
                       ReferenceTimeline.items(turns: turns, annotations: annotations, breaks: breaks))
        XCTAssertEqual(ScarecrowSpeakerBlock.group(turns, breaksBefore: breaks).map(\.turns),
                       ReferenceTimeline.items(turns: turns, annotations: [], breaks: breaks).map { item in
                           guard case .block(let turns) = item else { return [] }
                           return turns
                       })
    }

    /// Every view read shares one build per input change, and that build equals a full rebuild.
    func testCaptureTranscriptBuildsOncePerChangeAndMatchesFullRebuild() {
        let model = ScarecrowLocalRecorderViewModel(
            bridge: IncrementalTestBridge(), microphonePermission: CaptureFakePermission())
        model.runtimeState = .recording
        model.annotationSessionID = LiveStream.recordingID
        var stream = LiveStream(seed: 13)

        func fullRebuild() -> [ScarecrowSpeakerTurn]? {
            guard let mirror = model.captureLiveMirror else { return nil }
            let raw = ScarecrowSpeakerTurn.turns(
                from: mirror.orderedEntries, journalAssignments: model.liveSpeakerTurnMap,
                splits: model.liveSpeakerSplits, colorIndexes: model.liveSpeakerColorIndexes,
                excluded: model.liveExcludedEntries)
            guard model.transcriptFormatSession == model.annotationSessionID else { return raw }
            return ScarecrowTranscriptFormat.display(raw, cache: model.transcriptFormatCache)
        }
        var revision = model.captureTimelineRevision
        func assertOneBuild(_ label: String, file: StaticString = #filePath, line: UInt = #line) {
            // Every input that rebuilds the turns also moves the pane's key.
            XCTAssertGreaterThan(model.captureTimelineRevision, revision, label, file: file, line: line)
            revision = model.captureTimelineRevision
            let before = model.captureTranscriptBuildCount
            let expected = fullRebuild()
            for _ in 0..<4 { XCTAssertEqual(model.captureSpeakerTurns, expected, label, file: file, line: line) }
            let entries = model.captureLiveMirror?.orderedEntries ?? []
            XCTAssertEqual(model.captureSpeakerBreaks, ScarecrowSpeakerBlock.breaksBefore(
                in: entries, excluded: model.liveExcludedEntries, splits: model.liveSpeakerSplits),
                label, file: file, line: line)
            XCTAssertEqual(model.captureTranscriptBuildCount, before + 1, label, file: file, line: line)
        }

        for step in 0..<2_400 {
            model.applyLive(stream.delta().0)
            if step % 200 == 0 { assertOneBuild("delta \(step)") }
        }
        assertOneBuild("after the stream")
        let mirrors = model.liveMirrorsRevision
        let update = stream.delta().0
        model.applyLive(update)
        XCTAssertEqual(model.liveMirrorsRevision, mirrors + 1)
        assertOneBuild("mirror write")
        // A replayed event changes nothing: no follow-scroll trigger, no rebuild, same pane key.
        let builds = model.captureTranscriptBuildCount
        model.applyLive(update)
        _ = model.captureSpeakerTurns
        XCTAssertEqual(model.liveMirrorsRevision, mirrors + 1)
        XCTAssertEqual(model.captureTranscriptBuildCount, builds)
        XCTAssertEqual(model.captureTimelineRevision, revision)
        // An unrelated published change leaves the pane key alone.
        model.liveNotice = "Synthetic notice"
        XCTAssertEqual(model.captureTimelineRevision, revision)
        // A saved annotation moves the key without rebuilding the turns.
        let turnsBefore = model.captureSpeakerTurns
        model.savedAnnotations.append(ScarecrowMacSavedAnnotation(command: "note", text: "Synthetic", elapsed: 1))
        XCTAssertEqual(model.captureTimelineRevision, revision + 1)
        XCTAssertEqual(model.captureSpeakerTurns, turnsBefore)
        XCTAssertEqual(model.captureTranscriptBuildCount, builds)
        revision = model.captureTimelineRevision

        let ids = stream.live
        model.applyLiveSpeakers(ScarecrowLiveSpeakers(
            sessionID: LiveStream.recordingID,
            speakers: [ScarecrowLiveSpeaker(id: "ls:1", name: "Synthetic one", isHuman: true, colorIndex: 2)],
            assignments: [ids[3]: "ls:1"], splits: [ids[4]: [1]], excluded: [ids[5]]))
        assertOneBuild("speaker snapshot")

        let turn = model.captureSpeakerTurns!.first { $0.source == "mic" && $0.parentEntryID == nil }!
        model.transcriptFormatSession = LiveStream.recordingID
        assertOneBuild("punctuation session")
        model.transcriptFormatCache = ["w": .init(
            id: "w", members: [.init(entryID: turn.id, parentID: turn.id, source: "mic",
                                     speakerID: turn.speakerID ?? "ls:mic", raw: turn.text)],
            texts: [turn.text + "."])]
        assertOneBuild("punctuation cache")
        XCTAssertEqual(model.captureSpeakerTurns?.first { $0.id == turn.id }?.formattedText, turn.text + ".")

        model.runtimeState = .processing
        assertOneBuild("runtime state")
        model.annotationSessionID = "another-session"
        assertOneBuild("session id")
        XCTAssertNil(model.captureSpeakerTurns)
    }
}
