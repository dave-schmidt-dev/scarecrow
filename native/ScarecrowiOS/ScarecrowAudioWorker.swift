@preconcurrency import AVFoundation
import Foundation
import ScarecrowShared
import Speech

/// Re-establishes main-actor isolation on the main queue, preserving FIFO order.
///
/// A closure formed inside `ScarecrowSpeechEngine` inherits its `@MainActor`
/// isolation. When such a closure is handed to Dispatch and run on a private
/// queue, the Swift 6 runtime executor check traps. Off-main code must hop
/// explicitly through this function instead of forming a main-actor closure.
func scarecrowOnMain(_ body: @escaping @Sendable @MainActor () -> Void) {
    DispatchQueue.main.async { MainActor.assumeIsolated { body() } }
}

/// Builds the AVAudioEngine input-tap block outside any actor context.
///
/// The same hazard as `scarecrowOnMain`, reached by a different route: a tap
/// block written inline inside `ScarecrowSpeechEngine.installInputTap()`
/// inherits `@MainActor` even when it captures no `self`, because isolation
/// inheritance is lexical. AVFAudio then calls it on its realtime messenger
/// queue and the executor check traps on the first buffer. Forming it here,
/// where there is no enclosing isolation to inherit, is the fix.
func scarecrowTapBlock(
    handoff: ScarecrowPCMBufferHandoff,
    counters: ScarecrowTapCounters
) -> AVAudioNodeTapBlock {
    { buffer, _ in
        // Counters only. This runs on AVFAudio's realtime thread, where a file
        // write or a contended lock can stall the audio callback; the drain
        // queue turns these into log lines where blocking is allowed.
        counters.record(
            rejection: handoff.copyFromTap(buffer),
            frameCount: Int(buffer.frameLength),
            channelCount: Int(buffer.format.channelCount),
            sampleRate: buffer.format.sampleRate
        )
    }
}

/// The microphone drain path, isolated to its own serial queue and nothing else.
///
/// This type is deliberately not actor-isolated and holds no reference to the
/// engine: conversion, WAV I/O, peak metering, and the analyzer yield are then
/// compile-time barred from touching main-actor state. Results leave through
/// the two `@Sendable` sinks, which are responsible for their own main hop.
final class ScarecrowAudioWorker: @unchecked Sendable {
    private let handoff: ScarecrowPCMBufferHandoff
    private let queue = DispatchQueue(label: "com.zerodelta.scarecrow.ios.audio-worker", qos: .userInitiated)
    private let peakHold = ScarecrowPeakHold()
    private let onPeak: @Sendable (Double) -> Void
    private let onFailure: @Sendable (String) -> Void
    /// Running total of tap buffers that held audio but were rejected. Called
    /// from `queue` only when the total grows, at the ~5 s report cadence.
    private let onDroppedBuffers: @Sendable (Int) -> Void
    /// Reports newly written audio frames (advancing frame count in 16 kHz space).
    private let onAdvancingFrames: (@Sendable (Int) -> Void)?
    private let onAnalysisInputDropped: @Sendable () -> Void
    private let markAnalysisInputDropped: @Sendable () -> Void
    /// Touched only on `queue`.
    private var reportedDroppedBuffers = 0
    private var analysisInputWasDropped = false

    /// Counters the realtime tap writes and this queue reports. Shared with the
    /// tap block the engine installs, which is why it is injected rather than
    /// created here -- the tap exists before the worker does.
    private let counters: ScarecrowTapCounters

    /// Touched only on `queue`.
    private var writer: ScarecrowWAVWriter?
    private var converter: AVAudioConverter?
    private var convertedFrames = 0
    private var writtenSamples = 0
    private var preexistingSamples = 0
    private var drainTicks = 0
    private struct TerminalFailure {
        let reason: String
        var reported: Bool
    }
    private var terminalFailure: TerminalFailure?
    private var finishOutcome: ScarecrowSpeechCloseOutcome.AudioAcknowledgement?
    private let logger: ScarecrowLog
    private let closeWriter: @Sendable (ScarecrowWAVWriter) throws -> Void
    private var analysisInput: AsyncStream<AnalyzerInput>.Continuation?
    /// Touched only by the owning engine, on the main actor.
    private var timer: DispatchSourceTimer?

