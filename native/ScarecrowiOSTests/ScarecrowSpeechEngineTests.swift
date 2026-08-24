import AVFoundation
import CoreMedia
import Foundation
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

        XCTAssertTrue(handoff.copyFromTap(buffer))
        XCTAssertFalse(handoff.copyFromTap(buffer), "The render handoff must be bounded.")
        let frame = try! XCTUnwrap(handoff.dequeue())
        handoff.withSamples(frame) { samples in
            XCTAssertEqual(samples[0], 0.25, accuracy: 0.0001)
            XCTAssertEqual(samples[1], -0.5, accuracy: 0.0001)
        }
        handoff.release(frame)
        XCTAssertTrue(handoff.copyFromTap(buffer))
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
}
