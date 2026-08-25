@preconcurrency import AVFoundation
import Foundation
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
func scarecrowTapBlock(handoff: ScarecrowPCMBufferHandoff) -> AVAudioNodeTapBlock {
    let seen = ScarecrowDiagCounter()
    return { buffer, _ in
        let accepted = handoff.copyFromTap(buffer)
        let n = seen.next()
        if n <= 3 || n % 200 == 0 {
            scarecrowDiag("tap #\(n) frames=\(buffer.frameLength) sr=\(buffer.format.sampleRate) ch=\(buffer.format.channelCount) fcd=\(buffer.floatChannelData != nil) accepted=\(accepted)")
        }
    }
}

/// TEMPORARY diagnostics for the empty-WAV investigation. Remove with the fix.
func scarecrowDiag(_ message: String) {
    FileHandle.standardError.write(Data("[scarecrow] \(message)\n".utf8))
}

final class ScarecrowDiagCounter: @unchecked Sendable {
    private let lock = NSLock()
    private var count = 0
    func next() -> Int { lock.withLock { count += 1; return count } }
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

    /// Touched only on `queue`.
    private var writer: ScarecrowWAVWriter?
    /// TEMPORARY diagnostics counter for the empty-WAV investigation.
    private var diagConversions = 0
    private var converter: AVAudioConverter?
    private var analysisInput: AsyncStream<AnalyzerInput>.Continuation?
    /// Touched only by the owning engine, on the main actor.
    private var timer: DispatchSourceTimer?

    init(
        handoff: ScarecrowPCMBufferHandoff,
        onPeak: @escaping @Sendable (Double) -> Void,
        onFailure: @escaping @Sendable (String) -> Void
    ) {
        self.handoff = handoff
        self.onPeak = onPeak
        self.onFailure = onFailure
    }

    /// Hands the open writer over and starts the drain timer. The writer is not
    /// touched off `queue` again by anyone, including the caller.
    func start(writer: ScarecrowWAVWriter) {
        queue.sync { self.writer = writer }
        let timer = DispatchSource.makeTimerSource(queue: queue)
        timer.schedule(deadline: .now(), repeating: .milliseconds(10), leeway: .milliseconds(3))
        timer.setEventHandler { [weak self] in self?.drainAvailableFrames() }
        timer.resume()
        self.timer = timer
    }

    /// Publishes the analyzer continuation on `queue` so the assignment cannot
    /// race the yield. Frames drained before this arrives are dropped, exactly
    /// as they were before the analyzer stream existed.
    func setAnalysisInput(_ continuation: AsyncStream<AnalyzerInput>.Continuation) {
        queue.async { self.analysisInput = continuation }
    }

    /// Finalization is serial and does not return until the WAV is durably
    /// closed: drain every pending frame, patch and fsync, then clear the
    /// marker, then end the analyzer input.
    func finish(clearingMarkerAt marker: URL) {
        timer?.cancel()
        timer = nil
        queue.sync {
            self.drainAvailableFrames(reportingFailures: false)
            do {
                try self.writer?.closeDurably()
                self.writer = nil
                try FileManager.default.removeItem(at: marker)
            } catch {
                self.onFailure("WAV could not be durably closed: \(error.localizedDescription)")
            }
            self.analysisInput?.finish()
            self.analysisInput = nil
        }
    }

    /// The queue's only entry point. The precondition pins the invariant this
    /// type exists to hold: the drain never runs anywhere else.
    func drainAvailableFrames(reportingFailures: Bool = true) {
        dispatchPrecondition(condition: .onQueue(queue))
        while let frame = handoff.dequeue() {
            defer { handoff.release(frame) }
            do {
                try convertAndFanOut(frame)
            } catch {
                scarecrowDiag("drain error: \(error)")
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
        diagConversions += 1
        if diagConversions <= 3 || diagConversions % 200 == 0 {
            scarecrowDiag("convert #\(diagConversions) in=\(frame.frameCount)@\(frame.sampleRate) out=\(converted.frameLength) status=\(status.rawValue) writer=\(writer != nil)")
        }
        try writer?.append(pointer)
        onPeak(peakHold.observe(samples: pointer))
        analysisInput?.yield(AnalyzerInput(buffer: converted, bufferStartTime: nil))
    }
}
