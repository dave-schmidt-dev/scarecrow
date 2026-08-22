import XCTest

/// End-to-end through policy, framing and durability, with the hardware replaced
/// by a fake at the one protocol boundary.  Every assertion is about the session
/// directory that lands on disk, because that is the artefact.
final class CaptureSessionControllerTests: XCTestCase {
    private var root: URL!

    override func setUpWithError() throws {
        root = URL(fileURLWithPath: NSTemporaryDirectory())
            .appendingPathComponent("scarecrow-ios-controller-\(UUID().uuidString)")
    }

    override func tearDownWithError() throws {
        try? FileManager.default.removeItem(at: root)
    }

    /// Stands in for AVAudioEngine.  Records what it was asked to do and lets a
    /// test push samples and events at exactly the moment it wants to.
    private final class FakeEngine: CaptureEngine {
        var onSamples: (([Int16], UInt64) -> Void)?
        var onEvent: ((CaptureEvent) -> Void)?
        private(set) var startCount = 0
        private(set) var stopCount = 0
        var startError: Error?
        var isRunning = false
        /// Frames the engine hands over while being torn down — the real
        /// AVAudioEngine can deliver a tap callback that was already in flight
        /// when `stop()` was called.
        var framesDeliveredDuringStop = 0

        func start() throws {
            if let startError { throw startError }
            startCount += 1
            isRunning = true
        }

        func stop() {
            stopCount += 1
            isRunning = false
            if framesDeliveredDuringStop > 0 {
                let count = framesDeliveredDuringStop
                framesDeliveredDuringStop = 0
                onSamples?(Array(repeating: 500, count: 320 * count), 0)
            }
        }

        /// One 20 ms frame's worth of audio at the given host time.
        func emit(frames count: Int, from hostTimestampNS: UInt64 = 0, value: Int16 = 1_000) {
            onSamples?(Array(repeating: value, count: 320 * count), hostTimestampNS)
        }
    }

    /// Stands in for the repeating timer.  Records that it was armed and lets a
    /// test decide when a tick happens, so the periodic check is exercised at
    /// wall-clock speed zero rather than by sleeping through a real interval.
    private final class FakeScheduler {
        private(set) var armedIntervals: [TimeInterval] = []
        private(set) var cancelCount = 0
        private var body: (() -> Void)?

        var isArmed: Bool { body != nil }

        func schedule(_ interval: TimeInterval, _ body: @escaping () -> Void) -> () -> Void {
            armedIntervals.append(interval)
            self.body = body
            return { [weak self] in
                self?.cancelCount += 1
                self?.body = nil
            }
        }

        func tick() { body?() }

        /// The handler a real `DispatchSourceTimer.cancel()` does not wait for.
        /// Cancelling stops future ticks; it does nothing about one already
        /// inside its handler, so a test that only ever ticks a live timer never
        /// looks at the window where the session closes underneath one.
        private var retained: (() -> Void)?
        func retainForInFlightTest() { retained = body }
        func tickAsIfAlreadyInFlight() { retained?() }
    }

    private func makeController(
        engine: FakeEngine,
        granted: Bool = true,
        notices: @escaping (CaptureNotice) -> Void = { _ in },
        availableBytes: @escaping (URL) -> Int64? = { _ in .max },
        scheduler: FakeScheduler? = nil
    ) -> CaptureSessionController {
        CaptureSessionController(
            recordingsRoot: root,
            producer: ProducerIdentity(deviceID: "opaque", platform: "iOS 26.5", appVersion: "1.0.0 (1)"),
            engine: engine,
            requestPermission: { completion in completion(granted) },
            onStatus: notices,
            now: { Date(timeIntervalSince1970: 1_755_800_000) },
            availableBytes: availableBytes,
            scheduleStorageChecks: { interval, body in
                guard let scheduler else { return {} }
                return scheduler.schedule(interval, body)
            }
        )
    }

