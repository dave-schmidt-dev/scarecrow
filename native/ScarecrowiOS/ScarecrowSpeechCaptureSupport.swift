@preconcurrency import AVFoundation
import CoreMedia
import Foundation
import ScarecrowShared
import os
import Speech

/// A time-indexed transcript emitted by the on-device Speech analyzer.
public struct ScarecrowSpeechTranscript: Equatable, Sendable, Identifiable {
    public let id: String
    public let text: String
    public let startSeconds: Double
    public let endSeconds: Double
    public let isFinal: Bool

    public init(text: String, startSeconds: Double, endSeconds: Double, isFinal: Bool) {
        self.id = "\(Int((startSeconds * 1_000).rounded()))-\(Int((endSeconds * 1_000).rounded()))"
        self.text = text
        self.startSeconds = startSeconds
        self.endSeconds = endSeconds
        self.isFinal = isFinal
    }
}

public enum ScarecrowSpeechModelState: Equatable, Sendable {
    case checking
    case downloading(fraction: Double)
    case ready
    case unavailable(message: String)
}

public enum ScarecrowSpeechCaptureState: Equatable, Sendable {
    case idle
    case recording
    case paused
    case finalizing
    case finished
    case failed(message: String)
}

public enum ScarecrowSpeechRecoveryAction: Sendable {
    case resume
    case finalize
    case discard
}

/// Replaces volatile Speech results by their time range, never appending stale text.
final class ScarecrowSpeechTranscriptStore: @unchecked Sendable {
    private let lock = NSLock()
    private var values: [ScarecrowSpeechTranscript] = []

    func replaceVolatile(in range: CMTimeRange) {
        let start = CMTimeGetSeconds(range.start)
        let end = CMTimeGetSeconds(range.end)
        lock.withLock {
            values.removeAll { !$0.isFinal && $0.startSeconds < end && $0.endSeconds > start }
        }
    }

    func apply(_ transcript: ScarecrowSpeechTranscript) -> [ScarecrowSpeechTranscript] {
        lock.withLock {
            values.removeAll {
                !$0.isFinal && $0.startSeconds < transcript.endSeconds && $0.endSeconds > transcript.startSeconds
            }
            if let index = values.firstIndex(where: { $0.id == transcript.id }) {
                values[index] = transcript
            } else {
                values.append(transcript)
            }
            values.sort { $0.startSeconds == $1.startSeconds ? $0.endSeconds < $1.endSeconds : $0.startSeconds < $1.startSeconds }
            return values
        }
    }

    var snapshot: [ScarecrowSpeechTranscript] { lock.withLock { values } }
}

/// A bounded, preallocated handoff from the real-time input tap to the worker.
/// The tap only copies Float32 PCM into these slots; conversion and I/O are elsewhere.
final class ScarecrowPCMBufferHandoff: @unchecked Sendable {
    struct Frame {
        let index: Int
        let frameCount: Int
        let channelCount: Int
        let sampleRate: Double
    }

    private enum SlotState { case free, ready, processing }
    private struct Slot {
        var samples: ContiguousArray<Float>
        var frameCount = 0
        var channelCount = 0
        var sampleRate = 0.0
        var state: SlotState = .free
    }

    /// The tap takes this lock on AVFAudio's realtime thread. An `NSLock` there
    /// can make the audio thread wait on a lower-priority holder (priority
    /// inversion, heard as a dropout); an unfair lock donates priority to the
    /// holder, the same choice `ScarecrowTapCounters` makes.
    private let lock = OSAllocatedUnfairLock()
    private var maximumFrames: Int
    private var maximumChannels: Int
    private var slots: [Slot]
    private var ready: [Int]
    private var readyHead = 0
    private var producerIndex = 0

    init(capacity: Int = 32, maximumFrames: Int = 4_096, maximumChannels: Int = 2) {
        self.maximumFrames = maximumFrames
        self.maximumChannels = maximumChannels
        slots = (0..<capacity).map { _ in Slot(samples: .init(repeating: 0, count: maximumFrames * maximumChannels)) }
        ready = .init(repeating: 0, count: capacity)
    }

