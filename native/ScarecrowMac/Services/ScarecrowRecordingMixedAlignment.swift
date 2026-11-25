import AVFoundation
import Foundation

/// A qualified Mic/System pair on one timeline, measured from the earlier start.
public struct ScarecrowRecordingMix: Equatable, Sendable {
    public let mic: ScarecrowRecordingAudioSegment
    public let system: ScarecrowRecordingAudioSegment
    public let micFrames: Int64
    public let micRate: Int
    public let systemFrames: Int64
    public let systemRate: Int
    /// System start minus Mic start on the host clock, in nanoseconds.
    public let systemOffsetNanoseconds: Int64
    public var micStart: Double { max(0, -Double(systemOffsetNanoseconds) / 1e9) }
    public var systemStart: Double { max(0, Double(systemOffsetNanoseconds) / 1e9) }
    public var duration: Double {
        max(micStart + Double(micFrames) / Double(micRate), systemStart + Double(systemFrames) / Double(systemRate))
    }
    /// One timeline segment, so position and seeking reuse the channel clock.
    var channel: ScarecrowRecordingAudioChannel {
        .init(name: ScarecrowRecordingMixedAlignment.channelName, segments: [
            .init(number: 1, url: mic.url, duration: duration, byteCount: mic.byteCount,
                  modifiedAt: mic.modifiedAt, expectedSHA256: mic.expectedSHA256,
                  expectedFrames: micFrames, expectedSampleRate: micRate,
                  expectedByteCount: mic.expectedByteCount, verifiedIdentity: mic.verifiedIdentity),
        ])
    }
    func isCurrent() -> Bool { mic.isCurrent() && system.isCurrent() }
}

/// Whether Mixed playback is offered; a short reason when it is not.
public struct ScarecrowRecordingMixedAvailability: Equatable, Sendable {
    public let mix: ScarecrowRecordingMix?
    public let unavailableReason: String?
    init(mix: ScarecrowRecordingMix) { self.mix = mix; unavailableReason = nil }
    init(reason: String) { mix = nil; unavailableReason = reason }
}

/// Reads the Python-derived `mixed_alignment.json` verdict and binds it to the scanned files.
public enum ScarecrowRecordingMixedAlignment {
    static let channelName = "mixed"
    static let schema = "scarecrow.mixed_alignment.v1"
    public typealias FrameReader = @Sendable (URL) -> (frames: Int64, rate: Int)?
    private static let keys: Set<String> = ["schema", "recording_id", "qualified", "reason", "tolerance_ns",
                                            "max_deviation_ns", "sys_offset_ns", "assets"]
    static let notRecorded = "Mixed timing was not recorded."
    static let changed = "Audio changed after its timing was recorded."
    static let unreadable = "Mixed timing could not be read."
    static let needsBoth = "Mixed needs both Mic and System audio."

    /// User copy for a verdict reason code; unknown codes are unreadable.
    static func reason(_ code: String) -> String? {
        switch code {
        case "segmented": "Mixed is unavailable for recordings in several parts."
        case "missing_source": needsBoth
        case "unaligned": "Mic or System timing is incomplete."
        case "timing_gap": "Mic or System audio has a gap."
        case "drift": "Mic and System timing drifted apart."
        default: nil
        }
    }