    /// Free bytes that leave exactly `seconds` of recording after the transfer
    /// headroom is taken out.  Expressed this way because the assertions are
    /// about rungs, which are in seconds, and a byte count in the test would
    /// silently stop meaning what it says the day the sample rate moves.
    private func bytesLeaving(seconds: Int) -> Int64 {
        Int64(seconds) * Int64(StorageReserve.bytesPerSecond(sampleRate: 16_000))
            + Int64(StorageReserve.Floor().transferHeadroomBytes)
    }

    // MARK: - The periodic reserve check

    func testTheReserveCheckIsArmedForTheLifeOfTheSessionAndNotBeyondIt() {
        let engine = FakeEngine()
        let scheduler = FakeScheduler()
        let controller = makeController(engine: engine, scheduler: scheduler)

        XCTAssertFalse(scheduler.isArmed, "armed before anything was recording")
        controller.start()
        XCTAssertTrue(scheduler.isArmed)
        XCTAssertEqual(scheduler.armedIntervals, [60])

        _ = controller.stop()
        XCTAssertFalse(scheduler.isArmed, "still checking free space after the session closed")
        XCTAssertEqual(scheduler.cancelCount, 1)
    }

    /// A tick that arrives while the last one is unwinding, after the session
    /// closed, has nothing to say to somebody who is no longer recording.
    func testATickAfterTheSessionClosedSaysNothing() {
        let engine = FakeEngine()
        let scheduler = FakeScheduler()
        var surfaced: [CaptureNotice] = []
        var free = bytesLeaving(seconds: 100_000)
        let controller = makeController(
            engine: engine, notices: { surfaced.append($0) },
            availableBytes: { _ in free }, scheduler: scheduler
        )

        controller.start()
        _ = controller.stop()
        free = 0
        surfaced.removeAll()
        controller.checkStorage()

        XCTAssertTrue(surfaced.isEmpty)
    }

    /// A tick that was already inside its handler when the session closed.
    ///
    /// `cancel()` does not wait for a running handler, so the measurement — a
    /// filesystem call, deliberately made off the lock — can be overtaken by
    /// `stop()`.  The coordinator accepts a storage event in every state,
    /// `.finished` included, so without a second check the user is told how much
    /// room is left for a recording that has already ended.  The close is driven
    /// from inside `availableBytes` because that is exactly where the real
    /// overtaking happens.
    /// The assumption `.stopSession`'s disarm-after-the-guard rests on: a start
    /// that never produced a writer never armed a timer either, so there is
    /// nothing for the nil-writer path to stop.  Pinned rather than defended
    /// against, because a defence against an unreachable case is indistinguishable
    /// from one that is doing something.
    func testAStartThatNeverOpenedASessionArmsNoTimerToStop() {
        let engine = FakeEngine()
        let scheduler = FakeScheduler()
        let controller = makeController(
            engine: engine, granted: false, scheduler: scheduler
        )

        controller.start()

        XCTAssertFalse(scheduler.isArmed, "armed a reserve check with no session behind it")
        _ = controller.stop()
        XCTAssertEqual(scheduler.cancelCount, 0, "cancelled a timer that was never armed")
    }

    func testATickOvertakenByStopDoesNotWarnAboutARecordingThatEnded() {
        let engine = FakeEngine()
        let scheduler = FakeScheduler()
        var surfaced: [CaptureNotice] = []
        var free: Int64 = .max
        // Armed only after `start()`, because `availableBytes` is also what the
        // writer consults for its start-time reserve check.  Arming it at
        // construction closed the session during `start()` instead, and the tick
        // then returned at the first guard — a test that passed for a reason
        // that had nothing to do with what it claimed to be checking.
        var closeMidMeasurement: (() -> Void)?
        let controller = makeController(
            engine: engine, notices: { surfaced.append($0) },
            availableBytes: { _ in
                closeMidMeasurement?()
                closeMidMeasurement = nil
                return free
            },
            scheduler: scheduler
        )

        controller.start()
        scheduler.retainForInFlightTest()
        free = self.bytesLeaving(seconds: 100)
        closeMidMeasurement = { _ = controller.stop() }
        surfaced.removeAll()
        scheduler.tickAsIfAlreadyInFlight()

        XCTAssertEqual(controller.state, .finished)
        XCTAssertTrue(
            surfaced.filter { $0.code.hasPrefix("storage") }.isEmpty,
            "warned about free space for a session that had already closed: "
                + surfaced.map(\.code).joined(separator: ",")
        )
    }

