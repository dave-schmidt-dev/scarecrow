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
}
