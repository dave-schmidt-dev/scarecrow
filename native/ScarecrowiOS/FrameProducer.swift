import Foundation

/// Pure framing core for the iPhone capture client.
///
/// Deliberately imports only `Foundation`: no AVFoundation, no hardware, no
/// singletons touched at import time.  This mirrors the discipline the native
/// contract table already demands ("no hardware initialization during import")
/// and the split `scarecrow/live_processing.py` uses on the Python side — the
/// decisions are a pure function of (samples, host timestamp), so every rule
/// below is testable on a simulator with no microphone grant.
///
/// The audio callback calls `ingest` and nothing else.  It never allocates a
/// writer, never blocks, and never formats a log line.

/// One mono, near-field PCM frame.  There is no `far` member: the iPhone has no
/// Process Tap and no system-audio source, and v1 settles this by making the
/// phone its own producer rather than a second source in a Mac session.
public struct PCMFrame: Equatable, Sendable {
    /// Increments whenever continuity is broken (pause/resume, interruption,
    /// route change, dropped hardware buffers).  Never reused.
    public let epoch: Int
    /// Zero for the first frame of an epoch, +1 per frame thereafter.
    public let sequence: Int
    /// Monotonic host-clock time of *sample zero* of this frame.  Producer-local
    /// by contract: an iPhone clock is never comparable to a Mac clock.
    public let timestampNS: UInt64
    public let sampleRate: Int
    public let samples: [Int16]

    public var sampleCount: Int { samples.count }

    /// Duration in nanoseconds, by the same integer rule the contract uses for
    /// the expected next timestamp.
    public var durationNS: UInt64 {
        UInt64(samples.count) * 1_000_000_000 / UInt64(sampleRate)
    }
}

/// Why continuity was broken.  Carried into the JSONL so a gap in the recording
/// is explained rather than merely visible.
public enum DiscontinuityReason: String, Equatable, Sendable {
    case interruptionBegan = "interruption_began"
    case interruptionEnded = "interruption_ended"
    case mediaServicesReset = "media_services_reset"
    case routeChange = "route_change"
    case pause = "pause"
    case resume = "resume"
    case hardwareGap = "hardware_gap"
}

public struct Discontinuity: Equatable, Sendable {
    public let epoch: Int
    public let previousEpoch: Int
    public let reason: DiscontinuityReason
    /// Frames the producer believes were lost, when it can tell.  `nil` when the
    /// gap is not measurable (an explicit pause, for instance).
    public let estimatedLostSamples: Int?
}

/// What one `ingest` produced.  Returned rather than published so the caller —
/// not the audio callback — decides where it goes.
public struct FrameProduction: Equatable, Sendable {
    public let frames: [PCMFrame]
    public let discontinuity: Discontinuity?
}

public struct FrameProducerConfiguration: Equatable, Sendable {
    public let sampleRate: Int
    public let frameSamples: Int
    /// Tolerated deviation between the host timestamp we were handed and the one
    /// implied by the samples we have already seen.  The session contract's own
    /// figure is integer rounding plus 125,000 ns; anything larger is a real gap,
    /// not jitter, and is reported rather than smoothed over.
    public let toleranceNS: UInt64

    public init(sampleRate: Int = 16_000, frameSamples: Int = 320, toleranceNS: UInt64 = 125_000) {
        precondition(sampleRate > 0, "sample rate must be positive")
        precondition(frameSamples > 0, "frame size must be positive")
        precondition(
            frameSamples * 1_000 / sampleRate <= 20,
            "a frame may carry no more than 20 ms of audio"
        )
        self.sampleRate = sampleRate
        self.frameSamples = frameSamples
        self.toleranceNS = toleranceNS
    }
}

/// Turns ragged hardware buffers into contract-shaped frames.
///
/// A value type on purpose: the caller owns it, one owner at a time, and there
/// is no shared mutable state to race on. Ownership of the frames it returns is
/// equally singular — this is the same "exactly one owner" rule INV-2 applies to
/// a file handle, applied one step earlier in the chain.
public struct FrameProducer {
    public let configuration: FrameProducerConfiguration

    private var epoch: Int = 0
    private var sequence: Int = 0
    /// Samples seen but not yet emitted as a whole frame.
    private var carry: [Int16] = []
    /// Host time of `carry`'s first sample; the anchor every emitted timestamp
    /// is derived from, so rounding error cannot accumulate frame over frame.
    private var carryAnchorNS: UInt64?
    /// Host time immediately after the last sample handed to us.
    private var expectedNextNS: UInt64?

    public init(configuration: FrameProducerConfiguration = FrameProducerConfiguration()) {
        self.configuration = configuration
    }

