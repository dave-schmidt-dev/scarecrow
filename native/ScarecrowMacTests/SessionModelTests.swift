import XCTest
@testable import ScarecrowMac

@MainActor
final class SessionModelTests: XCTestCase {
    func testInitialReadinessAndIdleTransition() {
        let model = SessionModel()

        XCTAssertEqual(model.phase, .ready)
        XCTAssertTrue(model.canStart)
        XCTAssertEqual(model.status.message, "Ready to start a session")

        model.markIdle()

        XCTAssertEqual(model.phase, .idle)
        XCTAssertTrue(model.canStart)
        XCTAssertEqual(model.status.severity, .success)
    }

    func testRecordingPauseResumeAndStopTransitions() {
        let model = SessionModel()

        model.startRecording()
        XCTAssertEqual(model.phase, .recording)
        XCTAssertTrue(model.canPause)
        XCTAssertTrue(model.canStop)

        model.pauseRecording()
        XCTAssertEqual(model.phase, .paused)
        XCTAssertTrue(model.canResume)

        model.resumeRecording()
        XCTAssertEqual(model.phase, .recording)

        model.stopRecording()
        XCTAssertEqual(model.phase, .postprocessing)
        XCTAssertEqual(model.status.progress, 0)
    }

    func testDegradedStateExposesRecoveryAndReturnsToIdle() {
        let model = SessionModel()
        model.startRecording()

        model.markDegraded("Bridge unavailable")

        XCTAssertEqual(model.phase, .degraded)
        XCTAssertTrue(model.canRecover)
        XCTAssertTrue(model.canStop)
        XCTAssertEqual(model.recoveryMessage, "Bridge unavailable")
        XCTAssertEqual(model.status.severity, .failure)

        model.recover()

        XCTAssertEqual(model.phase, .idle)
        XCTAssertFalse(model.canRecover)
        XCTAssertNil(model.recoveryMessage)
    }

    func testPostProcessingProgressIsBoundedAndVisible() {
        let model = SessionModel()
        model.beginPostProcessing()
        model.updatePostProcessing(progress: 1.5, message: "Summarizing")

        XCTAssertEqual(model.phase, .postprocessing)
        XCTAssertEqual(model.status.progress, 1)
        XCTAssertEqual(model.status.message, "Summarizing")

        model.finishPostProcessing()
        XCTAssertEqual(model.phase, .idle)
        XCTAssertEqual(model.status.progress, 1)
    }

    func testAccessibilityIdentifiersCoverReachableControlsAndStatus() {
        let identifiers = [
            SessionAccessibilityID.start,
            SessionAccessibilityID.pause,
            SessionAccessibilityID.resume,
            SessionAccessibilityID.stop,
            SessionAccessibilityID.recover,
            SessionAccessibilityID.recoveryMessage,
            SessionAccessibilityID.phase,
            SessionAccessibilityID.status,
            SessionAccessibilityID.progress,
            SessionAccessibilityID.menuStatus,
            SessionAccessibilityID.menuRecord,
            SessionAccessibilityID.menuPause,
            SessionAccessibilityID.menuResume,
            SessionAccessibilityID.menuStop,
            SessionAccessibilityID.recordingsDirectory
        ]

        XCTAssertEqual(identifiers.count, Set(identifiers).count)
        XCTAssertTrue(identifiers.allSatisfy { $0.hasPrefix("session-") || $0.hasPrefix("menu-") || $0.hasPrefix("settings-") })
    }

    /// A degraded session can still be worth post-processing — the audio is on
    /// disk whatever went wrong upstream — and `beginPostProcessing()` allows
    /// it. Doing so shuts the only door that clears `recoveryMessage`, because
    /// `recover()` guards on `canRecover` and that is false outside `.degraded`.
    /// The failure this pins is silent and outlives the session: an idle,
    /// healthy shell still showing a yellow warning label about a session that
    /// finished.
    func testRecoveryMessageDoesNotSurviveIntoACompletedSession() {
        let model = SessionModel()
        model.startRecording()
        model.markDegraded("Bridge unavailable")

        model.beginPostProcessing()
        XCTAssertFalse(model.canRecover, "recover() is unreachable once post-processing starts")
        model.recover()
        XCTAssertEqual(model.recoveryMessage, "Bridge unavailable", "and it is a no-op, not a clear")

        model.finishPostProcessing()

        XCTAssertEqual(model.phase, .idle)
        XCTAssertNil(model.recoveryMessage, "a completed session must not report a stale failure")

        // Dropping the banner must not buy silence about the failure. If this
        // asserted only `recoveryMessage == nil`, deleting the message on the
        // way out would pass — trading a stale warning for a false all-clear.
        XCTAssertEqual(model.status.severity, .warning)
        XCTAssertTrue(
            model.status.message.contains("Bridge unavailable"),
            "the completion must still name what failed, got: \(model.status.message)"
        )
    }

    /// The clean case, so the warning above cannot be reached by reporting
    /// every completed session as a failure.
    func testAnUndegradedSessionStillCompletesAsASuccess() {
        let model = SessionModel()
        model.startRecording()
        model.stopRecording()
        model.finishPostProcessing()

        XCTAssertEqual(model.phase, .idle)
        XCTAssertNil(model.recoveryMessage)
        XCTAssertEqual(model.status.severity, .success)
        XCTAssertEqual(model.status.message, "Session complete")
    }

    /// `updateStatus` already refuses to overwrite an unacknowledged failure and
    /// says so in a comment. `markIdle` is the same door with no guard on it.
    func testMarkIdleCannotPaperOverAnUnacknowledgedFailure() {
        let model = SessionModel()
        model.startRecording()
        model.markDegraded("Bridge unavailable")

        model.markIdle()

        XCTAssertEqual(model.phase, .degraded, "a routine transition must not clear a failure")
        XCTAssertEqual(model.recoveryMessage, "Bridge unavailable")
        XCTAssertTrue(model.canRecover, "recover() is still the way out")

        model.recover()
        XCTAssertEqual(model.phase, .idle)
        XCTAssertNil(model.recoveryMessage)
    }
}