    /// The whole point of the periodic check: a session that began with plenty
    /// of room and ran until it did not.
    func testAReserveThatFallsMidSessionIsAnnouncedWhenItCrossesARung() {
        let engine = FakeEngine()
        let scheduler = FakeScheduler()
        var surfaced: [CaptureNotice] = []
        var free = bytesLeaving(seconds: 100_000)
        let controller = makeController(
            engine: engine, notices: { surfaced.append($0) },
            availableBytes: { _ in free }, scheduler: scheduler
        )

        controller.start()
        XCTAssertEqual(surfaced.map(\.code), ["recording"], "a healthy start should say nothing about storage")

        free = bytesLeaving(seconds: 1_500)
        scheduler.tick()
        XCTAssertEqual(surfaced.map(\.code), ["recording", "storage_low"])

        // Same band, one tick later.  A warning repeated every minute is a
        // warning people learn to read past.
        free = bytesLeaving(seconds: 1_400)
        scheduler.tick()
        XCTAssertEqual(surfaced.map(\.code), ["recording", "storage_low"])

        free = bytesLeaving(seconds: 800)
        scheduler.tick()
        XCTAssertEqual(surfaced.map(\.code), ["recording", "storage_low", "storage_low"])
    }

    /// A reserve past the line a *start* would have refused, mid-session.  It is
    /// surfaced as a failure and the recording carries on: the audio already on
    /// disk is exactly what stopping to protect the disk would abandon.
    func testAReserveBelowTheRefusalLineMidSessionWarnsAndDoesNotStop() {
        let engine = FakeEngine()
        let scheduler = FakeScheduler()
        var surfaced: [CaptureNotice] = []
        var free = bytesLeaving(seconds: 100_000)
        let controller = makeController(
            engine: engine, notices: { surfaced.append($0) },
            availableBytes: { _ in free }, scheduler: scheduler
        )

        controller.start()
        free = bytesLeaving(seconds: 120)
        scheduler.tick()

        XCTAssertEqual(surfaced.last?.code, "storage_critical")
        XCTAssertEqual(surfaced.last?.severity, .failure)
        XCTAssertEqual(controller.state, .recording, "a timer stopped an always-on recorder")
        XCTAssertEqual(engine.stopCount, 0)
        XCTAssertNil(controller.sessionDirectory, "the session was closed by a storage warning")
    }

    /// The start-time reading and the first tick are the same question asked
    /// twice.  Routing both through one watch is what stops the second one
    /// repeating the first.
    func testTheFirstTickDoesNotRepeatWhatTheStartAlreadySaid() {
        let engine = FakeEngine()
        let scheduler = FakeScheduler()
        var surfaced: [CaptureNotice] = []
        let free = bytesLeaving(seconds: 1_500)
        let controller = makeController(
            engine: engine, notices: { surfaced.append($0) },
            availableBytes: { _ in free }, scheduler: scheduler
        )

        controller.start()
        XCTAssertEqual(surfaced.map(\.code), ["recording", "storage_low"])
        scheduler.tick()
        XCTAssertEqual(surfaced.map(\.code), ["recording", "storage_low"])
    }

