import AVFAudio
import Foundation
import XCTest
@testable import ScarecrowMac

/// Duration and playback of capture WAVs whose writer died before closing them.
final class ScarecrowRecoveryEvidenceTests: XCTestCase {
    private var root: URL!

    override func setUpWithError() throws {
        root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
    }

    override func tearDown() {
        if let root { try? FileManager.default.removeItem(at: root) }
    }

    private func le32(_ value: Int) -> [UInt8] { (0..<4).map { UInt8(truncatingIfNeeded: value >> (8 * $0)) } }

    /// Mono 16-bit 48 kHz WAV with the given header sizes and optional extra chunk before `data`.
    private func wav(seconds: Double, riffSize: Int? = nil, dataSize: Int? = nil,
                     extraPartialBytes: Int = 0, listChunk: Bool = false) -> Data {
        let payload = Int(seconds * 48_000) * 2
        var bytes = Array("RIFF".utf8) + le32(riffSize ?? 0) + Array("WAVE".utf8)
        bytes += Array("fmt ".utf8) + le32(16) + [1, 0, 1, 0] + le32(48_000) + le32(96_000) + [2, 0, 16, 0]
        if listChunk { bytes += Array("LIST".utf8) + le32(5) + Array("abcde".utf8) + [0] }
        bytes += Array("data".utf8) + le32(dataSize ?? 0)
        bytes += (0..<payload + extraPartialBytes).map { UInt8(truncatingIfNeeded: $0 % 251) }
        return Data(bytes)
    }

    private func write(_ data: Data, _ name: String) throws -> URL {
        let url = root.appendingPathComponent(name)
        try data.write(to: url)
        return url
    }

    func testNeverClosedHeaderGetsItsLengthFromTheFileSize() throws {
        let url = try write(wav(seconds: 34, riffSize: 8, dataSize: 0), "audio.wav")
        let info = try XCTUnwrap(ScarecrowRecoveryWAV.inspect(url, unfinalized: true))
        XCTAssertEqual(info.duration, 34, accuracy: 0.001)
        XCTAssertEqual(info.declaredDataBytes, 0)
        XCTAssertTrue(info.headerDiffers)
        // Without the sentinel a zero size is still never-closed, not an empty recording.
        XCTAssertEqual(try XCTUnwrap(ScarecrowRecoveryWAV.inspect(url, unfinalized: false)).duration, 34, accuracy: 0.001)
    }

    func testExactHeaderIsLeftAlone() throws {
        let seconds = 12.5
        let size = Int(seconds * 48_000) * 2
        let url = try write(wav(seconds: seconds, riffSize: 36 + size, dataSize: size), "audio_sys.wav")
        let info = try XCTUnwrap(ScarecrowRecoveryWAV.inspect(url, unfinalized: false))
        XCTAssertEqual(info.duration, seconds, accuracy: 0.001)
        XCTAssertFalse(info.headerDiffers)
    }

    func testStaleNonZeroHeaderIsOverriddenOnlyWhenTheWriterNeverClosed() throws {
        // The 13-minute case: the header was last refreshed part-way through.
        let stale = 32_768 * 100
        let url = try write(wav(seconds: 60, riffSize: 36 + stale, dataSize: stale), "audio.wav")
        let open = try XCTUnwrap(ScarecrowRecoveryWAV.inspect(url, unfinalized: true))
        XCTAssertEqual(open.duration, 60, accuracy: 0.001)
        let closed = try XCTUnwrap(ScarecrowRecoveryWAV.inspect(url, unfinalized: false))
        XCTAssertEqual(closed.dataBytes, Int64(stale), "A closed file's header is trusted")
    }

    func testTrailingPartialFrameIsDropped() throws {
        let url = try write(wav(seconds: 2, extraPartialBytes: 1), "audio.wav")
        let info = try XCTUnwrap(ScarecrowRecoveryWAV.inspect(url, unfinalized: true))
        XCTAssertEqual(info.dataBytes, 2 * 48_000 * 2)
        XCTAssertEqual(info.duration, 2, accuracy: 0.0001)
    }

    func testExtraChunksBeforeDataMoveTheOffset() throws {
        let url = try write(wav(seconds: 1, listChunk: true), "audio.wav")
        let info = try XCTUnwrap(ScarecrowRecoveryWAV.inspect(url, unfinalized: true))
        XCTAssertEqual(info.dataOffset, 12 + 24 + 8 + 5 + 1 + 8)
        XCTAssertEqual(info.duration, 1, accuracy: 0.0001)
    }

    func testNonWavAndHeaderOnlyFilesAreRejected() throws {
        XCTAssertNil(ScarecrowRecoveryWAV.inspect(try write(Data("not a wav at all".utf8), "a.wav"), unfinalized: true))
        XCTAssertNil(ScarecrowRecoveryWAV.inspect(try write(wav(seconds: 0), "b.wav"), unfinalized: true))
        XCTAssertNil(ScarecrowRecoveryWAV.inspect(root.appendingPathComponent("missing.wav"), unfinalized: true))
        let link = root.appendingPathComponent("link.wav")
        try FileManager.default.createSymbolicLink(at: link, withDestinationURL: try write(wav(seconds: 1), "c.wav"))
        XCTAssertNil(ScarecrowRecoveryWAV.inspect(link, unfinalized: true), "Symlinks are never followed")
    }