    init(
        handoff: ScarecrowPCMBufferHandoff,
        counters: ScarecrowTapCounters,
        onPeak: @escaping @Sendable (Double) -> Void,
        onFailure: @escaping @Sendable (String) -> Void,
        onDroppedBuffers: @escaping @Sendable (Int) -> Void = { _ in },
        onAdvancingFrames: (@Sendable (Int) -> Void)? = nil,
        onAnalysisInputDropped: @escaping @Sendable () -> Void = {},
        markAnalysisInputDropped: @escaping @Sendable () -> Void = {},
        closeWriter: @escaping @Sendable (ScarecrowWAVWriter) throws -> Void = { try $0.closeDurably() },
        logger: ScarecrowLog = .shared
    ) {
        self.handoff = handoff
        self.counters = counters
        self.onPeak = onPeak
        self.onFailure = onFailure
        self.onDroppedBuffers = onDroppedBuffers
        self.onAdvancingFrames = onAdvancingFrames
        self.onAnalysisInputDropped = onAnalysisInputDropped
        self.markAnalysisInputDropped = markAnalysisInputDropped
        self.closeWriter = closeWriter
        self.logger = logger
    }

    /// Hands the open writer over and starts the drain timer. The writer is not
    /// touched off `queue` again by anyone, including the caller.
    func start(writer: ScarecrowWAVWriter) {
        queue.sync {
            self.writer = writer
            self.convertedFrames = 0
            self.writtenSamples = 0
            self.preexistingSamples = writer.preexistingSampleCount
            self.drainTicks = 0
            self.terminalFailure = nil
            self.finishOutcome = nil
            self.reportedDroppedBuffers = 0
            self.analysisInputWasDropped = false
        }
        counters.reset()
        ScarecrowLog.shared.info(ScarecrowLogCategory.audio, "worker started, drain timer at 10ms")
        let timer = DispatchSource.makeTimerSource(queue: queue)
        timer.schedule(deadline: .now(), repeating: .milliseconds(10), leeway: .milliseconds(3))
        timer.setEventHandler { [weak self] in self?.drainAvailableFrames() }
        timer.resume()
        self.timer = timer
    }

    /// Publishes the analyzer continuation before `start` arms the drain
    /// timer. Synchronous queue ownership makes the setup order explicit: no
    /// frame can be written to the WAV before it has an analyzer destination.
    func setAnalysisInput(_ continuation: AsyncStream<AnalyzerInput>.Continuation) {
        queue.sync { self.analysisInput = continuation }
    }

    /// Returns the exact WAV timeline represented by frames the worker
    /// durably converted. It remains meaningful for a zero-length capture.
    func capturedAudioRange() -> ScarecrowSpeechAudioRange {
        queue.sync {
            let startSeconds = Double(preexistingSamples) / 16_000
            return .init(
                startSeconds: startSeconds,
                endSeconds: startSeconds + Double(writtenSamples) / 16_000)
        }
    }

    /// Returns the durable WAV duration that existed before this worker began
    /// appending. Speech only sees the newly appended range after recovery, so
    /// callers need this seam to describe the earlier, uncovered prefix.
    func preResumeCaptureOffsetSeconds() -> Double {
        queue.sync { Double(preexistingSamples) / 16_000 }
    }

    func capturedSampleFrameCount() -> Int64 {
        queue.sync { Int64(preexistingSamples + writtenSamples) }
    }

    func hasCompleteAnalysisInput() -> Bool {
        queue.sync { !analysisInputWasDropped }
    }

    /// Serial barrier used after removing the microphone tap and before the
    /// handoff slots are resized for a new route.
    func drainPendingFramesForReconfiguration() {
        queue.sync { drainAvailableFrames(reportingFailures: false) }
    }

