import AVFoundation
import Foundation
@testable import ScarecrowiOS
import XCTest

@MainActor
extension ScarecrowSpeechEngineTests {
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

    func testRouteChangeDuringUserPauseIsRecordedWithoutRestartOrOpenGap() throws {
        let lifecycle = ScarecrowSpeechLifecycle()
        let events = ScarecrowSpeechAudioSessionEvents(lifecycle: lifecycle)
        let tracker = ScarecrowCaptureContinuityTracker(baselineSamples: 48_000)
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("paused-route-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }
        let journal = ScarecrowCaptureTransitionJournal(url: directory.appendingPathComponent("capture.continuity"))
        let routeDetails = "Input changed: Built-in microphone -> Bluetooth microphone"
        let routeDate = Date(timeIntervalSince1970: 100)
        var reconfigurationCount = 0

        lifecycle.begin()
        XCTAssertTrue(lifecycle.userPause())
        XCTAssertTrue(try events.routeChangedWhilePaused {
            try journal.append(tracker.recordPausedRouteChange(details: routeDetails, at: routeDate))
        })
        XCTAssertFalse(events.routeChanged(
            reconfigureInput: { reconfigurationCount += 1 }, reportCaptureFailure: { _ in }))

        let records = try journal.load()
        XCTAssertEqual(records.count, 1)
        XCTAssertEqual(records[0].phase, .ended)
        XCTAssertEqual(records[0].kind, .routeChange)
        XCTAssertEqual(records[0].sampleFrame, 48_000)
        XCTAssertEqual(records[0].elapsedGapSeconds, 0)
        XCTAssertEqual(records[0].details, routeDetails)
        XCTAssertFalse(tracker.hasUnresolvedRouteChange)
        XCTAssertTrue(lifecycle.isUserPaused)
        XCTAssertEqual(lifecycle.state, .paused)
        XCTAssertEqual(reconfigurationCount, 0)
        let summary = try XCTUnwrap(ScarecrowCaptureTransitionSummary.completed(from: records).first)
        XCTAssertEqual(summary.elapsedGapSeconds, 0)
        XCTAssertEqual(summary.routeDetails, routeDetails)
    }

    func testRouteChangeDuringInterruptionKeepsTheLaterResumeEligible() throws {
        let lifecycle = ScarecrowSpeechLifecycle()
        let events = ScarecrowSpeechAudioSessionEvents(lifecycle: lifecycle)
        let tracker = ScarecrowCaptureContinuityTracker()
        var reconfigurationCount = 0

        lifecycle.begin()
        XCTAssertTrue(events.interruptionBegan(pauseInput: {}))
        XCTAssertTrue(events.routeChangedWhilePaused {
            _ = tracker.recordPausedRouteChange(details: "Input route changed")
        })
        XCTAssertEqual(lifecycle.state, .paused)
        XCTAssertFalse(events.routeChanged(
            reconfigureInput: { reconfigurationCount += 1 }, reportCaptureFailure: { _ in }))
        XCTAssertEqual(reconfigurationCount, 0)
        XCTAssertTrue(events.interruptionEnded(
            restartInput: { reconfigurationCount += 1 }, reportCaptureFailure: { _ in }))
        XCTAssertEqual(reconfigurationCount, 1)
        XCTAssertEqual(lifecycle.state, .recording)
        XCTAssertFalse(tracker.hasUnresolvedRouteChange)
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
        XCTAssertEqual(lifecycle.state, .paused, "A failed route restart must remain paused until explicit Resume.")
    }

    func testUserPauseIsNotResumedByStaleInterruptionCallback() {
        let lifecycle = ScarecrowSpeechLifecycle()
        let events = ScarecrowSpeechAudioSessionEvents(lifecycle: lifecycle)
        var restartCount = 0

        lifecycle.begin()
        XCTAssertTrue(lifecycle.userPause())
        XCTAssertEqual(lifecycle.state, .paused)
        XCTAssertTrue(lifecycle.isUserPaused)

        // An interruption begins and ends while user is paused
        _ = events.interruptionBegan { }
        XCTAssertFalse(events.interruptionEnded(restartInput: { restartCount += 1 }, reportCaptureFailure: { _ in }))
        XCTAssertEqual(restartCount, 0, "Interruption end must never resume a user pause")
        XCTAssertEqual(lifecycle.state, .paused)
        XCTAssertTrue(lifecycle.isUserPaused)
    }

    func testInterruptionWithoutEndRemainsPausedUntilManualResume() throws {
        let lifecycle = ScarecrowSpeechLifecycle()
        let events = ScarecrowSpeechAudioSessionEvents(lifecycle: lifecycle)
        var restartCount = 0

        lifecycle.begin()
        XCTAssertTrue(events.interruptionBegan { })
        XCTAssertEqual(lifecycle.state, .paused)
        XCTAssertFalse(lifecycle.isUserPaused)

        // No end notification arrives. The explicit Resume action restarts input.
        XCTAssertTrue(try lifecycle.resume(restartingInput: { restartCount += 1 }))
        XCTAssertEqual(restartCount, 1)
        XCTAssertEqual(lifecycle.state, .recording)
    }

    func testHandoffReservePreservesPendingFramesAcrossConcurrentDrainAndResize() {
        let handoff = ScarecrowPCMBufferHandoff(capacity: 8, maximumFrames: 100, maximumChannels: 1)
        let format = AVAudioFormat(standardFormatWithSampleRate: 16_000, channels: 1)!
        let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 50)!
        buffer.frameLength = 50
        buffer.floatChannelData![0][0] = 0.42

        XCTAssertNil(handoff.copyFromTap(buffer))
        XCTAssertTrue(handoff.hasPendingFrames)

        // Now resize the pool (CR-1)
        handoff.reserve(frames: 200, channels: 2)

        XCTAssertTrue(handoff.hasPendingFrames)
        let frame = handoff.dequeue()
        XCTAssertNotNil(frame)
        XCTAssertEqual(frame?.frameCount, 50)
        handoff.withSamples(frame!) { samples in
            XCTAssertEqual(samples[0], 0.42)
        }
        handoff.release(frame!)
        XCTAssertFalse(handoff.hasPendingFrames)
    }

