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

    private func makeController(
        engine: FakeEngine,
        granted: Bool = true,
        notices: @escaping (CaptureNotice) -> Void = { _ in },
        availableBytes: @escaping (URL) -> Int64? = { _ in .max }
    ) -> CaptureSessionController {
        CaptureSessionController(
            recordingsRoot: root,
            producer: ProducerIdentity(deviceID: "opaque", platform: "iOS 26.5", appVersion: "1.0.0 (1)"),
            engine: engine,
            requestPermission: { completion in completion(granted) },
            onStatus: notices,
            now: { Date(timeIntervalSince1970: 1_755_800_000) },
            availableBytes: availableBytes
        )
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