    /// Grow the slots so a tap buffer of the given shape fits.
    ///
    /// Sizing the slots at `init` from a guess is what produced the empty
    /// capture: `installTap(bufferSize:)` is a request the engine may ignore,
    /// and `AVAudioSession.setPreferredIOBufferDuration` is only a preference,
    /// so the real delivery size is not knowable until the session is live and
    /// the input format has been read. A device running the 0.1s system
    /// default at 48 kHz hands over 4800 frames, which a 4096-frame slot
    /// rejected on every single callback.
    ///
    /// Only ever grows, and must be called before the tap is installed: it
    /// reallocates the slots, so it is not safe against a running producer.
    func reserve(frames: Int, channels: Int) {
        lock.withLockUnchecked {
            let targetFrames = max(maximumFrames, frames)
            let targetChannels = max(maximumChannels, channels)
            guard targetFrames != maximumFrames || targetChannels != maximumChannels else {
                return
            }
            // Preserve any pending ready frames so concurrent drain or resize does not lose audio
            var pendingFrames: [Slot] = []
            while readyCount > 0 {
                let idx = ready[readyHead]
                readyHead = (readyHead + 1) % ready.count
                readyCount -= 1
                pendingFrames.append(slots[idx])
            }
            maximumFrames = targetFrames
            maximumChannels = targetChannels
            slots = (0..<slots.count).map { i in
                var slot = Slot(samples: .init(repeating: 0, count: targetFrames * targetChannels))
                if i < pendingFrames.count {
                    let old = pendingFrames[i]
                    slot.frameCount = old.frameCount
                    slot.channelCount = old.channelCount
                    slot.sampleRate = old.sampleRate
                    slot.state = .ready
                    let count = min(old.samples.count, slot.samples.count)
                    for s in 0..<count { slot.samples[s] = old.samples[s] }
                }
                return slot
            }
            ready = .init(repeating: 0, count: slots.count)
            readyHead = 0
            readyCount = pendingFrames.count
            for i in 0..<pendingFrames.count {
                ready[i] = i
            }
            producerIndex = pendingFrames.count % slots.count
        }
    }

    /// Whether there are frames currently queued in the handoff buffer.
    public var hasPendingFrames: Bool {
        lock.withLockUnchecked { readyCount > 0 }
    }

    /// The only method called from the AVAudioEngine tap.
    ///
    /// Returns `nil` when the buffer was taken, or the specific reason it was
    /// not. It used to return `Bool`, and the single caller discarded it, so
    /// every rejection reached the encoder as silence and produced a valid WAV
    /// with no audio in it.
    func copyFromTap(_ buffer: AVAudioPCMBuffer) -> ScarecrowTapRejection? {
        guard let channels = buffer.floatChannelData else { return .noChannelData }
        guard buffer.frameLength > 0 else { return .emptyBuffer }
        guard Int(buffer.frameLength) <= maximumFrames else { return .framesExceedCapacity }
        guard Int(buffer.format.channelCount) <= maximumChannels else {
            return .channelsExceedCapacity
        }
        let frameCount = Int(buffer.frameLength)
        let channelCount = Int(buffer.format.channelCount)
        return lock.withLockUnchecked {
            guard slots[producerIndex].state == .free else { return .queueFull }
            let slotIndex = producerIndex
            producerIndex = (producerIndex + 1) % slots.count
            for frame in 0..<frameCount {
                for channel in 0..<channelCount {
                    slots[slotIndex].samples[frame * channelCount + channel] = channels[channel][frame]
                }
            }
            slots[slotIndex].frameCount = frameCount
            slots[slotIndex].channelCount = channelCount
            slots[slotIndex].sampleRate = buffer.format.sampleRate
            slots[slotIndex].state = .ready
            ready[(readyHead + readyCount) % ready.count] = slotIndex
            readyCount += 1
            return nil
        }
    }

    private var readyCount = 0

    func dequeue() -> Frame? {
        lock.withLockUnchecked {
            guard readyCount > 0 else { return nil }
            let index = ready[readyHead]
            readyHead = (readyHead + 1) % ready.count
            readyCount -= 1
            slots[index].state = .processing
            return Frame(index: index, frameCount: slots[index].frameCount, channelCount: slots[index].channelCount, sampleRate: slots[index].sampleRate)
        }
    }

    func withSamples<T>(_ frame: Frame, _ body: (UnsafeBufferPointer<Float>) throws -> T) rethrows -> T {
        try lock.withLockUnchecked {
            precondition(slots[frame.index].state == .processing)
            return try slots[frame.index].samples.withUnsafeBufferPointer(body)
        }
    }

