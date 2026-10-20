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
    private func writeSupportRegistry(
        _ session: URL,
        role: String = "aec_near_support",
        status: String = "writing",
        contexts: [[String: Any]]? = nil
    ) throws {
        let context: [String: Any] = [
            "recording_id": "recording", "capture_generation": 1,
            "source": "mic", "segment_id": "1", "audio_asset_id": "aec_near_input",
            "clock_epoch_id": "epoch", "sample_rate": rate, "channel_layout": ["ch0"],
            "config_digest": String(repeating: "a", count: 64),
            "routing_revision": NSNull(), "aec_revision": "webrtc-aec3-near-input-v1"
        ]
        let asset: [String: Any] = [
            "audio_asset_id": "aec_near_input", "source": "mic", "segment_id": "1",
            "sample_rate": rate, "channel_layout": ["ch0"], "written_frames": 0,
            "terminal_status": status,
            "unknown_reason": status == "complete" ? NSNull() : "support writer active",
            "contexts": contexts ?? [context], "asset_role": role,
            "provenance_file": "aec_near_input.provenance.jsonl",
            "provenance_sha256": status == "complete" ? String(repeating: "a", count: 64) : NSNull()
        ]
        let registry: [String: Any] = [
            "schema_version": 1, "recording_id": "recording", "assets": [asset]
        ]
        try JSONSerialization.data(withJSONObject: registry)
            .write(to: session.appendingPathComponent("archive_spans.json"))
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

    func testTypedAecSupportAssetDoesNotBecomeAPlaybackChannel() throws {
        let session = try session(scratch()); try write(verdict(), to: session)
        try Data([0]).write(to: session.appendingPathComponent("aec_near_input.wav"))
        try writeSupportRegistry(session)
        let inventory = scan(session)
        XCTAssertEqual(inventory.channels.map(\.name), ["mic", "sys"])
        XCTAssertNotNil(inventory.mixed?.mix)
    }

    func testUnexplainedSupportNamespaceInvalidatesInventory() throws {
        let session = try session(scratch()); try write(verdict(), to: session)
        try Data([0]).write(to: session.appendingPathComponent("aec_near_input.wav"))
        XCTAssertEqual(
            scan(session).unavailableReason,
            "Recording audio inventory is unavailable."
        )
        try writeSupportRegistry(session, role: "raw_audio")
        XCTAssertEqual(
            scan(session).unavailableReason,
            "Recording audio inventory is unavailable."
        )
    }

    func testTypedIncompleteSupportTempAllowsRawMixedWithoutBecomingAChannel() throws {
        let session = try session(scratch()); try write(verdict(), to: session)
        try writeSupportRegistry(session, status: "incomplete")
        let nonce = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        for name in [
            ".aec_near_input.wav.\(nonce).tmp",
            ".aec_near_input.provenance.jsonl.\(nonce).tmp"
        ] {
            try Data([0]).write(to: session.appendingPathComponent(name))
        }
        let inventory = scan(session)
        XCTAssertEqual(inventory.channels.map(\.name), ["mic", "sys"])
        XCTAssertNotNil(inventory.mixed?.mix)
    }

    func testSupportTempsRequireAnExactRegistryExplanation() throws {
        let cases: [(name: String, registry: Bool, role: String, status: String, suffix: String)] = [
            ("orphan", false, "aec_near_support", "incomplete", "wav.aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.tmp"),
            ("wrong-role", true, "raw_audio", "incomplete", "wav.aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.tmp"),
            ("wrong-state", true, "aec_near_support", "complete", "wav.aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.tmp"),
            ("malformed", true, "aec_near_support", "incomplete", "wav.not-a-nonce.tmp"),
            ("unrelated", true, "aec_near_support", "incomplete", "")
        ]
        for item in cases {
            let session = try session(scratch()); try write(verdict(), to: session)
            if item.registry { try writeSupportRegistry(session, role: item.role, status: item.status) }
            if item.name == "unrelated" {
                try Data([0]).write(to: session.appendingPathComponent("unrelated.tmp"))
            } else {
                try Data([0]).write(to: session.appendingPathComponent(".aec_near_input." + item.suffix))
            }
            XCTAssertEqual(
                scan(session).unavailableReason,
                item.name == "orphan" || item.name == "wrong-role" || item.name == "wrong-state"
                    ? "Recording audio inventory is unavailable."
                    : "Recording audio is incomplete or still owned by processing.",
                item.name)
        }
    }

    func testSupportTempKindsRejectDuplicatesAndUnproducedFlacTemps() throws {
        let duplicate = try session(scratch()); try write(verdict(), to: duplicate)
        try writeSupportRegistry(duplicate, status: "incomplete")
        for nonce in ["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"] {
            try Data([0]).write(to: duplicate.appendingPathComponent(
                ".aec_near_input.wav.\(nonce).tmp"))
        }
        XCTAssertEqual(
            scan(duplicate).unavailableReason,
            "Recording audio inventory is unavailable.",
            "Two WAV writer temps are duplicate audio evidence")

        let collision = try session(scratch()); try write(verdict(), to: collision)
        try writeSupportRegistry(collision, status: "incomplete")
        try Data([0]).write(to: collision.appendingPathComponent("aec_near_input.wav"))
        try Data([0]).write(to: collision.appendingPathComponent(
            ".aec_near_input.wav.aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.tmp"))
        XCTAssertEqual(
            scan(collision).unavailableReason,
            "Recording audio inventory is unavailable.",
            "A final WAV and active WAV temp cannot share one registry row")

        let flac = try session(scratch()); try write(verdict(), to: flac)
        try writeSupportRegistry(flac, status: "incomplete")
        try Data([0]).write(to: flac.appendingPathComponent(
            ".aec_near_input.flac.aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.tmp"))
        XCTAssertEqual(
            scan(flac).unavailableReason,
            "Recording audio is incomplete or still owned by processing.",
            "The support writer never produces FLAC temps")
    }

    func testSupportTempSymlinkIsRejected() throws {
        let session = try session(scratch()); try write(verdict(), to: session)
        try writeSupportRegistry(session, status: "incomplete")
        let target = session.appendingPathComponent("target")
        try Data([0]).write(to: target)
        try FileManager.default.createSymbolicLink(
            at: session.appendingPathComponent(
                ".aec_near_input.wav.aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.tmp"),
            withDestinationURL: target)
        XCTAssertEqual(
            scan(session).unavailableReason,
            "Recording audio inventory is unavailable.")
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
