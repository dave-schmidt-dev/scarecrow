import AppKit
import Foundation
import SwiftUI
import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowTranscriptFormattingTests: XCTestCase {
    private func turn(_ id: String, text: String = "hello world", parent: String? = nil, speaker: String = "ls:1") -> ScarecrowSpeakerTurn {
        .init(id: id, elapsed: 0, source: "mic", text: text, speakerID: speaker, speakerName: "Speaker 3", parentEntryID: parent,
              colorIndex: 4)
    }
    private func payload(_ turns: [ScarecrowSpeakerTurn], texts: [String], sequence: Int = 1, snapshot: Bool = false, id: String = String(repeating: "a", count: 64)) -> [String: Any] {
        ["session_id": "session", "sequence": sequence, "snapshot": snapshot, "removed": [] as [String], "warnings": [] as [String],
         "windows": [["window_id": id, "texts": texts, "members": turns.map { turn in
             ["entry_id": turn.id, "parent_id": turn.parentEntryID ?? turn.id, "source": turn.source ?? "mic",
              "speaker_id": turn.speakerID ?? "ls:mic", "raw": turn.text]
         }]]]
    }
    private func model() -> ScarecrowLocalRecorderViewModel {
        let model = ScarecrowLocalRecorderViewModel(bridge: CaptureFakeBridge(), microphonePermission: CaptureFakePermission())
        model.connectionState = .connected
        model.runtimeState = .recording
        model.annotationSessionID = "session"
        return model
    }

    func testIndependentLexicalValidatorPreservesNumericAndInternalBoundaries() {
        for pair in [("were", "we're"), ("well", "we'll"), ("35", "3.5"), ("resign", "re-sign"),
                     (".5", "5"), (".5", "..5"), ("..5", ".5"), (".5", "\"\u{0301}.5"), ("3", "3.\u{0301}"), ("-3", "3"), ("35%", "35"), ("1,000", "1000"), ("students'", "students"), ("ß", "SS"), ("ς", "Σ"), ("İ", "i"), ("é", "e\u{0301}")] {
            XCTAssertFalse(ScarecrowTranscriptFormat.validates(raw: pair.0, formatted: pair.1), "\(pair)")
        }
        XCTAssertTrue(ScarecrowTranscriptFormat.validates(raw: "um i i don't know .5 -3 35% 1,000", formatted: "Um, I I don't know .5 -3 35% 1,000."))
        XCTAssertTrue(ScarecrowTranscriptFormat.validates(raw: "hello world", formatted: "\"Hello world.\""))
        XCTAssertTrue(ScarecrowTranscriptFormat.validates(raw: "ß ς İ é", formatted: "ß, ς İ é."))
    }

    func testMixedInvalidSnapshotRejectsAtomicallyAndRetainsLastGoodSessionCache() throws {
        let value = model()
        let first = turn("a", text: "hello")
        value.applyTranscriptFormat(try ScarecrowTranscriptFormat.decode(payload([first], texts: ["Hello."], snapshot: true)))
        let good = value.transcriptFormatCache
        var mixed = payload([first], texts: ["Hello."], sequence: 2, snapshot: true)
        let invalid = payload([turn("b", text: "ß")], texts: ["SS."], id: String(repeating: "b", count: 64))
        mixed["windows"] = (mixed["windows"] as! [[String: Any]]) + (invalid["windows"] as! [[String: Any]])
        XCTAssertThrowsError(try ScarecrowTranscriptFormat.decode(mixed))
        XCTAssertEqual(value.transcriptFormatCache, good)
        XCTAssertEqual(value.transcriptFormatSequence, 1)
        var wrongSession = payload([first], texts: ["Hello!"], sequence: 3, snapshot: true)
        wrongSession["session_id"] = "other"
        value.applyTranscriptFormat(try ScarecrowTranscriptFormat.decode(wrongSession))
        XCTAssertEqual(value.transcriptFormatCache, good)
    }

    func testOneEntryMultiEntryAndSameSpeakerSplitDisplayKeepRawEditIdentity() throws {
        for turns in [[turn("a")], [turn("a", text: "hello"), turn("b", text: "world")],
                      [turn("a~1", text: "hello", parent: "a"), turn("a~2", text: "world", parent: "a")]] {
            let texts = turns.count == 1 ? ["Hello world."] : ["Hello", "world."]
            let model = model()
            let event = try ScarecrowTranscriptFormat.decode(payload(turns, texts: texts))
            model.applyTranscriptFormat(event)
            let displayed = ScarecrowTranscriptFormat.display(turns, cache: model.transcriptFormatCache)
            XCTAssertEqual(displayed.map(\.displayText), texts)
            XCTAssertEqual(displayed.map(\.text), turns.map(\.text))
            XCTAssertEqual(displayed.map(\.id), turns.map(\.id))
            XCTAssertEqual(displayed.map(\.parentEntryID), turns.map(\.parentEntryID))
            XCTAssertEqual(displayed.map(\.colorIndex), turns.map(\.colorIndex)) // The snapshot badge color survives.
            XCTAssertEqual(model.transcriptAppendRevision, 0) // Formatting never asks follow to advance.
            XCTAssertEqual(ScarecrowSpeakerBlock(displayed[0]).text, texts[0])
        }
    }

    func testStaleRawSpeakerMembershipAndDeletedMemberFallBackAtomically() throws {
        let original = [turn("a", text: "hello"), turn("b", text: "world")]
        let decoded = try ScarecrowTranscriptFormat.decode(payload(original, texts: ["Hello", "world."]))
        let cache = Dictionary(uniqueKeysWithValues: decoded.windows.map { ($0.id, $0) })
        for changed in [[turn("a", text: "edited"), original[1]], [turn("a", text: "hello", speaker: "ls:2"), original[1]],
                        [original[0]], [turn("a~1", text: "hello", parent: "a"), original[1]], Array(original.reversed())] {
            let displayed = ScarecrowTranscriptFormat.display(changed, cache: cache)
            XCTAssertEqual(displayed.map(\.displayText), changed.map(\.text))
            XCTAssertTrue(displayed.allSatisfy { $0.formattedText == nil })
            XCTAssertEqual(displayed, changed) // An unformatted turn comes back unchanged, every field.
        }
    }

    func testGapRetainsGoodCacheAndSnapshotRecoversWithoutSequenceStorm() throws {
        let model = model(), turns = [turn("a")]
        model.applyTranscriptFormat(try .decode(payload(turns, texts: ["Hello world."])))
        let good = model.transcriptFormatCache
        let skipped = try ScarecrowTranscriptFormat.decode(payload([turn("b")], texts: ["Hello world."], sequence: 3, id: String(repeating: "b", count: 64)))
        for _ in 0..<20 { model.applyTranscriptFormat(skipped) }
        XCTAssertEqual(model.transcriptFormatCache, good)
        XCTAssertEqual(model.transcriptFormatSequence, 1)
        XCTAssertTrue(model.transcriptFormatHasGap)
        XCTAssertEqual(model.transcriptFormatRecoveryAttempts, 1)
        model.applyTranscriptFormat(try .decode(payload(turns, texts: ["Hello world."], sequence: 3, snapshot: true)))
        XCTAssertFalse(model.transcriptFormatHasGap)
        XCTAssertEqual(model.transcriptFormatSequence, 3)
        XCTAssertNil(model.transcriptFormatRecoveryTask)
        XCTAssertEqual(model.transcriptFormatRecoveryAttempts, 0)
        model.applyTranscriptFormat(skipped) // Same sequence delta is a duplicate.
        XCTAssertEqual(model.transcriptFormatCache, good)
    }

    func testDisconnectAndNewSessionCancelFiniteRecovery() throws {
        let model = model()
        model.applyTranscriptFormat(try .decode(payload([turn("a")], texts: ["Hello world."], sequence: 2)))
        XCTAssertNotNil(model.transcriptFormatRecoveryTask)
        model.connectionState = .disconnected
        XCTAssertNil(model.transcriptFormatRecoveryTask)
        XCTAssertEqual(model.transcriptFormatRecoveryAttempts, 0)
        model.connectionState = .connected
        model.annotationSessionID = "new-session"
        model.resetTranscriptFormat()
        model.applyTranscriptFormat(try .decode(payload([turn("a")], texts: ["Hello world."], snapshot: true)))
        XCTAssertTrue(model.transcriptFormatCache.isEmpty)
        XCTAssertNil(model.transcriptFormatSession)
    }

    func testExhaustedRecoveryStopsClaimingToRefreshAndLateSnapshotStillRecovers() async throws {
        let model = model(), turns = [turn("a")]
        model.applyTranscriptFormat(try .decode(payload(turns, texts: ["Hello world."], sequence: 2)))
        XCTAssertTrue(model.transcriptFormatWarning?.contains("refreshing") == true)
        let deadline = Date().addingTimeInterval(5)
        while model.transcriptFormatRecoveryTask != nil, Date() < deadline {
            try await Task.sleep(for: .milliseconds(20))
        }
        XCTAssertEqual(model.transcriptFormatRecoveryAttempts, 3)
        XCTAssertNil(model.transcriptFormatRecoveryTask)
        XCTAssertTrue(model.transcriptFormatHasGap, "Missing deltas must remain unsafe to apply")
        XCTAssertTrue(model.transcriptFormatWarning?.contains("unavailable") == true)
        model.applyTranscriptFormat(try .decode(payload(turns, texts: ["Hello world."], sequence: 2, snapshot: true)))
        XCTAssertNil(model.transcriptFormatWarning)
        XCTAssertFalse(model.transcriptFormatHasGap)
        XCTAssertEqual(model.transcriptFormatRecoveryAttempts, 0)
    }

    func testSuccessiveDeltasBoundWholeRawMemberCacheAndRetainGoodStateOnCapacity() throws {
        let model = model()
        let raw = String(repeating: "word ", count: 140) // Distinct raw and formatted strings both consume capacity.
        var rejected = false
        for n in 1...128 {
            let id = String(format: "%064x", n)
            let incoming = try ScarecrowTranscriptFormat.decode(payload([turn("entry-\(n)", text: raw)], texts: [raw.trimmingCharacters(in: .whitespaces) + "."], sequence: n, id: id))
            let before = model.transcriptFormatCache
            model.applyTranscriptFormat(incoming)
            if model.transcriptFormatSequence != n {
                XCTAssertEqual(model.transcriptFormatCache, before)
                XCTAssertEqual(model.transcriptFormatWarnings, ["transcript_format_unavailable"])
                rejected = true
                break
            }
        }
        XCTAssertTrue(rejected)
        XCTAssertLessThan(model.transcriptFormatCache.count, 128)
        model.resetTranscriptFormat()
    }

    func testHeadlessRowRendersFormattedTextWhileOriginalTextRemainsEditable() throws {
        let raw = turn("a", text: "hello world")
        let formatted = ScarecrowSpeakerTurn(id: raw.id, elapsed: raw.elapsed, source: raw.source, text: raw.text,
            speakerID: raw.speakerID, speakerName: raw.speakerName, formattedText: "HELLO WORLD.")
        func bitmap(_ turn: ScarecrowSpeakerTurn) throws -> Data {
            let host = NSHostingView(rootView: ScarecrowSpeakerTurnRow(turn: turn))
            let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 500, height: 100), styleMask: [.borderless], backing: .buffered, defer: false)
            window.isReleasedWhenClosed = false
            window.contentView = host
            defer { window.contentView = nil; window.close() }
            host.frame = NSRect(x: 0, y: 0, width: 500, height: 100)
            host.layoutSubtreeIfNeeded()
            let image = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
            host.cacheDisplay(in: host.bounds, to: image)
            return try XCTUnwrap(image.representation(using: .png, properties: [:]))
        }
        XCTAssertNotEqual(try bitmap(raw), try bitmap(formatted))
        XCTAssertEqual(formatted.text, raw.text)
        XCTAssertEqual(formatted.id, raw.id)
    }
}