    func testPlayableCopyIsReadableAndTheOriginalIsUntouched() throws {
        let original = wav(seconds: 3, riffSize: 8, dataSize: 0, extraPartialBytes: 1)
        let source = try write(original, "audio.wav")
        let before = try FileManager.default.attributesOfItem(atPath: source.path)
        let info = try XCTUnwrap(ScarecrowRecoveryWAV.inspect(source, unfinalized: true))
        let copy = root.appendingPathComponent("copy.wav")
        var fractions: [Double] = []
        try ScarecrowRecoveryWAV.writePlayableCopy(of: source, info: info, to: copy) { fractions.append($0) }

        XCTAssertEqual(try Data(contentsOf: source), original, "Original bytes are unchanged")
        let after = try FileManager.default.attributesOfItem(atPath: source.path)
        XCTAssertEqual(before[.modificationDate] as? Date, after[.modificationDate] as? Date)
        let file = try AVAudioFile(forReading: copy)
        XCTAssertEqual(file.length, 3 * 48_000)
        let fixed = try XCTUnwrap(ScarecrowRecoveryWAV.inspect(copy, unfinalized: false))
        XCTAssertFalse(fixed.headerDiffers)
        XCTAssertEqual(fractions.last ?? 0, 1, accuracy: 0.0001)
        XCTAssertEqual(try FileManager.default.attributesOfItem(atPath: copy.path)[.posixPermissions] as? Int, 0o600)
    }

