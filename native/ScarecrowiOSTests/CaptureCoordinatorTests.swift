import XCTest

/// The failure paths that matter on a phone — a call arriving, a Bluetooth
/// headset connecting, the audio daemon restarting, permission refused — with no
/// phone required to reach them.
final class CaptureCoordinatorTests: XCTestCase {
    private func started() -> CaptureCoordinator {
        var coordinator = CaptureCoordinator()
        _ = coordinator.handle(.startRequested)
        _ = coordinator.handle(.permissionResolved(granted: true))
        _ = coordinator.handle(.engineStarted)
        return coordinator
    }

    // MARK: - Permission

    func testStartAsksForPermissionBeforeTouchingAnything() {
        var coordinator = CaptureCoordinator()

        XCTAssertEqual(coordinator.handle(.startRequested), [.requestPermission])
        XCTAssertEqual(coordinator.state, .awaitingPermission)
        XCTAssertFalse(coordinator.isAcceptingAudio)
    }

    func testDeniedPermissionLeavesNoSessionBehind() {
        var coordinator = CaptureCoordinator()
        _ = coordinator.handle(.startRequested)

        let commands = coordinator.handle(.permissionResolved(granted: false))

        XCTAssertFalse(commands.contains(.startSession), "nothing was captured, so nothing is recorded")
        XCTAssertFalse(commands.contains(.stopSession), "there is no session to stop")
        XCTAssertEqual(coordinator.state, .degraded("microphone_denied"))
        XCTAssertEqual(commands.compactMap(notice).map(\.severity), [.failure])
    }

    func testSessionIsOpenedBeforeTheEngineStarts() {
        var coordinator = CaptureCoordinator()
        _ = coordinator.handle(.startRequested)

        let commands = coordinator.handle(.permissionResolved(granted: true))

        XCTAssertEqual(commands, [.startSession, .startEngine], "capturing audio with nowhere to put it is the wrong order")
    }

    // MARK: - Interruption

    func testAnInterruptionPausesAudioButNeverClosesTheSession() {
        var coordinator = started()

        let commands = coordinator.handle(.interruptionBegan)

        XCTAssertTrue(commands.contains(.stopEngine))
        XCTAssertTrue(commands.contains(.markDiscontinuity(.interruptionBegan)))
        XCTAssertFalse(commands.contains(.stopSession), "a call must not split a meeting into two recordings")
        XCTAssertTrue(coordinator.isSessionOpen)
        XCTAssertFalse(coordinator.isAcceptingAudio, "audio arriving now is stale, not recordable")
    }

    func testResumableInterruptionRestartsTheEngineAndDeclaresTheSeam() {
        var coordinator = started()
        _ = coordinator.handle(.interruptionBegan)

        let commands = coordinator.handle(.interruptionEnded(shouldResume: true))

        XCTAssertEqual(commands, [.markDiscontinuity(.interruptionEnded), .startEngine])
        XCTAssertFalse(coordinator.isAcceptingAudio, "not recording again until the engine says it started")

        _ = coordinator.handle(.engineStarted)
        XCTAssertTrue(coordinator.isAcceptingAudio)
        XCTAssertEqual(coordinator.state, .recording)
    }

    func testNonResumableInterruptionSaysSoInsteadOfRetryingSilently() {
        var coordinator = started()
        _ = coordinator.handle(.interruptionBegan)

        let commands = coordinator.handle(.interruptionEnded(shouldResume: false))

        XCTAssertFalse(commands.contains(.startEngine))
        XCTAssertEqual(commands.compactMap(notice).map(\.code), ["interruption_not_resumable"])
        XCTAssertTrue(coordinator.isSessionOpen, "still recoverable; the session waits")
    }

    func testARepeatedInterruptionNoticeIsIgnoredRatherThanCompounded() {
        var coordinator = started()
        _ = coordinator.handle(.interruptionBegan)

        XCTAssertEqual(coordinator.handle(.interruptionBegan), [], "notification ordering must not drive this into nonsense")
    }

    // MARK: - Route changes

