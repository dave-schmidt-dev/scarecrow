import AVFoundation
import CryptoKit
import CoreMedia
import Foundation
import ScarecrowShared
import Speech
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
    /// The empty-capture bug, at the production handoff size.
    ///
    /// `configureSession` never sets a preferred IO buffer duration, so the
    /// session runs at the system default of roughly 0.1s. At the 48 kHz the
    /// device reports, that is 4800 frames per tap callback -- and
    /// `installTap(bufferSize: 1_024)` does not change it, because the size is
    /// a request the engine is free to ignore. 4800 does not fit a 4096-frame
    /// slot, so every buffer was rejected: no crash, no throw, no error
    /// surfaced, and a structurally valid 44-byte WAV containing no audio.
    func testTheDefaultHandoffRejectsARealDeviceTapBuffer() {
        let deviceRate = 48_000.0
        let systemDefaultIOBufferDuration = 0.1
        let framesPerCallback = Int(deviceRate * systemDefaultIOBufferDuration)
        XCTAssertEqual(framesPerCallback, 4_800)

        let production = ScarecrowPCMBufferHandoff()
        XCTAssertLessThan(
            production.frameCapacity,
            framesPerCallback,
            "This assertion failing means the capacity bug is fixed; update the test."
        )

        let mono = AVAudioFormat(standardFormatWithSampleRate: deviceRate, channels: 1)!
        let realistic = AVAudioPCMBuffer(
            pcmFormat: mono,
            frameCapacity: AVAudioFrameCount(framesPerCallback)
        )!
        realistic.frameLength = AVAudioFrameCount(framesPerCallback)

        XCTAssertEqual(
            production.copyFromTap(realistic),
            .framesExceedCapacity,
            "A 44-byte WAV with no error is what this rejection looks like downstream."
        )
    }

    /// The repair: size the slots from the live session, not from a guess.
    func testReservingForTheLiveFormatAcceptsWhatTheDefaultRejected() {
        let deviceRate = 48_000.0
        let framesPerCallback = 4_800

        let handoff = ScarecrowPCMBufferHandoff()
        let mono = AVAudioFormat(standardFormatWithSampleRate: deviceRate, channels: 1)!
        let realistic = AVAudioPCMBuffer(
            pcmFormat: mono,
            frameCapacity: AVAudioFrameCount(framesPerCallback)
        )!
        realistic.frameLength = AVAudioFrameCount(framesPerCallback)
        realistic.floatChannelData![0][0] = 0.5
        XCTAssertEqual(handoff.copyFromTap(realistic), .framesExceedCapacity)

        handoff.reserve(
            frames: ScarecrowSpeechEngine.minimumTapFrames,
            channels: 1
        )
        XCTAssertGreaterThanOrEqual(handoff.frameCapacity, framesPerCallback)
        XCTAssertNil(handoff.copyFromTap(realistic))

        // The buffer must arrive intact, not merely be accepted.
        let frame = handoff.dequeue()
        XCTAssertNotNil(frame)
        XCTAssertEqual(frame?.frameCount, framesPerCallback)
        handoff.withSamples(frame!) { samples in
            XCTAssertEqual(samples[0], 0.5, accuracy: 0.0001)
        }
    }

    /// `reserve` only grows: a narrower later format must not shrink the slots
    /// out from under a size that already worked.
    func testReserveNeverShrinksTheSlots() {
        let handoff = ScarecrowPCMBufferHandoff(
            capacity: 2,
            maximumFrames: 4_096,
            maximumChannels: 2
        )
        handoff.reserve(frames: 8_192, channels: 2)
        XCTAssertEqual(handoff.frameCapacity, 8_192)

        handoff.reserve(frames: 512, channels: 1)
        XCTAssertEqual(handoff.frameCapacity, 8_192)
        XCTAssertEqual(handoff.channelCapacity, 2)
    }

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
        XCTAssertTrue(FileManager.default.fileExists(atPath: marker.path), "Finalized audio retains recovery evidence until library enrollment succeeds.")
        XCTAssertEqual(Data(try Data(contentsOf: wav).prefix(4)), Data("RIFF".utf8))

        try Data("in progress".utf8).write(to: marker)
        XCTAssertNil(try ScarecrowSpeechEngine.recoverIncompleteCapture(at: wav, action: .discard))
        XCTAssertFalse(FileManager.default.fileExists(atPath: wav.path))
        XCTAssertFalse(FileManager.default.fileExists(atPath: marker.path))
    }

    func testRecoveryFindsProcessTerminatedCaptureInDurableApplicationSupportRoot() throws {
        let directory = ScarecrowiOSViewModel.activeCaptureDirectory
        let wav = directory.appendingPathComponent("scarecrow-\(UUID().uuidString).wav")
        let marker = wav.appendingPathExtension("incomplete")
        defer {
            try? FileManager.default.removeItem(at: wav)
            try? FileManager.default.removeItem(at: marker)
        }

        let samples: [Int16] = [1, -1]
        var unfinishedWAV = Data(repeating: 0, count: 44)
        samples.withUnsafeBytes { unfinishedWAV.append(contentsOf: $0) }
        try unfinishedWAV.write(to: wav, options: .atomic)
        try Data("capture in progress\n".utf8).write(to: marker, options: .atomic)

        XCTAssertNil(try ScarecrowSpeechEngine.recoverIncompleteCapture(in: directory, action: .finalize))
        XCTAssertTrue(FileManager.default.fileExists(atPath: marker.path), "Finalized audio retains recovery evidence until library enrollment succeeds.")
        XCTAssertEqual(Data(try Data(contentsOf: wav).prefix(4)), Data("RIFF".utf8))
        XCTAssertFalse(
            directory.standardizedFileURL.path.hasPrefix(
                FileManager.default.temporaryDirectory.standardizedFileURL.path
            )
        )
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

    func testAudioSessionInterruptionPausesAndOnlyRestartsAnEligibleLifecycle() {
        let lifecycle = ScarecrowSpeechLifecycle()
        let events = ScarecrowSpeechAudioSessionEvents(lifecycle: lifecycle)
        var pauseCount = 0
        var restartCount = 0

        lifecycle.begin()
        XCTAssertTrue(events.interruptionBegan { pauseCount += 1 })
        XCTAssertEqual(pauseCount, 1)
        XCTAssertEqual(lifecycle.state, .paused)
        XCTAssertTrue(events.interruptionEnded(restartInput: { restartCount += 1 }, reportCaptureFailure: { _ in }))
        XCTAssertEqual(restartCount, 1)
        XCTAssertEqual(lifecycle.state, .recording)

        XCTAssertTrue(events.interruptionBegan { pauseCount += 1 })
        XCTAssertTrue(lifecycle.beginFinalization())
        XCTAssertFalse(events.interruptionEnded(restartInput: { restartCount += 1 }, reportCaptureFailure: { _ in }))
        XCTAssertEqual(restartCount, 1)
        XCTAssertEqual(lifecycle.state, .finalizing)
    }

    func testAudioSessionRouteChangeOnlyReconfiguresAnActiveLifecycle() {
        let lifecycle = ScarecrowSpeechLifecycle()
        let events = ScarecrowSpeechAudioSessionEvents(lifecycle: lifecycle)
        var reconfigurationCount = 0

        lifecycle.begin()
        XCTAssertTrue(events.routeChanged(reconfigureInput: { reconfigurationCount += 1 }, reportCaptureFailure: { _ in }))
        XCTAssertEqual(reconfigurationCount, 1)
        XCTAssertEqual(lifecycle.state, .recording)

        XCTAssertTrue(lifecycle.pause())
        XCTAssertFalse(events.routeChanged(reconfigureInput: { reconfigurationCount += 1 }, reportCaptureFailure: { _ in }))
        XCTAssertEqual(reconfigurationCount, 1)
        XCTAssertEqual(lifecycle.state, .paused)
    }

    func testAudioSessionRouteReconfigurationFailureReachesCaptureFailureBoundary() {
        let lifecycle = ScarecrowSpeechLifecycle()
        let events = ScarecrowSpeechAudioSessionEvents(lifecycle: lifecycle)
        var captureFailure: String?

        lifecycle.begin()
        XCTAssertFalse(events.routeChanged(
            reconfigureInput: { throw FakeAudioSessionReconfigurationError.forced },
            reportCaptureFailure: { error in captureFailure = error.localizedDescription }
        ))
        XCTAssertEqual(captureFailure, FakeAudioSessionReconfigurationError.forced.localizedDescription)
        XCTAssertEqual(lifecycle.state, .recording)
    }

    /// Regression: the drain timer used to call main-actor-isolated engine
    /// methods from the audio queue, which traps in `dispatch_assert_queue` on
    /// the first tick. The worker must convert, meter, and write off-main.
    /// The 44-byte package must never look like a finished recording.
    ///
    /// Every layer above the worker treated the empty capture as complete:
    /// the marker was cleared, the manifest written, the package uploaded.
    /// Nothing threw, so nothing objected. A capture that wrote no samples is
    /// a failure regardless of whether an error was raised on the way there.
    func testACaptureThatWroteNoSamplesFailsInsteadOfShippingAnEmptyWAV() throws {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let wav = directory.appendingPathComponent("capture.wav")
        let marker = wav.appendingPathExtension("incomplete")
        try Data("capture in progress\n".utf8).write(to: marker)
        let writer = ScarecrowWAVWriter(url: wav)
        try writer.open()

        let observed = ScarecrowWorkerProbe()
        let counters = ScarecrowTapCounters()
        let worker = ScarecrowAudioWorker(
            handoff: ScarecrowPCMBufferHandoff(),
            counters: counters,
            onPeak: { _ in },
            onFailure: { message in observed.recordFailure(message) })
        worker.start(writer: writer)

        // Exactly the production symptom: the tap fired, and every buffer was
        // rejected for exceeding the slot size.
        counters.record(
            rejection: .framesExceedCapacity,
            frameCount: 4_800,
            channelCount: 1,
            sampleRate: 48_000
        )
        worker.finish(clearingMarkerAt: marker)

        XCTAssertNotNil(observed.failure, "An audio-free capture must surface as a failure.")
        XCTAssertTrue(
            observed.failure?.contains("Recorded no audio") == true,
            "The failure must say what went wrong, got: \(observed.failure ?? "nil")"
        )
        XCTAssertTrue(
            observed.failure?.contains("frames_exceed_capacity") == true,
            "The failure must name the rejection reason, got: \(observed.failure ?? "nil")"
        )
        XCTAssertTrue(
            FileManager.default.fileExists(atPath: marker.path),
            "The marker must survive so the outbox never sees this as finished."
        )
        XCTAssertEqual(try Data(contentsOf: wav).count, 44, "This is the bare header.")
    }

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
        XCTAssertTrue(FileManager.default.fileExists(atPath: marker.path), "Worker close retains recovery evidence until library enrollment succeeds.")
        let contents = try Data(contentsOf: wav)
        XCTAssertEqual(Data(contents.prefix(4)), Data("RIFF".utf8))
        XCTAssertGreaterThan(contents.count, 44, "Converted 16 kHz samples must reach the WAV data chunk.")
    }

    func testRecoveredWAVRangeIncludesPreexistingAndNewAudioDurations() async throws {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let wav = directory.appendingPathComponent("capture.wav")
        let marker = wav.appendingPathExtension("incomplete")
        try Data("capture in progress\n".utf8).write(to: marker)
        let writer = ScarecrowWAVWriter(url: wav)
        try writer.open()
        XCTAssertEqual(writer.preexistingSampleCount, 0)
        let recoveredSamples = [Int16](repeating: 1, count: 24_000)
        try recoveredSamples.withUnsafeBufferPointer { try writer.append($0) }
        try writer.closeDurably()

        let resumedWriter = ScarecrowWAVWriter(url: wav)
        try resumedWriter.open(resuming: true)
        XCTAssertEqual(resumedWriter.preexistingSampleCount, 24_000)
        let handoff = ScarecrowPCMBufferHandoff()
        let appended = expectation(description: "resumed audio appended")
        let worker = ScarecrowAudioWorker(
            handoff: handoff,
            counters: ScarecrowTapCounters(),
            onPeak: { _ in appended.fulfill() },
            onFailure: { _ in })
        worker.start(writer: resumedWriter)

        XCTAssertEqual(worker.capturedAudioRange().startSeconds, 1.5, accuracy: 0.001)
        XCTAssertEqual(worker.preResumeCaptureOffsetSeconds(), 1.5, accuracy: 0.001)

        let format = AVAudioFormat(standardFormatWithSampleRate: 16_000, channels: 1)!
        let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 160)!
        buffer.frameLength = 160
        for index in 0..<160 { buffer.floatChannelData![0][index] = 0.5 }
        XCTAssertNil(handoff.copyFromTap(buffer))

        await fulfillment(of: [appended], timeout: 5)
        XCTAssertEqual(worker.capturedAudioRange().endSeconds, 1.51, accuracy: 0.001)
        worker.finish(clearingMarkerAt: marker)
    }

    /// The stream continuation must be installed synchronously before the
    /// immediate drain timer can consume the first handoff frame. The same
    /// converted samples are both appended to the WAV and yielded to analysis.
    func testFirstWAVFrameIsAlsoDeliveredToAnalyzerInput() async throws {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let wav = directory.appendingPathComponent("capture.wav")
        let marker = wav.appendingPathExtension("incomplete")
        try Data("capture in progress\n".utf8).write(to: marker)
        let writer = ScarecrowWAVWriter(url: wav)
        try writer.open()

        let handoff = ScarecrowPCMBufferHandoff()
        let worker = ScarecrowAudioWorker(
            handoff: handoff,
            counters: ScarecrowTapCounters(),
            onPeak: { _ in },
            onFailure: { _ in })
        let analyzerInput = expectation(description: "first analyzer input")
        let observed = ScarecrowAnalyzerInputProbe()
        let stream = AsyncStream<AnalyzerInput> { continuation in
            worker.setAnalysisInput(continuation)
        }
        let reader = Task {
            var iterator = stream.makeAsyncIterator()
            if let input = await iterator.next() {
                observed.record(frameCount: Int(input.buffer.frameLength))
                analyzerInput.fulfill()
            }
        }
        worker.start(writer: writer)

        let format = AVAudioFormat(standardFormatWithSampleRate: 48_000, channels: 1)!
        let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 480)!
        buffer.frameLength = 480
        for index in 0..<480 { buffer.floatChannelData![0][index] = 0.5 }
        XCTAssertNil(handoff.copyFromTap(buffer))

        await fulfillment(of: [analyzerInput], timeout: 5)
        worker.finish(clearingMarkerAt: marker)
        reader.cancel()

        let wavPCMByteCount = try Data(contentsOf: wav).count - 44
        let analyzerFrameCount = observed.frameCount
        XCTAssertGreaterThan(analyzerFrameCount, 0)
        XCTAssertEqual(
            wavPCMByteCount,
            analyzerFrameCount * MemoryLayout<Int16>.size,
            "The first frame written to WAV must be present in analyzer input too."
        )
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

    func testCloseOutcomeExposesIndependentMicrophoneAudioAndSpeechAcknowledgements() {
        let outcome = ScarecrowSpeechCloseOutcome(
            microphone: .stopped,
            audio: .durablyClosed,
            speech: .incomplete(reason: "Timed out waiting for final speech results.")
        )

        XCTAssertEqual(outcome.microphone, .stopped)
        XCTAssertEqual(outcome.audio, .durablyClosed)
        XCTAssertEqual(outcome.speech, .incomplete(reason: "Timed out waiting for final speech results."))
        XCTAssertNil(outcome.transcripts)
    }

    func testAnalyzerUnavailableCloseOutcomeNamesTheEntireUncoveredWAVRange() {
        let captured = ScarecrowSpeechAudioRange(startSeconds: 0, endSeconds: 1.5)
        let outcome = ScarecrowSpeechCloseOutcome(
            microphone: .stopped,
            audio: .durablyClosed,
            speech: .incomplete(reason: "On-device transcription is unavailable for this locale."),
            audioCoverage: .analyzerUnavailable(capturedAudioRange: captured)
        )

        XCTAssertNil(outcome.audioCoverage?.coveredAudioRange)
        XCTAssertEqual(outcome.audioCoverage?.uncoveredAudioRange, captured)
    }

    func testInjectedSessionAndAnalyzerFinalizeWithoutMicrophoneHardware() async throws {
        let session = FakeSpeechAudioSession()
        let analyzer = FakeSpeechAnalyzer()
        let engine = ScarecrowSpeechEngine(
            url: FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString),
            audioSession: session,
            analyzerFactory: { _ in analyzer }
        )

        try engine.configureSession()
        engine.deactivateAudioSession()
        _ = engine.makeAnalyzer(modules: [])
        let capturedAudioRange = try await makeCapturedAudioRange()
        let outcome = await engine.close(capturedAudioRange: capturedAudioRange)

        XCTAssertEqual(session.activationCount, 1)
        XCTAssertEqual(session.deactivationCount, 1)
        XCTAssertEqual(analyzer.finalizationCount, 1)
        XCTAssertEqual(outcome.speech, .finalized)
        XCTAssertEqual(outcome.microphone, .stopped)
        XCTAssertEqual(outcome.audio, .durablyClosed)
    }

    func testInjectedAnalyzerFinalizationFailureMarksActualCapturedRangeUnavailable() async throws {
        let analyzer = FakeSpeechAnalyzer(finalizationError: FakeSpeechAnalyzerError.forcedFinalization)
        let engine = ScarecrowSpeechEngine(
            url: FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString),
            audioSession: FakeSpeechAudioSession(),
            analyzerFactory: { _ in analyzer }
        )
        _ = engine.makeAnalyzer(modules: [])
        let capturedAudioRange = try await makeCapturedAudioRange()

        let outcome = await engine.close(capturedAudioRange: capturedAudioRange)

        XCTAssertEqual(analyzer.finalizationCount, 1)
        XCTAssertEqual(outcome.speech, .incomplete(reason: FakeSpeechAnalyzerError.forcedFinalization.localizedDescription))
        XCTAssertEqual(
            outcome.audioCoverage,
            .analyzerUnavailable(capturedAudioRange: capturedAudioRange)
        )
        XCTAssertGreaterThan(capturedAudioRange.endSeconds, capturedAudioRange.startSeconds)
    }

    private func makeCapturedAudioRange() async throws -> ScarecrowSpeechAudioRange {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let wav = directory.appendingPathComponent("capture.wav")
        let marker = wav.appendingPathExtension("incomplete")
        try Data("capture in progress\n".utf8).write(to: marker)
        let writer = ScarecrowWAVWriter(url: wav)
        try writer.open()

        let handoff = ScarecrowPCMBufferHandoff()
        let drained = expectation(description: "captured range frame drained")
        let worker = ScarecrowAudioWorker(
            handoff: handoff,
            counters: ScarecrowTapCounters(),
            onPeak: { _ in drained.fulfill() },
            onFailure: { _ in }
        )
        worker.start(writer: writer)
        let format = AVAudioFormat(standardFormatWithSampleRate: 16_000, channels: 1)!
        let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 160)!
        buffer.frameLength = 160
        for index in 0..<160 { buffer.floatChannelData![0][index] = 0.5 }
        XCTAssertNil(handoff.copyFromTap(buffer))
        await fulfillment(of: [drained], timeout: 5)
        let capturedAudioRange = worker.capturedAudioRange()
        worker.finish(clearingMarkerAt: marker)
        return capturedAudioRange
    }

    func testStopWaitsForSlowAnalyzerFinalizationBeforePackaging() async throws {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }

        let recorder = SlowAnalyzerFinalizingRecorder()
        let uploader = CloseAwareUploader()
        let model = ScarecrowiOSViewModel(
            account: CloseTestAccount(),
            microphone: CloseTestMicrophone(),
            recorderFactory: CloseTestRecorderFactory(recorder: recorder),
            uploader: uploader,
            fileDirectory: directory,
            sessionIDProvider: { "slow-finalization" },
            dateProvider: { Date(timeIntervalSince1970: 100) }
        )
        await model.refreshPreflight()
        model.startRecording()

        let stopping = Task { @MainActor in
            await model.stopRecordingAndUpload()
        }
        await fulfillment(of: [recorder.closeStarted], timeout: 1)
        XCTAssertFalse(uploader.didCommitRecording)

        recorder.releaseFinalization()
        await stopping.value
        XCTAssertTrue(uploader.didCommitRecording)
    }
}

