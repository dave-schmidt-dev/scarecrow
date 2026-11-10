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
}
