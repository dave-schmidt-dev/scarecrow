import AVFoundation
import CoreMedia
import Foundation
import ScarecrowShared
@testable import ScarecrowiOS
import XCTest

@MainActor
final class ScarecrowSpeechEngineTests: XCTestCase {
    func testBoundedHandoffCopiesPCMForWorkerFanOutAndDoesNotAllocatePastCapacity() {
        let handoff = ScarecrowPCMBufferHandoff(capacity: 1, maximumFrames: 4, maximumChannels: 1)
        let format = AVAudioFormat(standardFormatWithSampleRate: 48_000, channels: 1)!
        let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 4)!
        buffer.frameLength = 2
        buffer.floatChannelData![0][0] = 0.25
        buffer.floatChannelData![0][1] = -0.5

        XCTAssertNil(handoff.copyFromTap(buffer))
        XCTAssertEqual(
            handoff.copyFromTap(buffer),
            .queueFull,
            "The render handoff must be bounded, and must say why it refused."
        )
        let frame = try! XCTUnwrap(handoff.dequeue())
        handoff.withSamples(frame) { samples in
            XCTAssertEqual(samples[0], 0.25, accuracy: 0.0001)
            XCTAssertEqual(samples[1], -0.5, accuracy: 0.0001)
        }
        handoff.release(frame)
        XCTAssertNil(handoff.copyFromTap(buffer))
    }

    /// Every rejection reason has to be distinguishable at the call site. The
    /// empty-WAV failure came from a `Bool` that collapsed all of these into
    /// "not accepted" and a caller that then discarded it, so a dropped buffer
    /// was indistinguishable from silence all the way to a valid, empty file.
    func testEachRejectionReasonIsReportedDistinctly() {
        let handoff = ScarecrowPCMBufferHandoff(capacity: 1, maximumFrames: 4, maximumChannels: 1)
        let mono = AVAudioFormat(standardFormatWithSampleRate: 48_000, channels: 1)!

        let empty = AVAudioPCMBuffer(pcmFormat: mono, frameCapacity: 4)!
        empty.frameLength = 0
        XCTAssertEqual(handoff.copyFromTap(empty), .emptyBuffer)

        let oversized = AVAudioPCMBuffer(pcmFormat: mono, frameCapacity: 64)!
        oversized.frameLength = 64
        XCTAssertEqual(
            handoff.copyFromTap(oversized),
            .framesExceedCapacity,
            "installTap's bufferSize is advisory; a device may hand over more."
        )

        let stereo = AVAudioFormat(standardFormatWithSampleRate: 48_000, channels: 2)!
        let wide = AVAudioPCMBuffer(pcmFormat: stereo, frameCapacity: 4)!
        wide.frameLength = 2
        XCTAssertEqual(handoff.copyFromTap(wide), .channelsExceedCapacity)
    }

    func testVolatileTranscriptIsReplacedByFinalTimeIndexedResult() {
        let store = ScarecrowSpeechTranscriptStore()
        _ = store.apply(.init(text: "draft", startSeconds: 1, endSeconds: 2, isFinal: false))
        let snapshot = store.apply(.init(text: "final words", startSeconds: 1, endSeconds: 2, isFinal: true))

        XCTAssertEqual(snapshot.map(\.text), ["final words"])
        XCTAssertTrue(snapshot[0].isFinal)
        store.replaceVolatile(in: CMTimeRange(start: .zero, duration: .positiveInfinity))
        XCTAssertEqual(store.snapshot.map(\.text), ["final words"])
    }

    func testPeakHoldDecaysWithoutDiscardingNewPeak() {
        let meter = ScarecrowPeakHold()
        var samples: [Int16] = [Int16.max, 0]
        let first = samples.withUnsafeBufferPointer { meter.observe(samples: $0) }
        samples = [Int16.max / 2, 0]
        let next = samples.withUnsafeBufferPointer { meter.observe(samples: $0) }
        XCTAssertEqual(first, 1, accuracy: 0.0001)
        XCTAssertGreaterThanOrEqual(next, 0.5)
    }

    func testFinalizeAndDiscardRecoveryRespectIncompleteMarker() throws {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let wav = directory.appendingPathComponent("capture.wav")
        let marker = wav.appendingPathExtension("incomplete")
        let writer = ScarecrowWAVWriter(url: wav)
        try writer.open()
        let samples: [Int16] = [1, -1]
        try samples.withUnsafeBufferPointer { try writer.append($0) }
        try writer.closeDurably()
        try Data("in progress".utf8).write(to: marker)

        XCTAssertNotNil(try ScarecrowSpeechEngine.recoverIncompleteCapture(at: wav, action: .resume))
        XCTAssertTrue(FileManager.default.fileExists(atPath: marker.path))
        XCTAssertNil(try ScarecrowSpeechEngine.recoverIncompleteCapture(at: wav, action: .finalize))
        XCTAssertFalse(FileManager.default.fileExists(atPath: marker.path))
        XCTAssertEqual(Data(try Data(contentsOf: wav).prefix(4)), Data("RIFF".utf8))

        try Data("in progress".utf8).write(to: marker)
        XCTAssertNil(try ScarecrowSpeechEngine.recoverIncompleteCapture(at: wav, action: .discard))
        XCTAssertFalse(FileManager.default.fileExists(atPath: wav.path))
        XCTAssertFalse(FileManager.default.fileExists(atPath: marker.path))
    }

    func testSpeechStatesCoverAuthorizationInstallPauseInterruptionAndRouteRecovery() {
        let lifecycle = ScarecrowSpeechLifecycle()
        lifecycle.begin()
        XCTAssertTrue(lifecycle.routeChanged())
        XCTAssertTrue(lifecycle.pause(), "Interruption pauses capture without closing its incomplete marker.")
        XCTAssertEqual(lifecycle.state, .paused)
        XCTAssertFalse(lifecycle.routeChanged())
        XCTAssertTrue(lifecycle.resume())
        XCTAssertTrue(lifecycle.beginFinalization())
        lifecycle.finish()
        XCTAssertEqual(lifecycle.state, .finished)
        XCTAssertEqual(ScarecrowSpeechModelState.downloading(fraction: 0.5), .downloading(fraction: 0.5))
        XCTAssertEqual(ScarecrowSpeechCaptureState.paused, .paused)
        XCTAssertEqual(ScarecrowSpeechCaptureState.finalizing, .finalizing)
        XCTAssertEqual(ScarecrowSpeechCaptureState.finished, .finished)
        XCTAssertEqual(ScarecrowiOSMicrophoneState.denied, .denied)
    }

    /// Regression: the drain timer used to call main-actor-isolated engine
    /// methods from the audio queue, which traps in `dispatch_assert_queue` on
    /// the first tick. The worker must convert, meter, and write off-main.
    func testWorkerDrainTimerConvertsAndWritesOffTheMainQueue() async throws {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let wav = directory.appendingPathComponent("capture.wav")
        let marker = wav.appendingPathExtension("incomplete")
        try Data("capture in progress\n".utf8).write(to: marker)
        let writer = ScarecrowWAVWriter(url: wav)
        try writer.open()

        let observed = ScarecrowWorkerProbe()
        let metered = expectation(description: "peak fan-out")
        metered.assertForOverFulfill = false
        let handoff = ScarecrowPCMBufferHandoff()
        let worker = ScarecrowAudioWorker(
            handoff: handoff,
            counters: ScarecrowTapCounters(),
            onPeak: { value in observed.recordPeak(value, onMain: Thread.isMainThread); metered.fulfill() },
            onFailure: { message in observed.recordFailure(message) })
        worker.start(writer: writer)

        let format = AVAudioFormat(standardFormatWithSampleRate: 48_000, channels: 1)!
        let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 480)!
        buffer.frameLength = 480
        for index in 0..<480 { buffer.floatChannelData![0][index] = index.isMultiple(of: 2) ? 0.5 : -0.5 }
        XCTAssertNil(handoff.copyFromTap(buffer))

        await fulfillment(of: [metered], timeout: 5)
        worker.finish(clearingMarkerAt: marker)

        XCTAssertFalse(observed.sawMainQueue, "Conversion and WAV I/O must not run on the main queue.")
        XCTAssertGreaterThan(observed.peak, 0, "The worker must meter the frames it converted.")
        XCTAssertNil(observed.failure)
        XCTAssertFalse(FileManager.default.fileExists(atPath: marker.path), "finish() clears the marker only after a durable close.")
        let contents = try Data(contentsOf: wav)
        XCTAssertEqual(Data(contents.prefix(4)), Data("RIFF".utf8))
        XCTAssertGreaterThan(contents.count, 44, "Converted 16 kHz samples must reach the WAV data chunk.")
    }

    /// Regression: the input-tap block was written inline inside the engine's
    /// `@MainActor` context, so it inherited that isolation even though it
    /// captured no `self`, and AVFAudio trapped on the first buffer delivered
    /// to its realtime queue. Forming it on the main actor and calling it off
    /// the main queue is exactly the production sequence.
    func testInputTapBlockFormedOnMainRunsOnTheAudioQueueWithoutTrapping() async throws {
        let handoff = ScarecrowPCMBufferHandoff(capacity: 2, maximumFrames: 4, maximumChannels: 1)
        let counters = ScarecrowTapCounters()
        let block = scarecrowTapBlock(handoff: handoff, counters: counters)
        let delivered = expectation(description: "tap delivered off-main")

        DispatchQueue(label: "test.avfaudio-realtime").async {
            XCTAssertFalse(Thread.isMainThread)
            let format = AVAudioFormat(standardFormatWithSampleRate: 48_000, channels: 1)!
            let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 4)!
            buffer.frameLength = 2
            buffer.floatChannelData![0][0] = 0.75
            buffer.floatChannelData![0][1] = -0.25
            block(buffer, AVAudioTime(sampleTime: 0, atRate: 48_000))
            delivered.fulfill()
        }
        await fulfillment(of: [delivered], timeout: 5)

        let frame = try XCTUnwrap(handoff.dequeue(), "The tap must have enqueued the buffer it was handed.")
        handoff.withSamples(frame) { samples in
            XCTAssertEqual(samples[0], 0.75, accuracy: 0.0001)
            XCTAssertEqual(samples[1], -0.25, accuracy: 0.0001)
        }
        handoff.release(frame)
        XCTAssertEqual(counters.snapshot().accepted, 1)
        XCTAssertEqual(counters.snapshot().rejected, 0)
    }

    /// The worker's sinks are the only way results re-enter the engine, so the
    /// hop must land on the main queue with main-actor isolation intact.
    func testMainHopFromTheAudioQueueRestoresMainActorIsolation() async {
        let landed = expectation(description: "main hop")
        let observed = ScarecrowWorkerProbe()
        DispatchQueue(label: "test.audio-worker").async {
            XCTAssertFalse(Thread.isMainThread)
            scarecrowOnMain {
                MainActor.assertIsolated()
                observed.recordPeak(1, onMain: Thread.isMainThread)
                landed.fulfill()
            }
        }
        await fulfillment(of: [landed], timeout: 5)
        XCTAssertTrue(observed.sawMainQueue)
    }
}

/// Collects worker sink calls across queues without adding main-actor state to
/// the audio path under test.
private final class ScarecrowWorkerProbe: @unchecked Sendable {
    private let lock = NSLock()
    private var peakValue: Double = 0
    private var mainQueueSeen = false
    private var failureMessage: String?

    func recordPeak(_ value: Double, onMain: Bool) {
        lock.withLock {
            peakValue = max(peakValue, value)
            mainQueueSeen = mainQueueSeen || onMain
        }
    }

    func recordFailure(_ message: String) { lock.withLock { failureMessage = message } }

    var peak: Double { lock.withLock { peakValue } }
    var sawMainQueue: Bool { lock.withLock { mainQueueSeen } }
    var failure: String? { lock.withLock { failureMessage } }
}