    func testContinuityTrackerRecordsAdvancingFramesAndTransitions() throws {
        let tracker = ScarecrowCaptureContinuityTracker(baselineSamples: 16_000)
        XCTAssertEqual(tracker.currentSampleFrame, 16_000)

        let lastWriterProgressAt = Date(timeIntervalSince1970: 1_000)
        tracker.recordAdvancingSamples(8_000, at: lastWriterProgressAt)
        XCTAssertEqual(tracker.currentSampleFrame, 24_000)
        XCTAssertEqual(tracker.lastWriterProgressAt, lastWriterProgressAt)

        let start = Date()
        let began = tracker.markInterruptionBegan(at: start)
        XCTAssertEqual(began.phase, .began)
        XCTAssertTrue(tracker.hasUnresolvedInterruption)
        let end = start.addingTimeInterval(2.5)
        let transition = tracker.markInterruptionEnded(at: end, details: "phone_call")
        let unwrappedTransition = try XCTUnwrap(transition)
        XCTAssertEqual(unwrappedTransition.sampleFrame, 24_000)
        XCTAssertEqual(unwrappedTransition.elapsedGapSeconds, 2.5, accuracy: 0.001)

        let routeStart = tracker.markRouteChangeBegan(details: "bluetooth_headset", at: end)
        XCTAssertEqual(routeStart.sampleFrame, 24_000)
        XCTAssertEqual(routeStart.phase, .routeChanged)
        let routeEnd = try XCTUnwrap(tracker.markRouteChangeEnded(at: end.addingTimeInterval(0.1)))
        XCTAssertEqual(routeEnd.elapsedGapSeconds, 0.1, accuracy: 0.001)

        XCTAssertEqual(tracker.recordedTransitions.count, 4)
        let event = unwrappedTransition.asSessionEvent()
        XCTAssertEqual(event.kind, .lifecycle)
        XCTAssertEqual(event.lifecycleEvent, "capture_transition")
        XCTAssertEqual(event.metadata?["sample_frame"], "24000")
        XCTAssertEqual(event.metadata?["elapsed_gap"], "2.500")
    }

    func testContinuityJournalDurablyKeepsOpenInterruptionUntilManualResume() throws {
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("capture-continuity-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: directory) }

        let journalURL = directory.appendingPathComponent("capture.wav.continuity")
        let journal = ScarecrowCaptureTransitionJournal(url: journalURL)
        let tracker = ScarecrowCaptureContinuityTracker()
        let began = tracker.markInterruptionBegan(at: Date(timeIntervalSince1970: 1_000))
        try journal.append(began)

        let relaunchedJournal = ScarecrowCaptureTransitionJournal(url: journalURL)
        XCTAssertEqual(try relaunchedJournal.load(), [began])
        XCTAssertEqual(try relaunchedJournal.load().first?.phase, .began)

        let ended = try XCTUnwrap(tracker.markInterruptionEnded(
            at: Date(timeIntervalSince1970: 1_004), details: "manual_resume"))
        try journal.append(ended)
        XCTAssertEqual(try relaunchedJournal.load().map(\.phase), [.began, .ended])
        XCTAssertFalse(tracker.hasUnresolvedInterruption)

        try relaunchedJournal.clear()
        XCTAssertTrue(try relaunchedJournal.load().isEmpty)
    }
}
