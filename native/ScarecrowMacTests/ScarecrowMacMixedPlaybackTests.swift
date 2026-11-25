import AVFoundation
import CryptoKit
import Darwin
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
    private func digest(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }
    /// A stopped recording with one Mic and one System file (placeholder bytes unless `real`).
    private func session(_ root: URL, files: [String] = ["audio.wav", "audio_sys.wav"], real: Bool = false) throws -> URL {
        let session = root.appendingPathComponent("synthetic")
        try FileManager.default.createDirectory(at: session, withIntermediateDirectories: true)
        try Data([0]).write(to: session.appendingPathComponent("transcript.jsonl"))
        var assets: [[String: Any]] = []
        for name in files {
            let url = session.appendingPathComponent(name)
            if real { try writeSilence(url, frames: name.hasPrefix("audio_sys") ? 4_000 : 8_000) }
            else { try Data([0]).write(to: url) }
            let assetID = url.deletingPathExtension().lastPathComponent
            if !assets.contains(where: { $0["audio_asset_id"] as? String == assetID }) {
                assets.append(archiveAsset(url, recordingID: session.lastPathComponent))
            }
        }
        try writeArchive(assets, to: session)
        return session
    }
    private func archiveAsset(_ url: URL, recordingID: String) -> [String: Any] {
        let id = url.deletingPathExtension().lastPathComponent
        let source = id.contains("_sys") ? "sys" : "mic"
        let segment = id.range(of: #"_seg([1-9][0-9]*)$"#, options: .regularExpression) != nil
            ? String(id.split(separator: "_").last?.dropFirst(3) ?? "1") : "1"
        let bytes = (try? Data(contentsOf: url)) ?? Data()
        let frames = id.hasPrefix("audio_sys") ? 4_000 : 8_000
        let context: [String: Any] = [
            "recording_id": recordingID, "source": source, "segment_id": segment,
            "audio_asset_id": id
        ]
        return [
            "audio_asset_id": id, "source": source, "segment_id": segment,
            "sample_rate": rate, "channel_layout": ["ch0"], "written_frames": frames,
            "terminal_status": "complete", "unknown_reason": NSNull(),
            "contexts": [context], "audio_sha256": digest(bytes),
            "audio_identity": [1, 2, bytes.count, 0, 0]
        ]
    }
    private func writeArchive(_ assets: [[String: Any]], to session: URL) throws {
        let value: [String: Any] = [
            "schema_version": 1, "recording_id": session.lastPathComponent, "assets": assets
        ]
        try JSONSerialization.data(withJSONObject: value)
            .write(to: session.appendingPathComponent("archive_spans.json"))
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
        contexts: [[String: Any]]? = nil,
        writtenFrames: Int = 0,
        audioDigest: String? = nil,
        audioIdentity: [Int64]? = nil,
        provenanceDigest: String? = nil
    ) throws {
        let context: [String: Any] = [
            "recording_id": session.lastPathComponent, "capture_generation": 1,
            "source": "mic", "segment_id": "1", "audio_asset_id": "aec_near_input",
            "clock_epoch_id": "epoch", "sample_rate": rate, "channel_layout": ["ch0"],
            "config_digest": String(repeating: "a", count: 64),
            "routing_revision": NSNull(), "aec_revision": "webrtc-aec3-near-input-v1"
        ]
        let asset: [String: Any] = [
            "audio_asset_id": "aec_near_input", "source": "mic", "segment_id": "1",
            "sample_rate": rate, "channel_layout": ["ch0"], "written_frames": writtenFrames,
            "terminal_status": status,
            "unknown_reason": status == "complete" ? NSNull() : "support writer active",
            "contexts": contexts ?? [context], "asset_role": role,
            "provenance_file": "aec_near_input.provenance.jsonl",
            "provenance_sha256": status == "complete"
                ? (provenanceDigest ?? String(repeating: "a", count: 64)) : NSNull(),
            "audio_sha256": (audioDigest as Any?) ?? NSNull(),
            "audio_identity": (audioIdentity.map { $0.map { $0 as Any } } as Any?) ?? NSNull()
        ]
        let saved = try JSONSerialization.jsonObject(
            with: Data(contentsOf: session.appendingPathComponent("archive_spans.json"))) as! [String: Any]
        try writeArchive((saved["assets"] as! [[String: Any]]) + [asset], to: session)
    }
    private func writeCompletedDigestedSupportAsset(_ session: URL) throws {
        let assetID = "aec_near_input"
        let audioURL = try ScarecrowSessionLayout.supportAudioURL(for: session, assetID: assetID)
        try FileManager.default.createDirectory(
            at: audioURL.deletingLastPathComponent(), withIntermediateDirectories: true)
        try writeSilence(audioURL, frames: 1)
        let provenanceURL = try ScarecrowSessionLayout.supportProvenanceURL(for: session, assetID: assetID)
        let provenance = Data((
            "{\"type\":\"header\",\"schema\":\"scarecrow.aec_near_support.v1\","
                + "\"recording_id\":\"\(session.lastPathComponent)\","
                + "\"audio_asset_id\":\"\(assetID)\",\"asset_role\":\"aec_near_support\","
                + "\"input_rate\":48000,\"apm_rate\":16000,\"integer_ratio\":3}\n"
        ).utf8)
        try provenance.write(to: provenanceURL)

        var audioInfo = Darwin.stat()
        XCTAssertEqual(Darwin.lstat(audioURL.path, &audioInfo), 0)
        let audioData = try Data(contentsOf: audioURL)
        try writeSupportRegistry(
            session, status: "complete", writtenFrames: 1,
            audioDigest: digest(audioData),
            audioIdentity: ScarecrowMacRecordingAudioInventory.identity(audioInfo),
            provenanceDigest: digest(provenance))
    }
    private func scan(_ session: URL, frames: [String: Int] = ["audio": 8_000, "audio_sys": 4_000]) -> ScarecrowMacRecordingAudioInventory {
        let rate = rate
        return ScarecrowMacRecordingAudioInventory.scan(
            session: session, libraryRoot: session.deletingLastPathComponent(), durationReader: { _ in 0.5 },
            frameReader: { url in
                let stem = url.deletingPathExtension().lastPathComponent
                let base = stem.replacingOccurrences(of: #"_seg[1-9][0-9]*$"#, with: "", options: .regularExpression)
                if let count = frames[stem] { return (Int64(count), rate) }
                return frames[base].map { (Int64($0), rate) }
            })
    }
    private func writeCompaction(_ session: URL, wrongOriginal: Bool = false,
                                 wrongFlac: Bool = false, malformed: Bool = false,
                                 blocked: [String: String] = [:]) throws {
        let wavData = try Data(contentsOf: session.appendingPathComponent("audio.wav"))
        let flacData = try Data(contentsOf: session.appendingPathComponent("audio.flac"))
        let digest: (Data) -> String = { data in
            SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
        }
        let entry: [String: Any] = [
            "original": [
                "sha256": wrongOriginal ? String(repeating: "a", count: 64) : digest(wavData),
                "descriptor": [1, 2, wavData.count, 0, 0], "byte_count": wavData.count
            ],
            "pcm_sha256": String(repeating: "b", count: 64),
            "frames": 8_000, "sample_rate": rate, "channels": 1, "subtype": "PCM_16",
            "flac": [
                "sha256": wrongFlac ? String(repeating: "c", count: 64) : digest(flacData),
                "byte_count": flacData.count
            ]
        ]
        var savedEntry = entry
        if malformed { savedEntry.removeValue(forKey: "frames") }
        let record: [String: Any] = [
            "schema": "scarecrow.audio_compaction.v1", "assets": ["audio": savedEntry],
            "blocked": blocked
        ]
        try JSONSerialization.data(withJSONObject: record)
            .write(to: session.appendingPathComponent("audio_compaction.json"))
    }

    func testQualifiedRecordingOffersMixedOnOneTimelineWithAScrubber() async throws {
        let session = try session(scratch()); try write(verdict(), to: session)
        let inventory = scan(session)
        XCTAssertEqual(inventory.channels.map(\.name), ["mic", "sys"], "Mixed is not a third source channel")
        let mix = try XCTUnwrap(inventory.mixed?.mix); XCTAssertNil(inventory.mixed?.unavailableReason)
        XCTAssertEqual(mix.micStart, 0); XCTAssertEqual(mix.systemStart, 0.25)
        XCTAssertEqual(mix.duration, 0.5, accuracy: 1e-9)

        var plays: [Double] = []; var callbacks: [(Result<Void, Error>) -> Void] = []
        let playback = ScarecrowRecordingPlayback(segmentPlayer: { _, offset, completion in
            plays.append(offset); callbacks.append(completion); return {}
        }, verificationTimeout: 2, assetVerifier: { verification in
            (verification.audioSHA256, (verification.assetFrames, verification.sampleRate))
        })
        playback.playVerifiedMix(mix, recordingID: "synthetic")
        for _ in 0..<100 where playback.isPreparing { try await Task.sleep(for: .milliseconds(10)) }
        XCTAssertEqual(playback.channelName, "mixed"); XCTAssertTrue(playback.isPlaying)
        XCTAssertEqual(playback.duration ?? 0, 0.5, accuracy: 1e-9); XCTAssertTrue(playback.canSeek)
        playback.seek(to: 0.3)
        for _ in 0..<100 where playback.isPreparing { try await Task.sleep(for: .milliseconds(10)) }
        XCTAssertEqual(plays.last ?? 0, 0.3, accuracy: 1e-9)
        XCTAssertEqual(playback.position, 0.3, accuracy: 1e-9)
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

    func testLegacySingleWavWithoutArchiveRegistryRemainsAvailable() throws {
        let session = try session(scratch(), files: ["audio.wav"])
        try FileManager.default.removeItem(at: session.appendingPathComponent("archive_spans.json"))

        let inventory = scan(session)

        let mic = try XCTUnwrap(inventory.channels.first { $0.name == "mic" })
        XCTAssertNil(inventory.unavailableReason)
        XCTAssertNil(mic.unavailableReason)
        XCTAssertEqual(mic.segments.first?.url.lastPathComponent, "audio.wav")
        XCTAssertNil(mic.segments.first?.expectedSHA256)
    }

    func testCompactionSelectionChoosesTheProvenFlacOrWavAndBlocksNeither() throws {
        let both = try session(scratch(), files: ["audio.wav", "audio.flac", "audio_sys.wav"])
        try writeCompaction(both, blocked: ["audio": "synthetic interrupted swap"])
        let bothInventory = scan(both)
        XCTAssertEqual(bothInventory.channels.first { $0.name == "mic" }?.segments.first?.url.lastPathComponent,
                       "audio.flac", "Both recorded digests match, so the compacted copy is selected.")
        XCTAssertEqual(bothInventory.blockedReason, "synthetic interrupted swap")

        let one = try session(scratch(), files: ["audio.wav", "audio.flac", "audio_sys.wav"])
        try writeCompaction(one, wrongFlac: true)
        let oneInventory = scan(one)
        XCTAssertEqual(oneInventory.channels.first { $0.name == "mic" }?.segments.first?.url.lastPathComponent,
                       "audio.wav", "A single matching recorded digest remains playable.")

        let neither = try session(scratch(), files: ["audio.wav", "audio.flac", "audio_sys.wav"])
        try writeCompaction(neither, wrongOriginal: true, wrongFlac: true)
        XCTAssertEqual(scan(neither).channels.first { $0.name == "mic" }?.unavailableReason,
                       "Audio source could not be verified.")
    }

    func testMalformedCompactionAndSymlinkAudioStayBlocked() throws {
        let malformed = try session(scratch(), files: ["audio.wav", "audio.flac", "audio_sys.wav"])
        try writeCompaction(malformed, malformed: true)
        XCTAssertEqual(scan(malformed).channels.first { $0.name == "mic" }?.unavailableReason,
                       "Audio source could not be verified.")

        let linked = try session(scratch(), files: ["audio.wav", "audio_sys.wav"])
        let original = linked.appendingPathComponent("audio.wav")
        let target = linked.appendingPathComponent("outside.wav")
        try Data([1]).write(to: target)
        try FileManager.default.removeItem(at: original)
        try FileManager.default.createSymbolicLink(at: original, withDestinationURL: target)
        XCTAssertEqual(scan(linked).channels.first { $0.name == "mic" }?.unavailableReason,
                       "Audio segments are missing, duplicated or unsafe.")
    }

    func testRescanRecomputesSelectionAfterChosenFlacIsTampered() throws {
        let session = try session(scratch(), files: ["audio.wav", "audio.flac", "audio_sys.wav"])
        try writeCompaction(session)
        let first = try XCTUnwrap(scan(session).channels.first { $0.name == "mic" }?.segments.first)
        XCTAssertEqual(first.url.lastPathComponent, "audio.flac")
        try Data([9]).write(to: first.url)
        XCTAssertFalse(first.isCurrent())

        let rescanned = scan(session)
        XCTAssertEqual(rescanned.channels.first { $0.name == "mic" }?.segments.first?.url.lastPathComponent,
                       "audio.wav", "The next read-only scan may select the remaining proven source.")
    }

    func testVerifiedIdentityRejectsSameSizeReplacementAtSamePath() throws {
        let url = try scratch().appendingPathComponent("audio.wav")
        let bytes = Data(repeating: 7, count: 16)
        try bytes.write(to: url)
        let sharedModificationDate = Date(timeIntervalSince1970: 1_800_000_000)
        try FileManager.default.setAttributes(
            [.modificationDate: sharedModificationDate], ofItemAtPath: url.path)
        let modifiedAt = try XCTUnwrap(
            FileManager.default.attributesOfItem(atPath: url.path)[.modificationDate] as? Date)
        var original = Darwin.stat()
        XCTAssertEqual(Darwin.lstat(url.path, &original), 0)
        let segment = ScarecrowRecordingAudioSegment(
            number: 1, url: url, duration: 1, byteCount: Int64(bytes.count), modifiedAt: modifiedAt,
            verifiedIdentity: ScarecrowMacRecordingAudioInventory.identity(original))
        XCTAssertTrue(segment.isCurrent())

        let replacement = url.deletingLastPathComponent().appendingPathComponent("replacement.wav")
        try bytes.write(to: replacement)
        try FileManager.default.setAttributes(
            [.modificationDate: sharedModificationDate], ofItemAtPath: replacement.path)
        try FileManager.default.removeItem(at: url)
        try FileManager.default.moveItem(at: replacement, to: url)

        XCTAssertEqual(
            try FileManager.default.attributesOfItem(atPath: url.path)[.modificationDate] as? Date,
            modifiedAt)
        XCTAssertFalse(segment.isCurrent(), "Same-size replacement must fail the captured inode identity.")
    }

    func testVerifiedIdentityRejectsSymlinkedParentDirectory() throws {
        let root = try scratch()
        let realDirectory = root.appendingPathComponent("recording", isDirectory: true)
        try FileManager.default.createDirectory(at: realDirectory, withIntermediateDirectories: true)
        let realFile = realDirectory.appendingPathComponent("audio.wav")
        let bytes = Data(repeating: 4, count: 12)
        try bytes.write(to: realFile)
        let modifiedAt = try XCTUnwrap(
            FileManager.default.attributesOfItem(atPath: realFile.path)[.modificationDate] as? Date)
        var original = Darwin.stat()
        XCTAssertEqual(Darwin.lstat(realFile.path, &original), 0)

        let link = root.appendingPathComponent("recording-link", isDirectory: true)
        try FileManager.default.createSymbolicLink(at: link, withDestinationURL: realDirectory)
        let linkedFile = link.appendingPathComponent("audio.wav")
        let segment = ScarecrowRecordingAudioSegment(
            number: 1, url: linkedFile, duration: 1, byteCount: Int64(bytes.count), modifiedAt: modifiedAt,
            verifiedIdentity: ScarecrowMacRecordingAudioInventory.identity(original))

        XCTAssertFalse(segment.isCurrent(), "A symlinked parent must not masquerade as the original path.")
    }

    func testBoundedMetadataReadRejectsMaximumIntegerLimit() throws {
        let url = try scratch().appendingPathComponent("metadata.json")
        try Data([123, 125]).write(to: url)
        XCTAssertNil(ScarecrowRecordingAudioTrust.boundedData(url, limit: Int.max))
    }

    func testConcurrentSwapDuringMixedVerificationPreventsPlayback() async throws {
        let session = try session(scratch())
        try write(verdict(), to: session)
        let mix = try XCTUnwrap(scan(session).mixed?.mix)
        var playCount = 0
        let playback = ScarecrowRecordingPlayback(segmentPlayer: { _, _, _ in
            playCount += 1; return {}
        }, verificationTimeout: 2, assetVerifier: { verification in
            if verification.url.lastPathComponent == "audio_sys.wav" {
                let original = verification.url
                let replacement = original.appendingPathExtension("replacement")
                try? Data([0]).write(to: replacement)
                try? FileManager.default.removeItem(at: original)
                try? FileManager.default.moveItem(at: replacement, to: original)
            }
            return (verification.audioSHA256, (verification.assetFrames, verification.sampleRate))
        })
        playback.playVerifiedMix(mix, recordingID: "synthetic")
        for _ in 0..<100 where playback.isPreparing { try await Task.sleep(for: .milliseconds(10)) }
        XCTAssertFalse(playback.isPlaying)
        XCTAssertEqual(playCount, 0)
        XCTAssertTrue(playback.error?.contains("changed") == true)
    }

    func testTypedAecSupportAssetDoesNotBecomeAPlaybackChannel() throws {
        let session = try session(scratch()); try write(verdict(), to: session)
        try Data([0]).write(to: session.appendingPathComponent("aec_near_input.wav"))
        try writeSupportRegistry(session)
        let inventory = scan(session)
        XCTAssertEqual(inventory.channels.map(\.name), ["mic", "sys"])
        XCTAssertNotNil(inventory.mixed?.mix)
    }

    func testDigestedAecSupportAssetDoesNotDisableVerifiedPlayableAudio() throws {
        let session = try session(scratch()); try write(verdict(), to: session)
        try writeCompletedDigestedSupportAsset(session)

        let inventory = scan(session)

        XCTAssertNil(inventory.unavailableReason)
        XCTAssertEqual(inventory.channels.map(\.name), ["mic", "sys"])
        XCTAssertEqual(inventory.channels.first { $0.name == "mic" }?.segments.first?.expectedSHA256,
                       digest(try Data(contentsOf: session.appendingPathComponent("audio.wav"))))
        XCTAssertEqual(inventory.channels.first { $0.name == "sys" }?.segments.first?.expectedSHA256,
                       digest(try Data(contentsOf: session.appendingPathComponent("audio_sys.wav"))))
        XCTAssertFalse(inventory.channels.flatMap(\.segments).contains {
            $0.url.lastPathComponent.hasPrefix("aec_near_input")
        })
        XCTAssertNotNil(inventory.mixed?.mix)
    }

    func testSupportRoleCannotMasqueradeAsPlayableAsset() throws {
        let session = try session(scratch())
        let archiveURL = session.appendingPathComponent("archive_spans.json")
        let value = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(contentsOf: archiveURL)) as? [String: Any])
        var assets = try XCTUnwrap(value["assets"] as? [[String: Any]])
        assets[0]["asset_role"] = "aec_near_support"
        try writeArchive(assets, to: session)

        XCTAssertNil(ScarecrowRecordingAudioTrust.archiveDigests(
            archiveURL, recordingID: session.lastPathComponent))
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