    func testAnInputChangeIsASeamButAnOutputChangeIsNot() {
        var coordinator = started()

        let inputChanged = coordinator.handle(.routeChanged(inputChanged: true))
        XCTAssertTrue(inputChanged.contains(.markDiscontinuity(.routeChange)))
        XCTAssertTrue(inputChanged.contains(.restartEngine))

        var other = started()
        XCTAssertEqual(
            other.handle(.routeChanged(inputChanged: false)), [],
            "unplugging headphones does not put a gap in the microphone recording"
        )
    }

    // MARK: - Media services reset

    func testAMediaServicesResetRebuildsCaptureAndKeepsTheSession() {
        var coordinator = started()

        let commands = coordinator.handle(.mediaServicesWereReset)

        XCTAssertTrue(commands.contains(.markDiscontinuity(.mediaServicesReset)))
        XCTAssertTrue(commands.contains(.restartEngine))
        XCTAssertFalse(commands.contains(.stopSession), "every audio object is invalid; the file is not")
        XCTAssertEqual(coordinator.state, .interrupted(.mediaServicesReset))
    }

    // MARK: - Failure

    func testAnEngineFailureWhileRecordingStillClosesTheSessionDurably() {
        var coordinator = started()

        let commands = coordinator.handle(.engineFailed(code: "engine_start_failed"))

        XCTAssertEqual(commands.prefix(2).map { $0 }, [.stopEngine, .stopSession])
        XCTAssertEqual(coordinator.state, .degraded("engine_start_failed"))
        XCTAssertEqual(
            commands.compactMap(notice).first?.severity, .failure,
            "a recording that stopped on its own must never look like one the user stopped"
        )
    }

    func testAnEngineFailureDuringStartupClosesTheSessionItAlreadyOpened() {
        var coordinator = CaptureCoordinator()
        _ = coordinator.handle(.startRequested)
        _ = coordinator.handle(.permissionResolved(granted: true))

        let commands = coordinator.handle(.engineFailed(code: "engine_start_failed"))

        XCTAssertTrue(commands.contains(.stopSession), "the session was opened, so it is closed rather than abandoned")
    }

    func testFailureAfterAnInterruptionIsStillADurableClose() {
        var coordinator = started()
        _ = coordinator.handle(.interruptionBegan)

        let commands = coordinator.handle(.engineFailed(code: "engine_restart_failed"))

        XCTAssertTrue(commands.contains(.stopSession))
        XCTAssertFalse(coordinator.isSessionOpen)
    }

    // MARK: - Stop

    func testStopClosesTheEngineThenTheSession() {
        var coordinator = started()

        XCTAssertEqual(coordinator.handle(.stopRequested), [.stopEngine, .stopSession])
        XCTAssertEqual(coordinator.state, .finished)
        XCTAssertFalse(coordinator.isSessionOpen)
    }

    func testStoppingWhileInterruptedStillClosesTheSession() {
        var coordinator = started()
        _ = coordinator.handle(.interruptionBegan)

        XCTAssertEqual(coordinator.handle(.stopRequested), [.stopEngine, .stopSession])
    }

    func testStoppingAfterADeniedPermissionClosesNothing() {
        var coordinator = CaptureCoordinator()
        _ = coordinator.handle(.startRequested)
        _ = coordinator.handle(.permissionResolved(granted: false))

        XCTAssertEqual(coordinator.handle(.stopRequested), [], "there was never a session")
    }

    func testEventsAfterStopAreIgnored() {
        var coordinator = started()
        _ = coordinator.handle(.stopRequested)

        XCTAssertEqual(coordinator.handle(.interruptionBegan), [])
        XCTAssertEqual(coordinator.handle(.mediaServicesWereReset), [])
        XCTAssertEqual(coordinator.handle(.stopRequested), [])
        XCTAssertEqual(coordinator.state, .finished)
    }

    // MARK: - Helper

    private func notice(_ command: CaptureCommand) -> CaptureNotice? {
        if case let .surface(notice) = command { return notice }
        return nil
    }
}