    func release(_ frame: Frame) {
        lock.withLockUnchecked {
            slots[frame.index].frameCount = 0
            slots[frame.index].state = .free
        }
    }

    var frameCapacity: Int { maximumFrames }
    var channelCapacity: Int { maximumChannels }
}

final class ScarecrowPeakHold: @unchecked Sendable {
    private let lock = NSLock()
    private var held = 0.0
    private var updatedAt = Date()

    func observe(samples: UnsafeBufferPointer<Int16>) -> Double {
        let peak = samples.reduce(0.0) { max($0, abs(Double($1)) / Double(Int16.max)) }
        return lock.withLock {
            let now = Date()
            held = max(peak, held * pow(0.55, now.timeIntervalSince(updatedAt)))
            updatedAt = now
            return held
        }
    }
}

final class ScarecrowConverterInputState: @unchecked Sendable {
    var wasSupplied = false
}

/// Serializes lifecycle transitions shared by controls and audio-session events.
final class ScarecrowSpeechLifecycle {
    private(set) var state: ScarecrowSpeechCaptureState = .idle
    private(set) var isUserPaused = false

    func begin() {
        state = .recording
        isUserPaused = false
    }

    func userPause() -> Bool {
        guard state == .recording else { return false }
        state = .paused
        isUserPaused = true
        return true
    }

    func pause() -> Bool {
        guard state == .recording else { return false }
        state = .paused
        return true
    }

    func pauseForRecovery() -> Bool {
        guard state == .recording else { return false }
        state = .paused
        isUserPaused = false
        return true
    }

    func resume() -> Bool {
        guard state == .paused else { return false }
        state = .recording
        isUserPaused = false
        return true
    }

    /// Resumes only if the input actually restarts. A failed restart leaves the
    /// lifecycle paused, so a later Resume can retry and Stop still finalizes,
    /// instead of claiming `.recording` with no microphone attached.
    func resume(restartingInput restart: () throws -> Void) throws -> Bool {
        guard resume() else { return false }
        do {
            try restart()
            return true
        } catch {
            state = .paused
            throw error
        }
    }

    func beginFinalization() -> Bool {
        guard state == .recording || state == .paused else { return false }
        state = .finalizing
        return true
    }

    func finish() {
        state = .finished
        isUserPaused = false
    }

    func routeChanged() -> Bool { state == .recording }
}

/// Translates audio-session notifications into capture lifecycle transitions.
///
/// This deliberately owns no AVAudioEngine state. Keeping the notification
/// policy separate lets the lifecycle be exercised without a microphone while
/// the engine retains ownership of its input tap and failure presentation.
@MainActor
final class ScarecrowSpeechAudioSessionEvents {
    private let lifecycle: ScarecrowSpeechLifecycle
    private var restartAfterInterruption = false

    init(lifecycle: ScarecrowSpeechLifecycle) {
        self.lifecycle = lifecycle
    }

    @discardableResult
    func interruptionBegan(pauseInput: () -> Void) -> Bool {
        guard lifecycle.pause() else { return false }
        // If it was already user-paused, do not auto-restart when interruption ends
        if !lifecycle.isUserPaused {
            restartAfterInterruption = true
        }
        pauseInput()
        return true
    }

    @discardableResult
    func interruptionEnded(
        restartInput: () throws -> Void,
        reportCaptureFailure: (Error) -> Void
    ) -> Bool {
        guard restartAfterInterruption else { return false }
        restartAfterInterruption = false
        guard !lifecycle.isUserPaused else { return false }
        guard lifecycle.resume() else { return false }
        do {
            try restartInput()
            return true
        } catch {
            _ = lifecycle.pauseForRecovery()
            reportCaptureFailure(error)
            return false
        }
    }

    @discardableResult
    func routeChanged(
        reconfigureInput: () throws -> Void,
        reportCaptureFailure: (Error) -> Void
    ) -> Bool {
        guard lifecycle.routeChanged() else { return false }
        do {
            try reconfigureInput()
            return true
        } catch {
            _ = lifecycle.pauseForRecovery()
            reportCaptureFailure(error)
            return false
        }
    }

    /// Records a route event without reconfiguring an already paused capture.
    @discardableResult
    func routeChangedWhilePaused(record: () throws -> Void) rethrows -> Bool {
        guard lifecycle.state == .paused else { return false }
        try record()
        return true
    }
}