    public var currentEpoch: Int { epoch }
    public var pendingSampleCount: Int { carry.count }

    /// Feed one hardware buffer.  Returns whole frames plus, if continuity broke,
    /// the discontinuity that explains the seam.
    ///
    /// A gap is never padded with silence and never quietly stitched: the
    /// contract's words are "a frame sequence gap is a discontinuity, not an
    /// invitation to guess or pad samples", and guessed samples are worse than a
    /// declared gap because they are indistinguishable from real audio later.
    public mutating func ingest(samples: [Int16], hostTimestampNS: UInt64) -> FrameProduction {
        guard !samples.isEmpty else {
            return FrameProduction(frames: [], discontinuity: nil)
        }

        var emitted: [PCMFrame] = []
        var discontinuity: Discontinuity?

        if let expected = expectedNextNS, deviation(expected, hostTimestampNS) > configuration.toleranceNS {
            let lost = estimatedLostSamples(expected: expected, actual: hostTimestampNS)
            emitted.append(contentsOf: flushCarryAsShortFrame())
            discontinuity = breakEpoch(reason: .hardwareGap, estimatedLostSamples: lost)
        }

        if carry.isEmpty {
            carryAnchorNS = hostTimestampNS
        }
        carry.append(contentsOf: samples)
        expectedNextNS = hostTimestampNS &+ nanoseconds(forSamples: samples.count)

        emitted.append(contentsOf: drainWholeFrames())
        return FrameProduction(frames: emitted, discontinuity: discontinuity)
    }

    /// Break continuity for a reason the producer cannot infer from timestamps —
    /// an interruption, a route change, an explicit pause.  Any partial frame is
    /// flushed first so no captured audio is discarded to tidy a boundary.
    public mutating func markDiscontinuity(reason: DiscontinuityReason) -> FrameProduction {
        let flushed = flushCarryAsShortFrame()
        let discontinuity = breakEpoch(reason: reason, estimatedLostSamples: nil)
        expectedNextNS = nil
        return FrameProduction(frames: flushed, discontinuity: discontinuity)
    }

    /// End of capture: emit whatever partial frame remains.  A short trailing
    /// frame is legal (the contract caps a frame at 20 ms, it does not require
    /// exactly 20 ms); silently dropping it would be data loss at the tail,
    /// which is the specific failure INV-1 exists to prevent.
    public mutating func finish() -> [PCMFrame] {
        let flushed = flushCarryAsShortFrame()
        expectedNextNS = nil
        return flushed
    }

    // MARK: - Internals

    private mutating func drainWholeFrames() -> [PCMFrame] {
        var frames: [PCMFrame] = []
        while carry.count >= configuration.frameSamples {
            let chunk = Array(carry.prefix(configuration.frameSamples))
            carry.removeFirst(configuration.frameSamples)
            frames.append(makeFrame(samples: chunk))
        }
        if carry.isEmpty {
            carryAnchorNS = nil
        }
        return frames
    }

    private mutating func flushCarryAsShortFrame() -> [PCMFrame] {
        guard !carry.isEmpty else { return [] }
        let chunk = carry
        carry.removeAll(keepingCapacity: true)
        let frame = makeFrame(samples: chunk)
        carryAnchorNS = nil
        return [frame]
    }

    private mutating func makeFrame(samples: [Int16]) -> PCMFrame {
        let anchor = carryAnchorNS ?? expectedNextNS ?? 0
        let frame = PCMFrame(
            epoch: epoch,
            sequence: sequence,
            timestampNS: anchor,
            sampleRate: configuration.sampleRate,
            samples: samples
        )
        sequence += 1
        carryAnchorNS = anchor &+ nanoseconds(forSamples: samples.count)
        return frame
    }

    private mutating func breakEpoch(
        reason: DiscontinuityReason,
        estimatedLostSamples: Int?
    ) -> Discontinuity {
        let previous = epoch
        epoch += 1
        sequence = 0
        carryAnchorNS = nil
        return Discontinuity(
            epoch: epoch,
            previousEpoch: previous,
            reason: reason,
            estimatedLostSamples: estimatedLostSamples
        )
    }

    private func nanoseconds(forSamples count: Int) -> UInt64 {
        UInt64(count) * 1_000_000_000 / UInt64(configuration.sampleRate)
    }

    private func deviation(_ a: UInt64, _ b: UInt64) -> UInt64 {
        a > b ? a - b : b - a
    }

    private func estimatedLostSamples(expected: UInt64, actual: UInt64) -> Int? {
        guard actual > expected else { return nil }
        let gapNS = actual - expected
        return Int(gapNS * UInt64(configuration.sampleRate) / 1_000_000_000)
    }
}