    /// Serial finalization drains pending frames, attempts WAV patch/fsync,
    /// and ends analyzer input. Enrollment retains the marker until its durable
    /// intent, assets and journal are committed, then retires that evidence.
    @discardableResult
    func finish(clearingMarkerAt marker: URL) -> ScarecrowSpeechCloseOutcome.AudioAcknowledgement {
        timer?.cancel()
        timer = nil
        return queue.sync {
            if let finishOutcome { return finishOutcome }
            drainAvailableFrames(reportingFailures: false)
            defer {
                analysisInput?.finish()
                analysisInput = nil
            }
            let outcome: ScarecrowSpeechCloseOutcome.AudioAcknowledgement
            var durableCloseFailed = false
            if let writer {
                do {
                    try closeWriter(writer)
                    self.writer = nil
                    if let terminalFailure {
                        outcome = .failed(reason: terminalFailure.reason)
                    } else if writtenSamples + preexistingSamples == 0 {
                        outcome = .zeroSamples
                    } else {
                        // The enrollment transaction retires recovery evidence,
                        // after its finalized intent is durable.
                        outcome = .durablyClosed
                    }
                } catch {
                    durableCloseFailed = true
                    outcome = .failed(reason: error.localizedDescription)
                }
            } else {
                outcome = .unavailable
            }
            finishOutcome = outcome
            counters.report("session end")
            let outcomeName: String
            switch outcome {
            case .durablyClosed: outcomeName = "durably_closed"
            case .zeroSamples: outcomeName = "zero_samples"
            case .failed: outcomeName = durableCloseFailed ? "close_failed" : "conversion_failed"
            case .unavailable: outcomeName = "unavailable"
            }
            logger.log(outcome == .durablyClosed ? .info : .error,
                ScarecrowLogCategory.audio,
                "worker finished converted=\(convertedFrames) samplesWritten=\(writtenSamples) outcome=\(outcomeName)")
            logger.flush()
            switch outcome {
            case .durablyClosed:
                break
            case .zeroSamples:
                onFailure("Recorded no audio. \(counters.snapshot().summary)")
            case .failed(let reason):
                if durableCloseFailed {
                    onFailure("WAV could not be durably closed: \(reason)")
                } else if terminalFailure?.reported == false {
                    onFailure(reason)
                    terminalFailure?.reported = true
                }
            case .unavailable:
                onFailure("Audio close acknowledgement is unavailable.")
            }
            return outcome
        }
    }

    /// The queue's only entry point. The precondition pins the invariant this
    /// type exists to hold: the drain never runs anywhere else.
    func drainAvailableFrames(reportingFailures: Bool = true) {
        dispatchPrecondition(condition: .onQueue(queue))
        drainTicks += 1
        // ~5s at the 10ms timer. Cheap enough to leave on permanently, and it
        // is what turns "the recording was silent" into a specific reason
        // while the session is still running.
        if drainTicks % 500 == 0 {
            counters.report("in flight")
            reportDroppedBuffers()
        }
        while let frame = handoff.dequeue() {
            defer { handoff.release(frame) }
            do {
                try convertAndFanOut(frame)
            } catch {
                ScarecrowLog.shared.error(
                    ScarecrowLogCategory.audio,
                    "conversion threw at frame \(convertedFrames): \(error)"
                )
                if terminalFailure == nil {
                    terminalFailure = .init(reason: "Audio conversion failed: \(error.localizedDescription)", reported: false)
                }
                guard reportingFailures else { continue }
                if let failure = terminalFailure, !failure.reported {
                    onFailure(failure.reason)
                    terminalFailure?.reported = true
                }
                return
            }
        }
    }

    /// Surfaces rejected tap buffers beyond the log. Empty buffers are left
    /// out: they are normal at stream start and carry no audio.
    func reportDroppedBuffers() {
        dispatchPrecondition(condition: .onQueue(queue))
        let stats = counters.snapshot()
        let dropped = stats.rejected - stats.rejections[.emptyBuffer, default: 0]
        guard dropped > reportedDroppedBuffers else { return }
        reportedDroppedBuffers = dropped
        onDroppedBuffers(dropped)
    }