    /// The assumption the storage watch rests on, pinned so that changing it
    /// breaks here rather than somewhere subtler.
    ///
    /// `.finished` is terminal, so a controller records one session and the
    /// announcement ladder cannot leak into a second one — there is no second
    /// one. Make the coordinator restartable and this fails, which is the point:
    /// the watch would then need resetting at `.startSession` and nothing else
    /// in the type would say so.
    func testAControllerRecordsOneSessionSoTheLadderCannotOutliveIt() {
        let engine = FakeEngine()
        let scheduler = FakeScheduler()
        var surfaced: [CaptureNotice] = []
        let controller = makeController(
            engine: engine, notices: { surfaced.append($0) },
            availableBytes: { _ in self.bytesLeaving(seconds: 1_500) }, scheduler: scheduler
        )

        controller.start()
        _ = controller.stop()
        surfaced.removeAll()
        controller.start()

        XCTAssertTrue(surfaced.isEmpty, "a finished controller started a second session")
        XCTAssertEqual(controller.state, .finished)
        XCTAssertFalse(scheduler.isArmed, "a finished controller re-armed the reserve check")
    }

    /// A measurement that stops working mid-session is a condition, and one that
    /// keeps failing is not a new one every minute.
    func testAMeasurementThatBreaksMidSessionIsSaidOnceRatherThanEveryTick() {
        let engine = FakeEngine()
        let scheduler = FakeScheduler()
        var surfaced: [CaptureNotice] = []
        var free: Int64? = bytesLeaving(seconds: 100_000)
        let controller = makeController(
            engine: engine, notices: { surfaced.append($0) },
            availableBytes: { _ in free }, scheduler: scheduler
        )

        controller.start()
        free = nil
        scheduler.tick()
        scheduler.tick()

        XCTAssertEqual(surfaced.map(\.code), ["recording", "storage_unmeasurable"])
    }

    // MARK: - T8: a full phone

    /// The end-to-end shape of the refusal: nothing on disk, no microphone
    /// opened, one notice that says why, and a recorder that can be asked again.
    func testAFullPhoneRefusesTheWholeStartRatherThanHalfOfIt() throws {
        let engine = FakeEngine()
        var surfaced: [CaptureNotice] = []
        let controller = makeController(engine: engine, notices: { surfaced.append($0) }, availableBytes: { _ in 0 })

        controller.start()

        XCTAssertEqual(
            engine.startCount, 0,
            "the microphone was opened for a session that does not exist; the coordinator's isSessionOpen gate is what stops this"
        )
        XCTAssertEqual(surfaced.map(\.code), ["storage_exhausted"])
        XCTAssertEqual(controller.state, .idle)
        XCTAssertEqual(
            try FileManager.default.contentsOfDirectory(atPath: root.path),
            [],
            "a refused start left a directory behind"
        )
        XCTAssertNil(controller.stop(), "there was never a session to close")
    }

    /// The warning is discovered in the middle of `session.start()` and the
    /// coordinator surfaces "Recording" a few milliseconds later.  Raised where
    /// it is found, the storage warning is the notice the user never sees — and
    /// T8 asks for one early enough to act on, which a notice overwritten before
    /// it renders is not.
    func testALowReserveIsSaidAfterRecordingStartsRatherThanBeingOverwrittenByIt() throws {
        let engine = FakeEngine()
        var surfaced: [CaptureNotice] = []
        let bytes = Int64(SessionManifest.defaultChunkBytes) + 1_200 * 32_000
        let controller = makeController(engine: engine, notices: { surfaced.append($0) }, availableBytes: { _ in bytes })

        controller.start()
        defer { _ = controller.stop() }

        XCTAssertEqual(surfaced.map(\.code), ["recording", "storage_low"])
        XCTAssertEqual(surfaced.last?.text.contains("about 20 minutes"), true)
        XCTAssertEqual(controller.state, .recording, "the warning stopped the recording")
    }

