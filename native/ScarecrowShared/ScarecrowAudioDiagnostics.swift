import Foundation
import os

/// Why a realtime audio buffer never reached the encoder.
///
/// This exists because the handoff used to answer the question with a `Bool`
/// that every caller discarded. A dropped buffer then looked exactly like
/// silence: no crash, no error, and a well-formed WAV containing nothing.
public enum ScarecrowTapRejection: String, CaseIterable, Sendable {
    /// The buffer carried no float channel data -- wrong format, not a drop.
    case noChannelData = "no_channel_data"
    /// Zero frames. Normal at the very start of a stream; suspicious in bulk.
    case emptyBuffer = "empty_buffer"
    /// More frames than the ring slot holds. `bufferSize:` is advisory, so a
    /// device can and does hand over more than it was asked for.
    case framesExceedCapacity = "frames_exceed_capacity"
    /// More channels than the ring slot holds.
    case channelsExceedCapacity = "channels_exceed_capacity"
    /// Every slot was still owned by the drain. Genuine backpressure.
    case queueFull = "queue_full"
}

/// A snapshot of what the microphone tap actually did.
///
/// Held by value so it can leave the lock, and `Equatable` so a test can assert
/// on the whole shape rather than field by field.
public struct ScarecrowTapStats: Equatable, Sendable {
    public var delivered = 0
    public var accepted = 0
    public var rejections: [ScarecrowTapRejection: Int] = [:]
    public var largestFrameCount = 0
    public var largestChannelCount = 0
    public var lastSampleRate: Double = 0

    public init() {}

    public var rejected: Int { rejections.values.reduce(0, +) }

    /// A single line dense enough to diagnose an empty capture from one look:
    /// whether the tap fired at all, whether anything was accepted, and if not,
    /// which specific limit rejected it.
    public var summary: String {
        let reasons = ScarecrowTapRejection.allCases
            .compactMap { reason -> String? in
                guard let count = rejections[reason], count > 0 else { return nil }
                return "\(reason.rawValue)=\(count)"
            }
            .joined(separator: " ")
        var line = "delivered=\(delivered) accepted=\(accepted) rejected=\(rejected)"
        line += " maxFrames=\(largestFrameCount) maxChannels=\(largestChannelCount)"
        line += " sampleRate=\(lastSampleRate)"
        if !reasons.isEmpty { line += " [\(reasons)]" }
        return line
    }
}

/// Counters the microphone tap may touch.
///
/// The tap block runs on AVFAudio's realtime thread, where a file write or an
/// `NSLock` is a priority-inversion hazard: the audio thread can be made to
/// wait on a lower-priority thread holding the lock, and the result is a
/// dropout. So the realtime side only bumps counters behind an unfair lock, and
/// the drain queue -- an ordinary serial queue -- is what turns them into log
/// lines.
public final class ScarecrowTapCounters: Sendable {
    private let state = OSAllocatedUnfairLock(initialState: ScarecrowTapStats())

    public init() {}

    /// Called from the realtime thread. Allocation-free once the rejection
    /// dictionary has seen each key at least once.
    public func record(
        rejection: ScarecrowTapRejection?,
        frameCount: Int,
        channelCount: Int,
        sampleRate: Double
    ) {
        state.withLock { stats in
            stats.delivered += 1
            if let rejection {
                stats.rejections[rejection, default: 0] += 1
            } else {
                stats.accepted += 1
            }
            stats.largestFrameCount = max(stats.largestFrameCount, frameCount)
            stats.largestChannelCount = max(stats.largestChannelCount, channelCount)
            stats.lastSampleRate = sampleRate
        }
    }

    public func snapshot() -> ScarecrowTapStats { state.withLock { $0 } }

    public func reset() { state.withLock { $0 = ScarecrowTapStats() } }

    /// Emit the snapshot from a thread that is allowed to block.
    ///
    /// Any rejection at all is a warning, not an info: a rejected buffer is
    /// audio the user spoke and the file will never contain.
    public func report(_ context: String, log: ScarecrowLog = .shared) {
        let stats = snapshot()
        guard stats.delivered > 0 else {
            log.warning(ScarecrowLogCategory.audio, "\(context) tap delivered no buffers at all")
            return
        }
        let level: ScarecrowLogLevel = stats.rejected > 0 ? .warning : .info
        log.log(level, ScarecrowLogCategory.audio, "\(context) \(stats.summary)")
    }
}