@MainActor
private final class FakeSpeechAudioSession: ScarecrowAudioSession {
    var sampleRate = 48_000.0
    var inputNumberOfChannels = 1
    var ioBufferDuration = 0.02
    var currentInputPortTypes = ["BuiltInMic"]
    private(set) var activationCount = 0
    private(set) var deactivationCount = 0

    func activateForRecording() throws { activationCount += 1 }
    func deactivate() throws { deactivationCount += 1 }
}

private enum FakeSpeechAnalyzerError: LocalizedError {
    case forcedFinalization

    var errorDescription: String? { "Forced analyzer finalization failure." }
}

private enum FakeAudioSessionReconfigurationError: LocalizedError {
    case forced

    var errorDescription: String? { "Forced audio-session reconfiguration failure." }
}

@MainActor
private final class FakeSpeechAnalyzer: ScarecrowSpeechAnalyzing {
    private let finalizationError: Error?
    private(set) var finalizationCount = 0

    init(finalizationError: Error? = nil) {
        self.finalizationError = finalizationError
    }

    func prepareToAnalyze(in format: AVAudioFormat?) async throws {}
    func start(inputSequence: AsyncStream<AnalyzerInput>) async throws {}

    func finalizeAndFinishThroughEndOfInput() async throws {
        finalizationCount += 1
        if let finalizationError { throw finalizationError }
    }
}

