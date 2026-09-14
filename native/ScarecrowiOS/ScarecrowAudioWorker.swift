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
    private var analysisInput: AsyncStream<AnalyzerInput>.Continuation?
    /// Touched only by the owning engine, on the main actor.
    private var timer: DispatchSourceTimer?

    init(
        handoff: ScarecrowPCMBufferHandoff,
        counters: ScarecrowTapCounters,
        onPeak: @escaping @Sendable (Double) -> Void,
        onFailure: @escaping @Sendable (String) -> Void
    ) {
        self.handoff = handoff
        self.counters = counters
        self.onPeak = onPeak
        self.onFailure = onFailure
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

    /// Finalization is serial and does not return until the WAV is durably
    /// closed: drain every pending frame, patch and fsync, then clear the
    /// marker, then end the analyzer input.
    func finish(clearingMarkerAt marker: URL) {
        timer?.cancel()
        timer = nil
        queue.sync {
            self.drainAvailableFrames(reportingFailures: false)
            // Report before closing: this is the line that explains an empty
            // WAV without another device round trip. A capture that wrote no
            // samples is a failure even though nothing threw.
            self.counters.report("session end")
            let level: ScarecrowLogLevel = self.writtenSamples == 0 ? .error : .info
            ScarecrowLog.shared.log(
                level,
                ScarecrowLogCategory.audio,
                "worker finished converted=\(self.convertedFrames) samplesWritten=\(self.writtenSamples)"
            )
            do {
                try self.writer?.closeDurably()
                self.writer = nil
                if self.writtenSamples == 0 {
                    // A capture that wrote no samples is a failure even though
                    // nothing threw. Leaving the marker is what stops a
                    // structurally valid, audio-free WAV from reaching the
                    // outbox as a finished recording -- the 44-byte package
                    // that was uploaded looked complete to every layer above
                    // this one. The file goes in front of recovery instead.
                    //
                    // onFailure hops to main, which is blocked inside stop()
                    // until this returns, so .failed lands after .finished
                    // rather than being overwritten by it.
                    self.onFailure(
                        "Recorded no audio. \(self.counters.snapshot().summary)"
                    )
                } else {
                    try FileManager.default.removeItem(at: marker)
                }
            } catch {
                ScarecrowLog.shared.error(
                    ScarecrowLogCategory.audio,
                    "durable close failed: \(error)"
                )
                self.onFailure("WAV could not be durably closed: \(error.localizedDescription)")
            }
            self.analysisInput?.finish()
            self.analysisInput = nil
            ScarecrowLog.shared.flush()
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
        if drainTicks % 500 == 0 { counters.report("in flight") }
        while let frame = handoff.dequeue() {
            defer { handoff.release(frame) }
            do {
                try convertAndFanOut(frame)
            } catch {
                ScarecrowLog.shared.error(
                    ScarecrowLogCategory.audio,
                    "conversion threw at frame \(convertedFrames): \(error)"
                )
                guard reportingFailures else { continue }
                onFailure("Audio conversion failed: \(error.localizedDescription)")
                return
            }
        }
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
        writtenSamples += pointer.count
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
        try writer?.append(pointer)
        onPeak(peakHold.observe(samples: pointer))
        analysisInput?.yield(AnalyzerInput(buffer: converted, bufferStartTime: nil))
    }
}
