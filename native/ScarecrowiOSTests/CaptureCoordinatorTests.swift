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

    // MARK: - T8: refusing to start

    private func starting() -> CaptureCoordinator {
        var coordinator = CaptureCoordinator()
        _ = coordinator.handle(.startRequested)
        _ = coordinator.handle(.permissionResolved(granted: true))
        return coordinator
    }

    /// The distinction the whole event exists for.  `.degraded` accepts no
    /// `.startRequested` — it falls to the default arm — so a refusal parked
    /// there would mean the user frees space, taps record, and nothing happens
    /// again for the life of the process.  A full phone is a condition the user
    /// clears, not a recorder that has broken.
    func testARefusalReturnsToIdleSoFreeingSpaceIsEnoughToRecordAgain() {
        var coordinator = starting()

        _ = coordinator.handle(.startRefused(remainingSeconds: 12))

        XCTAssertEqual(coordinator.state, .idle)
        XCTAssertEqual(
            coordinator.handle(.startRequested),
            [.requestPermission],
            "the recorder would not start again after the user cleared the condition"
        )
    }

    func testARefusalDoesNotCloseASessionThatWasNeverOpened() {
        var coordinator = starting()

        let commands = coordinator.handle(.startRefused(remainingSeconds: 0))

        XCTAssertFalse(commands.contains(.stopSession), "there is no session to stop; that is the point of refusing at start")
        XCTAssertFalse(commands.contains(.stopEngine))
        XCTAssertFalse(coordinator.isSessionOpen, "the queued startEngine is gated on this and would resurrect capture into nothing")
    }

    /// T8 requires the phone to refuse **and say why**.  A refusal the user
    /// cannot act on is the correct end state with no exit from it.
    func testTheRefusalSaysHowMuchRoomIsLeftAndWhatWouldClearIt() {
        var coordinator = starting()

        let surfaced = coordinator.handle(.startRefused(remainingSeconds: 180)).compactMap(notice)

        let message = try? XCTUnwrap(surfaced.first)
        XCTAssertEqual(surfaced.count, 1)
        XCTAssertEqual(message?.code, "storage_exhausted")
        XCTAssertEqual(message?.severity, .failure)
        XCTAssertEqual(message?.text.contains("about 3 minutes"), true, "the notice did not say how much room is left: \(message?.text ?? "")")
        XCTAssertEqual(message?.text.contains("Free up space"), true, "the notice did not say what to do: \(message?.text ?? "")")
    }

    func testALowReserveWarnsWithoutChangingWhatTheRecorderIsDoing() {
        var coordinator = started()

        let commands = coordinator.handle(.storageLow(remainingSeconds: 2_700))

        XCTAssertEqual(commands.compactMap(notice).map(\.severity), [.warning])
        XCTAssertEqual(commands.compactMap(notice).first?.text.contains("about 45 minutes"), true)
        XCTAssertEqual(coordinator.state, .recording, "a warning stopped the recording, which is what T8 spends its clause refusing to do")
        XCTAssertTrue(coordinator.isAcceptingAudio)
        XCTAssertFalse(commands.contains(.stopSession))
    }

    func testAnUnmeasurableReserveIsSurfacedRatherThanActedOn() {
        var coordinator = started()

        let commands = coordinator.handle(.storageUnmeasurable(reason: "capacity_unavailable"))

        XCTAssertEqual(commands.compactMap(notice).map(\.code), ["storage_unmeasurable"])
        XCTAssertEqual(coordinator.state, .recording)
    }

    /// Accepted in any state on purpose: today the warning arrives just after a
    /// start, but the periodic check that makes "early enough to act on"
    /// actually true will raise it mid-session and during an interruption, and
    /// that consumer should not need a new arm added here to be heard.
    func testAStorageWarningIsHeardInEveryStateARecorderCanBeIn() {
        var interrupted = started()
        _ = interrupted.handle(.interruptionBegan)
        XCTAssertEqual(interrupted.handle(.storageLow(remainingSeconds: 60)).compactMap(notice).count, 1)

        var idle = CaptureCoordinator()
        XCTAssertEqual(idle.handle(.storageLow(remainingSeconds: 60)).compactMap(notice).count, 1)
    }

    // MARK: - Helper

    private func notice(_ command: CaptureCommand) -> CaptureNotice? {
        if case let .surface(notice) = command { return notice }
        return nil
    }
}

/// The mid-session counterpart of `startRefused`: past the line a start would
/// have refused, with a session already open and holding audio.
final class StorageCriticalTests: XCTestCase {
    func testACriticalReserveIsSurfacedAsAFailureAndChangesNothingElse() {
        var coordinator = CaptureCoordinator()
        _ = coordinator.handle(.startRequested)
        _ = coordinator.handle(.permissionResolved(granted: true))
        _ = coordinator.handle(.engineStarted)

        let commands = coordinator.handle(.storageCritical(remainingSeconds: 120))

        XCTAssertEqual(coordinator.state, .recording)
        XCTAssertEqual(commands.count, 1, "a storage warning asked the recorder to do something")
        guard case let .surface(notice) = commands[0] else { return XCTFail("expected a notice") }
        XCTAssertEqual(notice.code, "storage_critical")
        XCTAssertEqual(notice.severity, .failure)
        XCTAssertTrue(notice.text.contains("about 2 minutes"))
    }

    /// It says the recording will stop, and does not stop it.  The two halves
    /// are the same decision: the writer failing on a real write is the failure
    /// discovered when it happens, rather than pre-empted by a timer's estimate.
    func testACriticalReserveNeverClosesTheSession() {
        var coordinator = CaptureCoordinator()
        _ = coordinator.handle(.startRequested)
        _ = coordinator.handle(.permissionResolved(granted: true))
        _ = coordinator.handle(.engineStarted)

        for command in coordinator.handle(.storageCritical(remainingSeconds: 30)) {
            if case .stopSession = command { XCTFail("a storage warning closed an open session") }
            if case .stopEngine = command { XCTFail("a storage warning stopped the engine") }
        }
        XCTAssertTrue(coordinator.isSessionOpen)
    }

    func testItIsAcceptedWhileInterruptedToo() {
        var coordinator = CaptureCoordinator()
        _ = coordinator.handle(.startRequested)
        _ = coordinator.handle(.permissionResolved(granted: true))
        _ = coordinator.handle(.engineStarted)
        _ = coordinator.handle(.interruptionBegan)

        let commands = coordinator.handle(.storageCritical(remainingSeconds: 60))
        guard case let .surface(notice) = commands.first else { return XCTFail("expected a notice") }
        XCTAssertEqual(notice.code, "storage_critical")
    }
}