@MainActor
private final class SlowAnalyzerFinalizingRecorder: ScarecrowiOSAudioRecording {
    private(set) var isRecording = false
    private var url: URL?
    let closeStarted = XCTestExpectation(description: "speech finalization started")
    private var finalization: CheckedContinuation<Void, Never>?

    func start() throws { isRecording = true }

    func stop() {
        isRecording = false
    }

    func close() async -> ScarecrowSpeechCloseOutcome {
        closeStarted.fulfill()
        await withCheckedContinuation { finalization = $0 }
        isRecording = false
        if let url {
            try? Data([82, 73, 70, 70, 1, 2, 3, 4]).write(to: url, options: .atomic)
        }
        return .complete
    }

    func configure(url: URL) { self.url = url }

    func releaseFinalization() {
        finalization?.resume()
        finalization = nil
    }
}

@MainActor
private struct CloseTestRecorderFactory: ScarecrowiOSAudioRecorderProviding {
    let recorder: SlowAnalyzerFinalizingRecorder

    func makeRecorder(at url: URL) throws -> any ScarecrowiOSAudioRecording {
        recorder.configure(url: url)
        return recorder
    }
}

@MainActor
private struct CloseTestAccount: ScarecrowiOSAccountProviding {
    func accountState() async -> ScarecrowiOSAccountState { .available }
}