/// Writes a RIFF/WAVE header first and patches it only after all PCM is flushed.
final class ScarecrowWAVWriter: @unchecked Sendable {
    private let url: URL
    private var handle: FileHandle?
    private var pcmByteCount: UInt32 = 0
    private let synchronizeFile: @Sendable (FileHandle) throws -> Void
    private(set) var preexistingSampleCount = 0

    init(url: URL, synchronizeFile: @escaping @Sendable (FileHandle) throws -> Void = { try $0.synchronize() }) {
        self.url = url
        self.synchronizeFile = synchronizeFile
    }

    func open(resuming: Bool = false) throws {
        if resuming, FileManager.default.fileExists(atPath: url.path) {
            let attributes = try FileManager.default.attributesOfItem(atPath: url.path)
            let length = (attributes[.size] as? NSNumber)?.uint32Value ?? 0
            guard length >= 44 else { throw CocoaError(.fileReadCorruptFile) }
            pcmByteCount = length - 44
            preexistingSampleCount = Int(pcmByteCount) / MemoryLayout<Int16>.size
            let handle = try FileHandle(forUpdating: url)
            try handle.seekToEnd()
            self.handle = handle
            return
        }
        pcmByteCount = 0
        preexistingSampleCount = 0
        FileManager.default.createFile(atPath: url.path, contents: nil)
        let handle = try FileHandle(forWritingTo: url)
        self.handle = handle
        try handle.write(contentsOf: Data(repeating: 0, count: 44))
    }

    func append(_ samples: UnsafeBufferPointer<Int16>) throws {
        guard let handle else { throw CocoaError(.fileNoSuchFile) }
        let data = Data(bytes: samples.baseAddress!, count: samples.count * MemoryLayout<Int16>.size)
        try handle.write(contentsOf: data)
        pcmByteCount += UInt32(data.count)
    }

    func closeDurably() throws {
        guard let handle else { return }
        try handle.seek(toOffset: 0)
        try handle.write(contentsOf: wavHeader(dataByteCount: pcmByteCount))
        try synchronizeFile(handle)
        try handle.close()
        self.handle = nil
    }

    static func finalizeIncompleteWAV(at url: URL) throws {
        let attributes = try FileManager.default.attributesOfItem(atPath: url.path)
        let length = (attributes[.size] as? NSNumber)?.uint32Value ?? 0
        guard length >= 44 else { throw CocoaError(.fileReadCorruptFile) }
        guard length > 44 else {
            throw CocoaError(.fileReadCorruptFile, userInfo: [NSLocalizedDescriptionKey:
                "Recording has no audio. Choose Resume to record audio, or Discard to remove this empty recording."])
        }
        let writer = ScarecrowWAVWriter(url: url)
        writer.pcmByteCount = length - 44
        let handle = try FileHandle(forUpdating: url)
        writer.handle = handle
        try writer.closeDurably()
    }

    private func wavHeader(dataByteCount: UInt32) -> Data {
        var data = Data()
        func append(_ value: UInt32) { data.append(contentsOf: withUnsafeBytes(of: value.littleEndian, Array.init)) }
        func append16(_ value: UInt16) { data.append(contentsOf: withUnsafeBytes(of: value.littleEndian, Array.init)) }
        data.append("RIFF".data(using: .ascii)!)
        append(36 + dataByteCount)
        data.append("WAVEfmt ".data(using: .ascii)!)
        append(16); append16(1); append16(1); append(16_000); append(32_000); append16(2); append16(16)
        data.append("data".data(using: .ascii)!); append(dataByteCount)
        return data
    }
}

/// Foreground-only microphone capture with a single AVAudioEngine input tap.
@MainActor
protocol ScarecrowAudioSession: AnyObject {
    var sampleRate: Double { get }
    var inputNumberOfChannels: Int { get }
    var ioBufferDuration: TimeInterval { get }
    var currentInputPortTypes: [String] { get }

    func activateForRecording() throws
    func deactivate() throws
}

@MainActor
protocol ScarecrowSpeechAnalyzing: AnyObject {
    func prepareToAnalyze(in format: AVAudioFormat?) async throws
    func start(inputSequence: AsyncStream<AnalyzerInput>) async throws
    func finalizeAndFinishThroughEndOfInput() async throws
}

typealias ScarecrowSpeechAnalyzerFactory = @MainActor ([any SpeechModule]) -> any ScarecrowSpeechAnalyzing