    /// An engine that fails takes the storage warning with it: "could not start
    /// recording" is the condition now, and following it with a note about free
    /// space would describe a recording that is not happening.
    func testAStorageWarningIsDroppedWhenTheEngineFailsRatherThanTrailingTheFailure() throws {
        let engine = FakeEngine()
        engine.startError = NSError(domain: "test", code: 1)
        var surfaced: [CaptureNotice] = []
        let bytes = Int64(SessionManifest.defaultChunkBytes) + 1_200 * 32_000
        let controller = makeController(engine: engine, notices: { surfaced.append($0) }, availableBytes: { _ in bytes })

        controller.start()

        XCTAssertEqual(surfaced.map(\.code), ["engine_start_failed"])
    }

    /// A phone whose free space cannot be read still records.  The condition is
    /// surfaced because INV-6 requires it, and it is surfaced *after* the
    /// recording notice for the same reason the low warning is.
    func testAnUnreadableReserveRecordsAndSaysItCouldNotCheck() throws {
        let engine = FakeEngine()
        var surfaced: [CaptureNotice] = []
        let controller = makeController(engine: engine, notices: { surfaced.append($0) }, availableBytes: { _ in nil })

        controller.start()
        engine.emit(frames: 5)
        let report = try XCTUnwrap(controller.stop())

        XCTAssertEqual(surfaced.map(\.code), ["recording", "storage_unmeasurable"])
        XCTAssertTrue(report.isTransferable, "a failed measurement cost the session")
    }

    private func events(in directory: URL) throws -> [[String: Any]] {
        let text = try String(contentsOf: directory.appendingPathComponent("transcript.jsonl"), encoding: .utf8)
        return try text.split(separator: "\n").map {
            try XCTUnwrap(JSONSerialization.jsonObject(with: Data($0.utf8)) as? [String: Any])
        }
    }

    // MARK: - Happy path

    func testAFullSessionLandsOnDiskAsATransferableDirectory() throws {
        let engine = FakeEngine()
        let controller = makeController(engine: engine)

        controller.start()
        engine.emit(frames: 10)
        let report = try XCTUnwrap(controller.stop())

        XCTAssertEqual(engine.startCount, 1)
        XCTAssertEqual(engine.stopCount, 1)
        XCTAssertEqual(report.nearSamples, 3_200)
        XCTAssertTrue(report.cleanClose)
        XCTAssertTrue(report.isTransferable)
        let recorded = try events(in: report.sessionDirectory)
        XCTAssertEqual(recorded.first?["type"] as? String, "session_start")
        XCTAssertEqual(recorded.last?["type"] as? String, "session_metrics")
    }

    func testTheTailHeldByTheFramingCoreIsFlushedIntoTheFile() throws {
        let engine = FakeEngine()
        let controller = makeController(engine: engine)
        controller.start()

        // 100 samples is well under one 320-sample frame, so it exists only in
        // the producer's carry until stop asks for it.
        controller.dispatch(.engineStarted)
        engine.onSamples?(Array(repeating: 7, count: 100), 0)
        let report = try XCTUnwrap(controller.stop())

        XCTAssertEqual(report.nearSamples, 100, "a partial frame at stop is the end of the recording, not scratch")
    }

    // MARK: - Permission

    func testADeniedMicrophoneCreatesNoSessionDirectory() {
        let engine = FakeEngine()
        var surfaced: [CaptureNotice] = []
        let controller = makeController(engine: engine, granted: false) { surfaced.append($0) }

        controller.start()

        XCTAssertEqual(engine.startCount, 0)
        XCTAssertEqual(surfaced.map(\.code), ["microphone_denied"])
        XCTAssertFalse(
            FileManager.default.fileExists(atPath: root.path),
            "a refusal must not litter the device with empty sessions"
        )
    }

    // MARK: - Interruption