    /// Test seam: run one report on the worker's queue.
    func reportDroppedBuffersNow() {
        queue.sync { reportDroppedBuffers() }
    }

    private func convertAndFanOut(_ frame: ScarecrowPCMBufferHandoff.Frame) throws {
        let sourceFormat = AVAudioFormat(commonFormat: .pcmFormatFloat32, sampleRate: frame.sampleRate, channels: AVAudioChannelCount(frame.channelCount), interleaved: false)!
        let source = AVAudioPCMBuffer(pcmFormat: sourceFormat, frameCapacity: AVAudioFrameCount(frame.frameCount))!
        source.frameLength = AVAudioFrameCount(frame.frameCount)
        handoff.withSamples(frame) { samples in
            guard let channels = source.floatChannelData else { return }
            for index in 0..<frame.frameCount {
                for channel in 0..<frame.channelCount { channels[channel][index] = samples[index * frame.channelCount + channel] }
            }
        }
        let outputFormat = AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 16_000, channels: 1, interleaved: false)!
        if converter == nil || converter?.inputFormat != sourceFormat { converter = AVAudioConverter(from: sourceFormat, to: outputFormat) }
        guard let converter else { throw CocoaError(.coderInvalidValue) }
        let capacity = AVAudioFrameCount((Double(frame.frameCount) * 16_000 / frame.sampleRate).rounded(.up) + 32)
        let converted = AVAudioPCMBuffer(pcmFormat: outputFormat, frameCapacity: capacity)!
        let inputState = ScarecrowConverterInputState()
        var conversionError: NSError?
        let status = converter.convert(to: converted, error: &conversionError) { _, status in
            if inputState.wasSupplied { status.pointee = .noDataNow; return nil }
            inputState.wasSupplied = true
            status.pointee = .haveData
            return source
        }
        guard status != .error, let samples = converted.int16ChannelData?[0] else { throw conversionError ?? CocoaError(.coderInvalidValue) }
        let pointer = UnsafeBufferPointer(start: samples, count: Int(converted.frameLength))
        convertedFrames += 1
        // A converter that emits zero output frames is silent by construction,
        // so say so once rather than letting it accumulate into an empty file.
        if pointer.isEmpty {
            ScarecrowLog.shared.warning(
                ScarecrowLogCategory.audio,
                "converter emitted 0 frames from \(frame.frameCount)@\(frame.sampleRate)"
            )
        } else if convertedFrames == 1 {
            ScarecrowLog.shared.info(
                ScarecrowLogCategory.audio,
                "first conversion \(frame.frameCount)@\(frame.sampleRate)x\(frame.channelCount)"
                    + " -> \(pointer.count)@16000 writer=\(writer != nil)"
            )
        }
        guard let writer else { throw CocoaError(.fileNoSuchFile) }
        try writer.append(pointer)
        writtenSamples += pointer.count
        onAdvancingFrames?(pointer.count)
        onPeak(peakHold.observe(samples: pointer))
        guard let analysisInput else { return }
        let startFrame = preexistingSamples + writtenSamples - pointer.count
        let input = AnalyzerInput(
            buffer: converted,
            bufferStartTime: CMTime(value: CMTimeValue(startFrame), timescale: 16_000))
        switch analysisInput.yield(input) {
        case .enqueued(_):
            break
        case .dropped(_), .terminated:
            guard !analysisInputWasDropped else { return }
            analysisInputWasDropped = true
            markAnalysisInputDropped()
            analysisInput.finish()
            self.analysisInput = nil
            onAnalysisInputDropped()
        @unknown default:
            guard !analysisInputWasDropped else { return }
            analysisInputWasDropped = true
            markAnalysisInputDropped()
            analysisInput.finish()
            self.analysisInput = nil
            onAnalysisInputDropped()
        }
    }
}