    static func availability(session: URL, mic: ScarecrowRecordingAudioChannel?, system: ScarecrowRecordingAudioChannel?,
                             frameReader: FrameReader) -> ScarecrowRecordingMixedAvailability? {
        guard let mic, let system, mic.unavailableReason == nil, system.unavailableReason == nil else {
            return mic == nil || system == nil ? nil : .init(reason: needsBoth)
        }
        guard let url = try? ScarecrowSessionLayout.url(.mixedAlignment, in: session) else {
            return .init(reason: unreadable)
        }
        guard FileManager.default.fileExists(atPath: url.path)
                || (try? url.resourceValues(forKeys: [.isSymbolicLinkKey]))?.isSymbolicLink == true
        else { return .init(reason: notRecorded) }
        guard let verdict = ScarecrowMacRecordingAudioInventory.json(url, limit: 64 * 1024), Set(verdict.keys) == keys,
              verdict["schema"] as? String == schema, let qualified = recordingWireBoolean(verdict["qualified"]) else {
            return .init(reason: unreadable)
        }
        guard qualified else {
            guard let code = verdict["reason"] as? String, let text = reason(code) else { return .init(reason: unreadable) }
            return .init(reason: text)
        }
        guard verdict["reason"] is NSNull, let offset = recordingWireInteger(verdict["sys_offset_ns"]),
              abs(offset) <= 86_400 * 1_000_000_000, let assets = verdict["assets"] as? [[String: Any]], assets.count == 2,
              let micAsset = bound(assets[0], id: "audio", source: "mic"),
              let systemAsset = bound(assets[1], id: "audio_sys", source: "sys") else {
            return .init(reason: unreadable)
        }
        guard mic.segments.count == 1, system.segments.count == 1,
              let micSegment = mic.segments.first, let systemSegment = system.segments.first,
              micSegment.url.deletingPathExtension().lastPathComponent == "audio",
              systemSegment.url.deletingPathExtension().lastPathComponent == "audio_sys",
              micSegment.expectedSHA256 != nil, systemSegment.expectedSHA256 != nil,
              micSegment.expectedFrames != nil, systemSegment.expectedFrames != nil,
              micSegment.expectedSampleRate != nil, systemSegment.expectedSampleRate != nil,
              let micFile = frameReader(micSegment.url), let systemFile = frameReader(systemSegment.url),
              micFile.frames == micAsset.frames, micFile.rate == micAsset.rate,
              systemFile.frames == systemAsset.frames, systemFile.rate == systemAsset.rate else {
            return .init(reason: changed)
        }
        return .init(mix: .init(mic: micSegment, system: systemSegment, micFrames: micAsset.frames, micRate: micAsset.rate,
                                systemFrames: systemAsset.frames, systemRate: systemAsset.rate,
                                systemOffsetNanoseconds: Int64(offset)))
    }

    private static func bound(_ asset: [String: Any], id: String, source: String) -> (frames: Int64, rate: Int)? {
        guard Set(asset.keys) == ["audio_asset_id", "source", "sample_rate", "written_frames", "monotonic_start_ns"],
              asset["audio_asset_id"] as? String == id, asset["source"] as? String == source,
              let rate = recordingWireInteger(asset["sample_rate"]), rate > 0,
              let frames = recordingWireInteger(asset["written_frames"]), frames > 0,
              recordingWireInteger(asset["monotonic_start_ns"]) != nil else { return nil }
        return (Int64(frames), rate)
    }

    public static func audioFrames(_ url: URL) -> (frames: Int64, rate: Int)? {
        guard let file = try? AVAudioFile(forReading: url), let rate = Int(exactly: file.fileFormat.sampleRate), rate > 0
        else { return nil }
        return (file.length, rate)
    }

    /// Two audio tracks on one timeline, the later source inserted at its offset.
    @MainActor static func composition(_ mix: ScarecrowRecordingMix) async throws -> AVMutableComposition {
        let composition = AVMutableComposition()
        let offset = CMTime(value: abs(mix.systemOffsetNanoseconds), timescale: 1_000_000_000)
        for (segment, later) in [(mix.mic, mix.systemOffsetNanoseconds < 0), (mix.system, mix.systemOffsetNanoseconds > 0)] {
            let asset = AVURLAsset(url: segment.url)
            guard let source = try await asset.loadTracks(withMediaType: .audio).first,
                  let track = composition.addMutableTrack(withMediaType: .audio, preferredTrackID: kCMPersistentTrackID_Invalid)
            else { throw CocoaError(.fileReadCorruptFile) }
            let range = try await source.load(.timeRange)
            try track.insertTimeRange(range, of: source, at: later ? offset : .zero)
        }
        return composition
    }
}