    func testAnInterruptionKeepsOneSessionRatherThanSplittingIt() throws {
        let engine = FakeEngine()
        let controller = makeController(engine: engine)
        controller.start()
        engine.emit(frames: 5)

        controller.dispatch(.interruptionBegan)
        controller.dispatch(.interruptionEnded(shouldResume: true))
        engine.emit(frames: 5, from: 5_000_000_000)
        let report = try XCTUnwrap(controller.stop())

        XCTAssertEqual(report.nearSamples, 3_200, "audio from both sides of the call is in one file")
        XCTAssertEqual(report.discontinuities, 2, "the gap is declared at both ends, not smoothed over")
        let recorded = try events(in: report.sessionDirectory)
        XCTAssertEqual(recorded.filter { $0["type"] as? String == "session_start" }.count, 1)
        XCTAssertEqual(
            recorded.compactMap { $0["reason"] as? String },
            ["interruption_began", "interruption_ended"]
        )
    }

    func testBuffersInFlightWhenAnInterruptionArrivesAreStillRecorded() throws {
        let engine = FakeEngine()
        let controller = makeController(engine: engine)
        controller.start()
        engine.emit(frames: 2)

        // The policy emits stopEngine *before* markDiscontinuity precisely so a
        // callback already in flight lands in the epoch it was captured in. If
        // the gate closed when the notification arrived instead, this audio —
        // real audio, from before the call started — would be discarded.
        engine.framesDeliveredDuringStop = 2
        controller.dispatch(.interruptionBegan)
        let report = try XCTUnwrap(controller.stop())

        XCTAssertEqual(controller.staleSamplesDiscarded, 0, "audio captured before the gap is not stale")
        XCTAssertEqual(report.nearSamples, 1_280, "all four frames are in the file")
        XCTAssertTrue(report.cleanClose)
    }

    func testAudioArrivingAfterTheGapIsDeclaredIsCountedNotWritten() throws {
        let engine = FakeEngine()
        let controller = makeController(engine: engine)
        controller.start()
        engine.emit(frames: 2)
        controller.dispatch(.interruptionBegan)

        // A late buffer from a stream that has not fully torn down yet.
        engine.emit(frames: 3)
        let report = try XCTUnwrap(controller.stop())

        XCTAssertEqual(controller.staleSamplesDiscarded, 960)
        XCTAssertEqual(report.nearSamples, 640, "stale audio is not smuggled into the epoch after the gap")
    }

    // MARK: - Failure

    func testAnEngineThatWillNotStartClosesTheSessionItOpened() throws {
        let engine = FakeEngine()
        engine.startError = SessionWriterError.startFailed(code: "engine_start_failed", detail: "fake")
        var surfaced: [CaptureNotice] = []
        let controller = makeController(engine: engine) { surfaced.append($0) }

        controller.start()

        let report = try XCTUnwrap(controller.sessionDirectory)
        XCTAssertFalse(
            FileManager.default.fileExists(atPath: report.appendingPathComponent(".active").path),
            "a session that could never record is still closed properly"
        )
        XCTAssertEqual(surfaced.map(\.severity), [.failure])
        XCTAssertEqual(engine.startCount, 0)
    }

    func testAMediaServicesResetRebuildsCaptureWithoutLosingWhatWasRecorded() throws {
        let engine = FakeEngine()
        let controller = makeController(engine: engine)
        controller.start()
        engine.emit(frames: 4)

        controller.dispatch(.mediaServicesWereReset)
        controller.dispatch(.engineStarted)
        engine.emit(frames: 4, from: 9_000_000_000)
        let report = try XCTUnwrap(controller.stop())

        XCTAssertEqual(engine.startCount, 2, "the engine is rebuilt, not resumed")
        XCTAssertEqual(report.nearSamples, 2_560)
        XCTAssertEqual(report.discontinuities, 1)
        XCTAssertTrue(report.cleanClose)
    }

    func testStopIsSafeWhenNothingWasEverStarted() {
        let engine = FakeEngine()
        let controller = makeController(engine: engine)

        XCTAssertNil(controller.stop())
        XCTAssertEqual(engine.stopCount, 0)
    }
}