    func testEvidenceReadsSourcesAndTranscriptWithoutChangingTheSession() throws {
        let session = root.appendingPathComponent("2026-10-17_16-30-19")
        try FileManager.default.createDirectory(at: session, withIntermediateDirectories: true)
        let micURL = session.appendingPathComponent("audio.wav")
        try wav(seconds: 34, riffSize: 8, dataSize: 0).write(to: micURL)
        try Data("pid=1".utf8).write(to: session.appendingPathComponent("audio.wav.incomplete"))
        let size = 33 * 48_000 * 2
        try wav(seconds: 33, riffSize: 36 + size, dataSize: size).write(to: session.appendingPathComponent("audio_sys.wav"))
        try wav(seconds: 5).write(to: session.appendingPathComponent("audio_seg2.wav"))
        var lines = [#"{"type": "session_start", "timestamp": "2026-10-17T16:30:19"}"#]
        lines += (0..<400).map { _ in #"{"type": "routing_placeholder", "sample_count": 6144}"# }
        for index in 1...5 { lines.append(#"{"type": "transcript", "elapsed": \#(index), "text": "line \#(index)"}"#) }
        lines.append(#"{"type": "warning", "text": "System audio unavailable"}"#)
        lines.append("not json")
        lines.append(#"{"type": "transcript", "text": "   "}"#)
        let transcript = session.appendingPathComponent("transcript.jsonl")
        try Data((lines.joined(separator: "\n") + "\n" + #"{"type": "transcript", "text": "last, no newline"}"#).utf8)
            .write(to: transcript)
        let snapshot = try snapshotOf(session)

        let evidence = ScarecrowRecoveryEvidence.read(session: session)

        XCTAssertEqual(evidence.sources.map(\.channel), ["mic", "sys"])
        let mic = try XCTUnwrap(evidence.sources.first)
        XCTAssertEqual(mic.segments.count, 2, "audio.wav then audio_seg2.wav")
        XCTAssertEqual(mic.duration, 39, accuracy: 0.001)
        XCTAssertTrue(mic.segments[0].unfinalized)
        XCTAssertFalse(mic.segments[1].unfinalized)
        XCTAssertEqual(evidence.sources[1].duration, 33, accuracy: 0.001)
        let text = try XCTUnwrap(evidence.transcript)
        XCTAssertEqual(text.speechLines, 6, "Placeholders, warnings and blank lines are not speech")
        XCTAssertEqual(text.lastLines, ["line 4", "line 5", "last, no newline"])
        XCTAssertEqual(text.lastWarning, "System audio unavailable")
        XCTAssertEqual(try snapshotOf(session), snapshot, "Reading evidence never modifies the session")
    }

    func testSessionWithOnlyAHeaderLineHasNoSpeechAndNoAudio() throws {
        let session = root.appendingPathComponent("2026-10-19_11-38-41")
        try FileManager.default.createDirectory(at: session, withIntermediateDirectories: true)
        try Data(#"{"type": "session_start", "schema_version": 1}"#.utf8 + [10])
            .write(to: session.appendingPathComponent("transcript.jsonl"))
        let evidence = ScarecrowRecoveryEvidence.read(session: session)
        XCTAssertFalse(evidence.hasPlayableAudio)
        XCTAssertEqual(evidence.transcript?.speechLines, 0)
        XCTAssertEqual(evidence.transcript?.lastLines, [])
    }

    func testSegmentNumbersAcceptOnlyCaptureNames() {
        XCTAssertEqual(ScarecrowRecoveryEvidence.segmentNumber("audio.wav", base: "audio"), 1)
        XCTAssertEqual(ScarecrowRecoveryEvidence.segmentNumber("audio_seg12.wav", base: "audio"), 12)
        XCTAssertNil(ScarecrowRecoveryEvidence.segmentNumber("audio_sys.wav", base: "audio"))
        XCTAssertNil(ScarecrowRecoveryEvidence.segmentNumber("audio_seg0.wav", base: "audio"))
        XCTAssertNil(ScarecrowRecoveryEvidence.segmentNumber("audio_seg01.wav", base: "audio"))
        XCTAssertNil(ScarecrowRecoveryEvidence.segmentNumber("audio.wav.incomplete", base: "audio"))
        XCTAssertEqual(ScarecrowRecoveryEvidence.segmentNumber("audio_sys_seg2.wav", base: "audio_sys"), 2)
    }

    func testClockFormatting() {
        XCTAssertEqual(ScarecrowRecoveryEvidence.clock(34), "0:34")
        XCTAssertEqual(ScarecrowRecoveryEvidence.clock(784.4), "13:04")
        XCTAssertEqual(ScarecrowRecoveryEvidence.clock(3725), "1:02:05")
        XCTAssertEqual(ScarecrowRecoveryEvidence.clock(-3), "0:00")
    }

    @MainActor
    func testPlayerLeavesNoCopyBehindAndNeverChangesTheOriginal() async throws {
        let session = root.appendingPathComponent("session")
        try FileManager.default.createDirectory(at: session, withIntermediateDirectories: true)
        let source = session.appendingPathComponent("audio.wav")
        try wav(seconds: 2, riffSize: 8, dataSize: 0).write(to: source)
        try Data().write(to: session.appendingPathComponent("audio.wav.incomplete"))
        let scratch = root.appendingPathComponent("scratch")
        try FileManager.default.createDirectory(at: scratch.appendingPathComponent("stale"), withIntermediateDirectories: true)
        let player = ScarecrowRecoveryAudioPlayer(scratchRoot: scratch)
        XCTAssertFalse(FileManager.default.fileExists(atPath: scratch.path), "Leftovers from a past run are swept")
        let snapshot = try snapshotOf(session)
        let evidence = ScarecrowRecoveryEvidence.read(session: session)
        let mic = try XCTUnwrap(evidence.sources.first)

        player.play(mic, recordingID: "session")
        XCTAssertTrue(player.isActive(recordingID: "session", channel: "mic"))
        player.stop()
        XCTAssertEqual(player.phase, .idle)
        XCTAssertNil(player.recordingID)
        let deadline = Date().addingTimeInterval(5)
        while Date() < deadline {
            let left = (try? FileManager.default.contentsOfDirectory(atPath: scratch.path)) ?? []
            if left.isEmpty { break }
            try await Task.sleep(nanoseconds: 50_000_000)
        }
        XCTAssertEqual((try? FileManager.default.contentsOfDirectory(atPath: scratch.path)) ?? [], [])
        XCTAssertEqual(try snapshotOf(session), snapshot)
    }

    @MainActor
    func testTrashStopsMatchingPreviewAndRejectsLatePreparation() async throws {
        let session = root.appendingPathComponent("session")
        try FileManager.default.createDirectory(at: session, withIntermediateDirectories: true)
        try wav(seconds: 2).write(to: session.appendingPathComponent("audio.wav"))
        let source = try XCTUnwrap(ScarecrowRecoveryEvidence.read(session: session).sources.first)
        let library = ScarecrowMacRecordingsViewModel(recordingsDirectory: root)
        library.recoveryPlayer.play(source, recordingID: "session")
        library.stopPlayback(for: "another-recording")
        XCTAssertEqual(library.recoveryPlayer.recordingID, "session", "Deleting another row leaves this preview alone")
        library.stopPlayback(for: "session")
        XCTAssertEqual(library.recoveryPlayer.phase, .idle)
        XCTAssertNil(library.recoveryPlayer.recordingID)
        // A cancelled copy may finish after Trash. Its generation must never restart audio.
        let until = Date().addingTimeInterval(0.25)
        while Date() < until { try await Task.sleep(for: .milliseconds(10)) }
        XCTAssertEqual(library.recoveryPlayer.phase, .idle)
        XCTAssertNil(library.recoveryPlayer.recordingID)
    }

    private func snapshotOf(_ directory: URL) throws -> [String: [AnyHashable]] {
        var result: [String: [AnyHashable]] = [:]
        for name in try FileManager.default.contentsOfDirectory(atPath: directory.path) {
            let url = directory.appendingPathComponent(name)
            let attributes = try FileManager.default.attributesOfItem(atPath: url.path)
            result[name] = [try Data(contentsOf: url), attributes[.modificationDate] as? Date]
        }
        return result
    }
}