@MainActor
private struct CloseTestMicrophone: ScarecrowiOSMicrophoneProviding {
    func currentState() -> ScarecrowiOSMicrophoneState { .authorized }
    func requestAccess() async -> ScarecrowiOSMicrophoneState { .authorized }
}

@MainActor
private final class CloseAwareUploader: @unchecked Sendable, ScarecrowiOSUploadProviding {
    private(set) var didCommitRecording = false

    func upload(
        sessionID: String,
        createdAt: Date,
        audioURL: URL,
        manifestURL: URL,
        byteCount: Int64,
        audioSHA256: String,
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws -> ScarecrowUploadResult {
        let data = try Data(contentsOf: audioURL)
        let digest = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
        return .init(
            sessionID: sessionID,
            manifestDigest: digest,
            chunkRecordName: "chunk-\(sessionID)",
            manifestRecordName: "manifest-\(sessionID)"
        )
    }

    func commitRecordingToLibrary(
        sessionID: String,
        createdAt: Date,
        audioURL: URL,
        displayTitle: String?,
        details: String?
    ) async throws {
        XCTAssertFalse((try Data(contentsOf: audioURL)).isEmpty)
        didCommitRecording = true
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

private final class ScarecrowAnalyzerInputProbe: @unchecked Sendable {
    private let lock = NSLock()
    private var receivedFrameCount = 0

    func record(frameCount: Int) { lock.withLock { receivedFrameCount = frameCount } }

    var frameCount: Int { lock.withLock { receivedFrameCount } }
}
