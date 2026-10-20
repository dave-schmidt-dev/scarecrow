import AVFoundation
import XCTest
@testable import ScarecrowMac

/// Mixed playback is offered only for a qualified Mic/System verdict; every other recording says why.
@MainActor
final class ScarecrowMacMixedPlaybackTests: XCTestCase {
    private let rate = 16_000
    private func scratch() throws -> URL {
        let root = FileManager.default.temporaryDirectory.resolvingSymlinksInPath()
            .appendingPathComponent("scarecrow-mixed-test-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        addTeardownBlock { try? FileManager.default.removeItem(at: root) }
        return root
    }
    /// A stopped recording with one Mic and one System file (placeholder bytes unless `real`).
    private func session(_ root: URL, files: [String] = ["audio.wav", "audio_sys.wav"], real: Bool = false) throws -> URL {
        let session = root.appendingPathComponent("synthetic")
        try FileManager.default.createDirectory(at: session, withIntermediateDirectories: true)
        try Data([0]).write(to: session.appendingPathComponent("transcript.jsonl"))
        for name in files {
            let url = session.appendingPathComponent(name)
            if real { try writeSilence(url, frames: name.hasPrefix("audio_sys") ? 4_000 : 8_000) }
            else { try Data([0]).write(to: url) }
        }
        return session
    }
    private func writeSilence(_ url: URL, frames: Int) throws {
        let format = try XCTUnwrap(AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: Double(rate), channels: 1, interleaved: false))
        let file = try AVAudioFile(forWriting: url, settings: format.settings, commonFormat: .pcmFormatInt16, interleaved: false)
        let buffer = try XCTUnwrap(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: AVAudioFrameCount(frames)))
        buffer.frameLength = AVAudioFrameCount(frames)
        try file.write(from: buffer)
    }
    private func verdict(qualified: Bool = true, reason: Any = NSNull(), offset: Any = 250_000_000,
                         micFrames: Int = 8_000, systemFrames: Int = 4_000, extra: [String: Any] = [:]) -> [String: Any] {
        func asset(_ id: String, _ source: String, _ frames: Int) -> [String: Any] {
            ["audio_asset_id": id, "source": source, "sample_rate": rate, "written_frames": frames, "monotonic_start_ns": 7_000_000_000]
        }
        return ["schema": "scarecrow.mixed_alignment.v1", "recording_id": "recording", "qualified": qualified, "reason": reason,
                "tolerance_ns": 20_000_000, "max_deviation_ns": 0, "sys_offset_ns": qualified ? offset : NSNull(),
                "assets": [asset("audio", "mic", micFrames), asset("audio_sys", "sys", systemFrames)]].merging(extra) { $1 }
    }
    private func write(_ value: [String: Any], to session: URL) throws {
        try JSONSerialization.data(withJSONObject: value).write(to: session.appendingPathComponent("mixed_alignment.json"))
    }
    private func scan(_ session: URL, frames: [String: Int] = ["audio": 8_000, "audio_sys": 4_000]) -> ScarecrowMacRecordingAudioInventory {
        let rate = rate
        return ScarecrowMacRecordingAudioInventory.scan(
            session: session, libraryRoot: session.deletingLastPathComponent(), durationReader: { _ in 0.5 },
            frameReader: { url in frames[url.deletingPathExtension().lastPathComponent].map { (Int64($0), rate) } })
    }

    func testQualifiedRecordingOffersMixedOnOneTimelineWithAScrubber() throws {
        let session = try session(scratch()); try write(verdict(), to: session)
        let inventory = scan(session)
        XCTAssertEqual(inventory.channels.map(\.name), ["mic", "sys"], "Mixed is not a third source channel")
        let mix = try XCTUnwrap(inventory.mixed?.mix); XCTAssertNil(inventory.mixed?.unavailableReason)
        XCTAssertEqual(mix.micStart, 0); XCTAssertEqual(mix.systemStart, 0.25)
        XCTAssertEqual(mix.duration, 0.5, accuracy: 1e-9)

        var plays: [Double] = []; var callbacks: [(Result<Void, Error>) -> Void] = []
        let playback = ScarecrowRecordingPlayback(segmentPlayer: { _, offset, completion in
            plays.append(offset); callbacks.append(completion); return {}
        })
        playback.playVerifiedMix(mix, recordingID: "synthetic")
        XCTAssertEqual(playback.channelName, "mixed"); XCTAssertTrue(playback.isPlaying)
        XCTAssertEqual(playback.duration ?? 0, 0.5, accuracy: 1e-9); XCTAssertTrue(playback.canSeek)
        playback.seek(to: 0.3); XCTAssertEqual(plays.last ?? 0, 0.3, accuracy: 1e-9); XCTAssertEqual(playback.position, 0.3, accuracy: 1e-9)
        callbacks.last?(.success(())); XCTAssertFalse(playback.isPlaying); XCTAssertEqual(playback.position, 0.5, accuracy: 1e-9)
    }

    func testSystemStartingFirstShiftsMic() throws {
        let session = try session(scratch()); try write(verdict(offset: -500_000_000), to: session)
        let mix = try XCTUnwrap(scan(session).mixed?.mix)
        XCTAssertEqual(mix.micStart, 0.5); XCTAssertEqual(mix.systemStart, 0); XCTAssertEqual(mix.duration, 1.0, accuracy: 1e-9)
    }

    func testUnqualifiedRecordingsSayWhyMixedIsUnavailable() throws {
        let root = try scratch(); let session = try session(root)
        XCTAssertEqual(scan(session).mixed?.unavailableReason, "Mixed timing was not recorded.", "recordings before the verdict")
        XCTAssertNil(scan(session).mixed?.mix)
        let cases: [(String, String)] = [
            ("segmented", "Mixed is unavailable for recordings in several parts."),
            ("missing_source", "Mixed needs both Mic and System audio."),
            ("unaligned", "Mic or System timing is incomplete."),
            ("timing_gap", "Mic or System audio has a gap."),
            ("drift", "Mic and System timing drifted apart."),
            ("adc_time", "Mixed timing could not be read."),
        ]
        for (code, text) in cases {
            try write(verdict(qualified: false, reason: code), to: session)
            XCTAssertEqual(scan(session).mixed, ScarecrowRecordingMixedAvailability(reason: text), code)
        }
        try write(verdict(), to: session)
        XCTAssertEqual(scan(session, frames: ["audio": 8_001, "audio_sys": 4_000]).mixed?.unavailableReason,
                       "Audio changed after its timing was recorded.")
        for malformed in [verdict(extra: ["extra": 1]), verdict(reason: "drift"), verdict(offset: "250"),
                          verdict(extra: ["schema": "scarecrow.mixed_alignment.v2"]), verdict(micFrames: 0)] {
            try write(malformed, to: session)
            XCTAssertEqual(scan(session).mixed?.unavailableReason, "Mixed timing could not be read.")
        }
    }

    func testOnlyRecordingsWithBothSourcesShowMixed() throws {
        let root = try scratch()
        let micOnly = try session(root, files: ["audio.wav"]); try write(verdict(), to: micOnly)
        XCTAssertNil(scan(micOnly).mixed)
        let other = try scratch()
        let segmented = try session(other, files: ["audio.wav", "audio_seg2.wav", "audio_sys.wav"]); try write(verdict(), to: segmented)
        XCTAssertEqual(scan(segmented).mixed?.unavailableReason, "Audio changed after its timing was recorded.")
    }

    func testCompositionPlacesTheLaterSourceAtItsOffset() async throws {
        let session = try session(scratch(), real: true); try write(verdict(), to: session)
        let inventory = ScarecrowMacRecordingAudioInventory.scan(session: session, libraryRoot: session.deletingLastPathComponent())
        let mix = try XCTUnwrap(inventory.mixed?.mix, inventory.mixed?.unavailableReason ?? "")
        let composition = try await ScarecrowRecordingMixedAlignment.composition(mix)
        let starts = composition.tracks.map { $0.segments.first { !$0.isEmpty }?.timeMapping.target.start.seconds }
        XCTAssertEqual(starts.count, 2)
        XCTAssertEqual(try XCTUnwrap(starts[0]), 0, accuracy: 1e-6); XCTAssertEqual(try XCTUnwrap(starts[1]), 0.25, accuracy: 1e-6)
        let duration = try await composition.load(.duration)
        XCTAssertEqual(duration.seconds, 0.5, accuracy: 1e-3)
    }
}
