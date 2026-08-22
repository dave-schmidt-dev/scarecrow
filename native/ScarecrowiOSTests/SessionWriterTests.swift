import XCTest

/// The on-device half of INV-1/INV-2/INV-4/INV-6 and the contract's R2/R4/R5.
/// Every assertion here is about a file on disk, because that is the only thing
/// the receiving Mac will ever see.
final class SessionWriterTests: XCTestCase {
    private var root: URL!

    override func setUpWithError() throws {
        root = URL(fileURLWithPath: NSTemporaryDirectory())
            .appendingPathComponent("scarecrow-ios-tests-\(UUID().uuidString)")
    }

    override func tearDownWithError() throws {
        try? FileManager.default.removeItem(at: root)
    }

    private func makeWriter(
        at date: Date = Date(timeIntervalSince1970: 1_755_800_000),
        rootedAt overrideRoot: URL? = nil,
        capacity: Int = 4_096,
        deviceID: String? = "opaque-device-id",
        clock: (() -> Date)? = nil,
        storageFloor: StorageReserve.Floor = StorageReserve.Floor(),
        availableBytes: @escaping (URL) -> Int64? = { _ in .max },
        onStorage: @escaping (StorageReserve.Verdict) -> Void = { _ in }
    ) -> IOSSessionWriter {
        IOSSessionWriter(
            recordingsRoot: overrideRoot ?? root,
            producer: ProducerIdentity(
                deviceID: deviceID,
                platform: "iOS 26.5",
                appVersion: "1.0.0 (1)"
            ),
            queueCapacity: capacity,
            now: clock ?? { date },
            storageFloor: storageFloor,
            availableBytes: availableBytes,
            onStorage: onStorage
        )
    }

    private func frames(_ count: Int, sampleValue: Int16 = 1_234) -> FrameProduction {
        var producer = FrameProducer()
        return producer.ingest(
            samples: Array(repeating: sampleValue, count: 320 * count),
            hostTimestampNS: 0
        )
    }

    // MARK: - T8: the phone stops recording before it deletes a recording

    /// The refusal itself, and the assertion that matters more than the throw:
    /// nothing was created.  A refusal that still leaves a session directory
    /// behind is the failure it was written to prevent, one directory shallower
    /// — the sweep would find it, it would carry no transcript, and the
    /// `noTranscript` branch would take its marker off.
    func testAPhoneWithNoRoomIsNeverAskedToOpenASession() throws {
        let writer = makeWriter(availableBytes: { _ in 0 })

        XCTAssertThrowsError(try writer.start()) { error in
            guard case let .storageRefused(remaining)? = error as? SessionWriterError else {
                return XCTFail("expected a refusal, got \(error)")
            }
            XCTAssertEqual(remaining, 0)
            XCTAssertEqual((error as? SessionWriterError)?.code, "storage_exhausted")
        }

        XCTAssertEqual(
            try FileManager.default.contentsOfDirectory(atPath: root.path),
            [],
            "a refused start left something behind; the refusal has to cost nothing"
        )
    }

    /// The bug this would have shipped with: the capacity query used to run
    /// before anything created the root, and a query against a path that is not
    /// there returns nothing.  Every first launch on every device would have
    /// reported "could not check free space".
    func testTheReserveIsMeasuredAgainstADirectoryThatAlreadyExists() throws {
        XCTAssertFalse(FileManager.default.fileExists(atPath: root.path), "the root exists before start; this test proves nothing")

        var measured: [URL] = []
        let writer = makeWriter(availableBytes: { url in
            measured.append(url)
            return .max
        })
        _ = try writer.start()
        defer { _ = writer.stop() }

        XCTAssertEqual(measured.count, 1, "the reserve is measured once per start, or the number on screen is not the number that decided")
        let measuredPath = try XCTUnwrap(measured.first)
        XCTAssertTrue(
            FileManager.default.fileExists(atPath: measuredPath.path),
            "measured a path that did not exist yet; every first launch would read as unmeasurable"
        )
    }

    func testAReserveThatCouldNotBeMeasuredStartsTheSessionAndSaysSo() throws {
        var verdicts: [StorageReserve.Verdict] = []
        let writer = makeWriter(availableBytes: { _ in nil }, onStorage: { verdicts.append($0) })

        let directory = try writer.start()
        defer { _ = writer.stop() }

        XCTAssertTrue(
            FileManager.default.fileExists(atPath: directory.appendingPathComponent("transcript.jsonl").path),
            "a failed measurement stopped the recorder; it is not evidence of a full disk"
        )
        XCTAssertEqual(verdicts, [.unmeasurable("capacity_unavailable")])
    }

    func testALowReserveRecordsAndReportsRatherThanChoosingOneOfThem() throws {
        var verdicts: [StorageReserve.Verdict] = []
        // One hour of headroom plus half an hour of audio: inside the warning
        // band, well clear of the refusal.
        let bytes = Int64(SessionManifest.defaultChunkBytes) + 1_800 * 32_000
        let writer = makeWriter(availableBytes: { _ in bytes }, onStorage: { verdicts.append($0) })

        let directory = try writer.start()
        writer.enqueue(frames(5))
        let report = writer.stop()

        XCTAssertEqual(verdicts, [.low(remainingSeconds: 1_800)])
        XCTAssertEqual(report.sessionDirectory, directory)
        XCTAssertTrue(report.isTransferable, "the warning cost the session")
    }

    /// INV-6, at the one place a start-time condition can be lost: `start()`
    /// returns a URL and throws an error, and neither shape carries a condition
    /// that stopped nothing.  If this callback ever fires zero times, `.low` and
    /// `.unmeasurable` have nowhere to go and both vanish silently.
    func testEveryStartReportsExactlyOneVerdictIncludingTheOnesThatChangeNothing() throws {
        var verdicts: [StorageReserve.Verdict] = []
        let writer = makeWriter(availableBytes: { _ in .max }, onStorage: { verdicts.append($0) })
        _ = try writer.start()
        defer { _ = writer.stop() }
        XCTAssertEqual(verdicts.count, 1)
        if case .sufficient = try XCTUnwrap(verdicts.first) {} else {
            XCTFail("an empty phone did not read as sufficient: \(verdicts)")
        }
    }

    /// Parses a session directory name back to an instant using the same
    /// local-timezone rule the contract states, so the assertion is about the
    /// naming rule rather than about the timezone this test happens to run in.
    private static func parseDirectoryName(_ name: String) -> Date? {
        let formatter = DateFormatter()
        formatter.dateFormat = "yyyy-MM-dd_HH-mm-ss"
        formatter.locale = Locale(identifier: "en_US_POSIX")
        return formatter.date(from: name)
    }

    private func events(in directory: URL) throws -> [[String: Any]] {
        let text = try String(contentsOf: directory.appendingPathComponent("transcript.jsonl"), encoding: .utf8)
        return try text
            .split(separator: "\n")
            .map { try XCTUnwrap(JSONSerialization.jsonObject(with: Data($0.utf8)) as? [String: Any]) }
    }

    // MARK: - Start

    func testStartCreatesAContractShapedSessionDirectory() throws {
        let writer = makeWriter()
        let directory = try writer.start()
        defer { _ = writer.stop() }

        // The contract names the directory in *local* time, so pinning a
        // literal string would pin this machine's timezone into the test.
        // Assert the shape, then prove it round-trips to the session's start.
        let name = directory.lastPathComponent
        XCTAssertNotNil(
            name.range(of: #"^\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}$"#, options: .regularExpression),
            "unexpected session directory name: \(name)"
        )
        XCTAssertEqual(SessionWriterTests.parseDirectoryName(name), Date(timeIntervalSince1970: 1_755_800_000))

        let attributes = try FileManager.default.attributesOfItem(atPath: directory.path)
        XCTAssertEqual(attributes[.posixPermissions] as? Int, 0o700, "a session directory is 0700")

        XCTAssertTrue(FileManager.default.fileExists(atPath: directory.appendingPathComponent("audio.wav").path))
        XCTAssertTrue(FileManager.default.fileExists(atPath: directory.appendingPathComponent("transcript.jsonl").path))
        XCTAssertTrue(
            FileManager.default.fileExists(atPath: directory.appendingPathComponent("audio.wav.incomplete").path),
            "the file is incomplete until its close is proven"
        )
    }

    func testSessionStartIsWrittenAndFlushedBeforeAnyAudio() throws {
        let writer = makeWriter()
        let directory = try writer.start()
        defer { _ = writer.stop() }

        // Read from disk, not from memory: "flushed before capture is enabled".
        let recorded = try events(in: directory)
        XCTAssertEqual(recorded.count, 1)
        let start = try XCTUnwrap(recorded.first)
        XCTAssertEqual(start["type"] as? String, "session_start")
        XCTAssertEqual(start["schema_version"] as? Int, 1)
        XCTAssertEqual(start["owner"] as? String, "ios.session.writer")
    }

    func testOriginAndSourceSetAreDeclaredNotInferred() throws {
        let writer = makeWriter()
        let directory = try writer.start()
        defer { _ = writer.stop() }

        let start = try XCTUnwrap(events(in: directory).first)
        let producer = try XCTUnwrap(start["producer"] as? [String: Any])
        XCTAssertEqual(producer["kind"] as? String, "ios")
        XCTAssertEqual(producer["device_id"] as? String, "opaque-device-id")
        XCTAssertEqual(producer["platform"] as? String, "iOS 26.5")
        XCTAssertEqual(start["sources"] as? [String], ["near"], "R2: near-only is declared once, here")
        XCTAssertFalse(
            FileManager.default.fileExists(atPath: directory.appendingPathComponent("audio_sys.wav").path),
            "iOS has no far source; the absence is declared, not accidental"
        )
    }

    func testActiveMarkerNamesTheOwnerDevice() throws {
        let writer = makeWriter()
        let directory = try writer.start()
        defer { _ = writer.stop() }

        let data = try Data(contentsOf: directory.appendingPathComponent(".active"))
        let marker = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
        XCTAssertEqual(marker["phase"] as? String, "recording")
        XCTAssertEqual(marker["session_id"] as? String, directory.lastPathComponent)
        let owner = try XCTUnwrap(marker["owner_device"] as? [String: Any])
        // R4: without this, a Mac evaluating the PID answers a question about
        // some unrelated local process and calls it liveness.
        XCTAssertEqual(owner["kind"] as? String, "ios")
        XCTAssertEqual(owner["id"] as? String, "opaque-device-id")
    }

    /// R4.1, read from the other end: a field that is absent is evaluated
    /// locally, which is right.  A field carrying an id this device can never
    /// reproduce is *not evaluable* forever — the session is protected in
    /// perpetuity and disappears from recovery, reporting and cleanup at once.
    /// So an id that did not persist is omitted, not invented.
    func testAnUnpersistedDeviceIdIsOmittedRatherThanInvented() throws {
        let writer = makeWriter(deviceID: nil)
        let directory = try writer.start()
        defer { _ = writer.stop() }

        let data = try Data(contentsOf: directory.appendingPathComponent(".active"))
        let marker = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
        XCTAssertNil(marker["owner_device"], "an unevaluable owner is worse than no owner")
        // The rest of the marker still has to be there: this is a session with
        // an unknown owner, not a session with no marker.
        XCTAssertEqual(marker["phase"] as? String, "recording")
        XCTAssertNotNil(marker["pid"])

        let start = try XCTUnwrap(events(in: directory).first)
        let producer = try XCTUnwrap(start["producer"] as? [String: Any])
        XCTAssertNil(producer["device_id"])
        // Origin is still declared (R2).  What is unknown is *which* iPhone,
        // not that the session came from one.
        XCTAssertEqual(producer["kind"] as? String, "ios")
        XCTAssertEqual(producer["platform"] as? String, "iOS 26.5")
    }

    func testSecondSessionInTheSameSecondGetsASuffixRatherThanSharingADirectory() throws {
        let first = makeWriter()
        let firstDirectory = try first.start()
        _ = first.stop()

        let second = makeWriter()
        let secondDirectory = try second.start()
        defer { _ = second.stop() }

        XCTAssertEqual(secondDirectory.lastPathComponent, firstDirectory.lastPathComponent + "-2")
        XCTAssertNotEqual(firstDirectory, secondDirectory, "two sessions never share a directory")
    }

    // MARK: - Audio durability

    func testAudioIsWrittenAsLittleEndianS16AndTheHeaderIsPatchedOnClose() throws {
        let writer = makeWriter()
        let directory = try writer.start()
        writer.enqueue(frames(3, sampleValue: -2))

        let report = writer.stop()

        XCTAssertEqual(report.nearSamples, 960)
        let wav = try Data(contentsOf: directory.appendingPathComponent("audio.wav"))
        XCTAssertEqual(wav.count, 44 + 960 * 2)

        func uint32(at offset: Int) -> UInt32 {
            wav[offset..<offset + 4].reduce(0) { $0 | UInt32($1) << (8 * UInt32(wav.distance(from: offset, to: 0) == 0 ? 0 : 0)) }
        }
        XCTAssertEqual(String(decoding: wav[0..<4], as: UTF8.self), "RIFF")
        XCTAssertEqual(String(decoding: wav[8..<12], as: UTF8.self), "WAVE")
        XCTAssertEqual(String(decoding: wav[36..<40], as: UTF8.self), "data")
        XCTAssertEqual(wav.withUnsafeBytes { $0.loadUnaligned(fromByteOffset: 40, as: UInt32.self) }.littleEndian, UInt32(960 * 2))
        XCTAssertEqual(wav.withUnsafeBytes { $0.loadUnaligned(fromByteOffset: 24, as: UInt32.self) }.littleEndian, 16_000)
        XCTAssertEqual(wav.withUnsafeBytes { $0.loadUnaligned(fromByteOffset: 22, as: UInt16.self) }.littleEndian, 1)
        XCTAssertEqual(wav.withUnsafeBytes { $0.loadUnaligned(fromByteOffset: 34, as: UInt16.self) }.littleEndian, 16)
        // -2 as s16le is FE FF.
        XCTAssertEqual(wav[44], 0xFE)
        XCTAssertEqual(wav[45], 0xFF)
    }

    func testIncompleteMarkerIsClearedOnlyAfterADurableClose() throws {
        let writer = makeWriter()
        let directory = try writer.start()
        let marker = directory.appendingPathComponent("audio.wav.incomplete")
        writer.enqueue(frames(1))

        XCTAssertTrue(FileManager.default.fileExists(atPath: marker.path), "still open, still incomplete")
        let report = writer.stop()

        XCTAssertFalse(FileManager.default.fileExists(atPath: marker.path))
        XCTAssertTrue(report.cleanClose)
    }

    // MARK: - Stop ordering and metrics

    func testTerminalMetricsAreLastAndReportTheDeclaredSourceSet() throws {
        let writer = makeWriter(clock: { Date(timeIntervalSince1970: 1_755_800_000) })
        let directory = try writer.start()
        writer.enqueue(frames(2))

        _ = writer.stop()

        let recorded = try events(in: directory)
        let terminal = try XCTUnwrap(recorded.last)
        XCTAssertEqual(terminal["type"] as? String, "session_metrics")
        XCTAssertEqual(terminal["terminal"] as? Bool, true)
        XCTAssertEqual(terminal["audio_closed"] as? Bool, true)
        XCTAssertEqual(terminal["clean_close"] as? Bool, true)
        XCTAssertEqual(terminal["near_samples"] as? Int, 640)
        XCTAssertNil(
            terminal["far_samples"],
            "a producer with no far source has nothing to count; zero would assert a source that recorded nothing"
        )
        XCTAssertEqual(terminal["dropped_frames"] as? Int, 0)
        XCTAssertEqual(
            recorded.filter { $0["type"] as? String == "session_metrics" }.count, 1,
            "exactly one terminal event"
        )
    }

    func testMetricsReportExactlyTheDeclaredSourceSet() throws {
        let writer = makeWriter()
        let directory = try writer.start()
        writer.enqueue(frames(1))
        _ = writer.stop()

        let recorded = try events(in: directory)
        let declared = try XCTUnwrap(try XCTUnwrap(recorded.first)["sources"] as? [String])
        let terminal = try XCTUnwrap(recorded.last)
        let reported = terminal.keys.filter { $0.hasSuffix("_samples") }.map { String($0.dropLast("_samples".count)) }

        XCTAssertEqual(Set(reported), Set(declared), "the terminal event and the declared source set must not drift apart")
    }

    func testActiveMarkerIsGoneOnlyAfterTheSessionIsFinished() throws {
        let writer = makeWriter()
        let directory = try writer.start()
        let marker = directory.appendingPathComponent(".active")

        XCTAssertTrue(FileManager.default.fileExists(atPath: marker.path))
        let report = writer.stop()

        XCTAssertFalse(FileManager.default.fileExists(atPath: marker.path), "R5: no marker remains on a transferable session")
        XCTAssertTrue(report.isTransferable)
    }

    func testStopIsIdempotent() throws {
        let writer = makeWriter()
        _ = try writer.start()
        writer.enqueue(frames(1))

        let first = writer.stop()
        let second = writer.stop()

        XCTAssertEqual(first, second, "a second stop must not rewrite a closed session")
    }

    // MARK: - Visibility of loss (INV-6)

    func testDroppedFramesAreCountedAndReachTheTerminalMetrics() throws {
        let writer = makeWriter(capacity: 1)
        let directory = try writer.start()

        // 10 frames at once against a capacity of 1: 9 cannot be taken.
        writer.enqueue(frames(10))
        _ = writer.stop()

        let terminal = try XCTUnwrap(events(in: directory).last)
        let dropped = try XCTUnwrap(terminal["dropped_frames"] as? Int)
        XCTAssertEqual(dropped, 9, "a drop nobody can count is the failure INV-6 forbids")
        XCTAssertGreaterThan(try XCTUnwrap(terminal["near_samples"] as? Int), 0, "the frames that fit were still written")
    }

    func testADiscontinuityIsRecordedAsAVisibleWarningAndCounted() throws {
        let writer = makeWriter()
        let directory = try writer.start()

        var producer = FrameProducer()
        _ = producer.ingest(samples: Array(repeating: 5, count: 320), hostTimestampNS: 0)
        writer.enqueue(producer.markDiscontinuity(reason: .interruptionBegan))
        _ = writer.stop()

        let recorded = try events(in: directory)
        let warning = try XCTUnwrap(recorded.first { $0["type"] as? String == "warning" })
        XCTAssertEqual(warning["code"] as? String, "audio_discontinuity")
        XCTAssertEqual(warning["reason"] as? String, "interruption_began")
        XCTAssertEqual(warning["epoch"] as? Int, 1)
        XCTAssertEqual(try XCTUnwrap(recorded.last)["discontinuities"] as? Int, 1)
    }

    /// The one path with genuinely concurrent writers, and the only test here
    /// that is not single-threaded.  `enqueue` runs on the real-time audio
    /// thread while the serial writer queue drains behind it, so the counters it
    /// touches are shared state — and a lost increment there does not crash, it
    /// quietly reports fewer drops than happened, which is INV-6 failing in the
    /// one direction nobody notices.
    ///
    /// The drop branch is forced *deterministically* rather than hoped for: a
    /// single production carrying more frames than the whole queue can hold is
    /// appended under one lock hold, so no interleaving of drains can make room
    /// for the remainder.  Every call drops at least `framesPerCall - capacity`,
    /// whatever the scheduler does — an assertion that only sometimes exercises
    /// the path it was written for is the same defect one layer up.
    ///
    /// What is asserted is the conservation law, not a drop count: how many are
    /// dropped depends on scheduling, but *written + dropped == submitted* must
    /// hold for every interleaving.
    func testConcurrentEnqueueConservesEveryFrameAsEitherWrittenOrCounted() throws {
        let capacity = 4
        let threads = 8
        let callsPerThread = 10
        let framesPerCall = 8
        let writer = makeWriter(capacity: capacity)
        let directory = try writer.start()

        DispatchQueue.concurrentPerform(iterations: threads) { _ in
            for _ in 0..<callsPerThread {
                writer.enqueue(self.frames(framesPerCall))
            }
        }
        _ = writer.stop()

        let metrics = try XCTUnwrap(events(in: directory).last)
        let written = try XCTUnwrap(metrics["near_samples"] as? Int) / 320
        let dropped = try XCTUnwrap(metrics["dropped_frames"] as? Int)
        let submitted = threads * callsPerThread * framesPerCall
        XCTAssertEqual(written + dropped, submitted)
        XCTAssertGreaterThanOrEqual(
            dropped,
            threads * callsPerThread * (framesPerCall - capacity),
            "the drop branch must actually run, or this test proves nothing about it"
        )
        // Dropping under back-pressure is lossy but clean; the file contains
        // exactly what the metrics say it contains.  Only an *undelivered*
        // frame — one still queued when the file closed — makes the close
        // unclean, and stop() drains, so there should be none.
        XCTAssertEqual(metrics["clean_close"] as? Bool, true)
    }

    func testEnqueueBeforeStartDoesNotCrashOrInventASession() {
        let writer = makeWriter()
        writer.enqueue(frames(1))

        let report = writer.stop()

        XCTAssertFalse(report.cleanClose)
        XCTAssertEqual(report.errors, ["stop_without_start"])
    }

    /// The protection class is pinned, not inherited.  Asserted on a file
    /// inside the session directory as well as on the directory itself,
    /// because the whole reason for setting it on the directory is that files
    /// created inside pick it up — an assertion on the directory alone would
    /// prove the call was made and nothing about what it reached.
    func testRecordingsArePinnedToUntilFirstUnlock() throws {
        let writer = makeWriter()
        let directory = try writer.start()
        defer { _ = writer.stop() }

        // Checked everywhere, including where the class cannot be observed:
        // this is the decision itself, so moving it becomes a test failure with
        // the reason attached rather than a silent change of posture.
        XCTAssertEqual(RecordingsLocation.fileProtection, .completeUntilFirstUserAuthentication)

        let manager = FileManager.default
        let directoryClass = try manager.attributesOfItem(atPath: directory.path)[.protectionKey]
        try XCTSkipIf(
            directoryClass == nil,
            "this platform does not report a protection class; the assertion would pass vacuously"
        )
        XCTAssertEqual(
            directoryClass as? FileProtectionType,
            .completeUntilFirstUserAuthentication
        )
        let transcript = directory.appendingPathComponent("transcript.jsonl")
        XCTAssertEqual(
            try manager.attributesOfItem(atPath: transcript.path)[.protectionKey] as? FileProtectionType,
            .completeUntilFirstUserAuthentication,
            "a file created inside the directory did not pick up its class"
        )
    }

    // MARK: - a start that cannot make its directory says so in the contract's words

    /// `makeSessionDirectory` runs *before* the `do`, so its failure never
    /// reaches the rollback, and it is the one a reader meets with no session
    /// directory to inspect afterwards. It carries its own code for that
    /// reason: an unguarded `try` here would surface a raw Foundation error,
    /// which the catch-all downstream relabels `session_start_failed`, a code
    /// the session contract does not list.
    ///
    /// It is **not** the only step outside the `do`, and an earlier version of
    /// this comment said it was. Three run before it: `ensureRecordingsRoot`,
    /// the storage check, and this. Saying "the one step" here is what kept
    /// the missing mapping in `ensureRecordingsRoot` out of sight for two
    /// sessions — see hazard 40, and the test below that now covers it.
    ///
    /// The failure is induced with a **dangling symlink** at the name the writer
    /// is about to choose, rather than by making the root unwritable. Both reach
    /// the same line, but an unwritable root would make the second assertion —
    /// that the refusal left nothing behind — true by filesystem permission no
    /// matter how the writer behaved. Green for free is not evidence. With the
    /// root still writable the writer *could* leave a stray directory, so the
    /// claim that it did not is one that can fail.
    ///
    /// The name is discovered rather than predicted: a start that succeeds is
    /// run first at the same instant and its directory name read back, which
    /// also demonstrates that the counting instrument moves when a directory
    /// appears before it is asked to report that one did not.
    func testAStartThatCannotCreateItsDirectoryUsesTheContractsOwnCode() throws {
        let manager = FileManager.default
        XCTAssertEqual(try entriesInRoot(), 0, "nothing exists before the first start")

        let instant = Date(timeIntervalSince1970: 1_755_800_000)
        let rehearsal = makeWriter(at: instant)
        let chosen = try rehearsal.start().lastPathComponent
        XCTAssertEqual(try entriesInRoot(), 1, "the count does move when a directory appears")
        _ = rehearsal.stop()
        try manager.removeItem(at: root.appendingPathComponent(chosen))
        XCTAssertEqual(try entriesInRoot(), 0, "and back down again when one is taken away")

        // Dangling on purpose. `fileExists(atPath:)` resolves symlinks, so this
        // reads as *absent* to the writer's collision loop — it picks the name,
        // and `mkdir` then refuses it because the link itself is in the way.
        try manager.createSymbolicLink(
            at: root.appendingPathComponent(chosen),
            withDestinationURL: root.appendingPathComponent("a-target-that-was-never-created")
        )

        let refused = makeWriter(at: instant)
        XCTAssertThrowsError(try refused.start()) { error in
            XCTAssertEqual(
                (error as? SessionWriterError)?.code,
                "session_dir_create_failed",
                "the first failure in the start sequence must not arrive as the catch-all"
            )
        }
        XCTAssertEqual(try entriesInRoot(), 1, "the refusal added nothing to a root it could have written to")
    }

    /// Counts *everything*, not just directories: a refusal that dropped a stray
    /// file would be a leak too, and a filter looking only for directories would
    /// report it as a clean refusal.
    private func entriesInRoot() throws -> Int {
        guard FileManager.default.fileExists(atPath: root.path) else { return 0 }
        return try FileManager.default.contentsOfDirectory(atPath: root.path).count
    }


    // MARK: - a root that cannot be made is a listed refusal, not a raw error

    /// `ensureRecordingsRoot` is the *earliest* thing a start can fail on —
    /// ahead of the storage check and ahead of the session directory pinned
    /// above — and it was the one step whose failure was not a
    /// `SessionWriterError` at all.  Measured before the fix: a raw
    /// `NSCocoaErrorDomain` 513.  `CaptureSessionController` catches
    /// `SessionWriterError` by name and everything else by a catch-all that
    /// stamps `session_start_failed`, so that raw error reached a receiver as
    /// a code `docs/native/session-contract.md` does not list and says cannot
    /// be classified.
    ///
    /// **Coverage could not have found this.**  The body of
    /// `ensureRecordingsRoot` runs on every successful start, so it reads as
    /// fully covered; a *missing* mapping leaves no uncovered line to point
    /// at.  It was found by reading the start sequence for steps outside the
    /// `do`, which is the only instrument that can see it.
    ///
    /// The failure is induced with a chmod, and that is sound here in a way it
    /// was not for the session-directory test above.  There the claim was that
    /// nothing was left behind, which an unwritable parent makes true whatever
    /// the writer does.  Here the claim is *which code comes out*, and a
    /// permission error makes no particular code true — the writer was free to
    /// return anything, and before the fix it did.
    func testARootThatCannotBeMadeRefusesWithACodeTheContractLists() throws {
        let manager = FileManager.default
        let parent = root.appendingPathComponent("parent")
        try manager.createDirectory(at: parent, withIntermediateDirectories: true)

        // The positive case first, through the same construction: with the
        // parent writable the root is created and the start succeeds.  Without
        // it, the refusal below would be evidence of nothing in particular —
        // a writer that refused every root would pass the half that matters.
        let reachable = makeWriter(rootedAt: parent.appendingPathComponent("recordings"))
        XCTAssertNoThrow(try reachable.start(), "the same shape starts when the parent is writable")
        _ = reachable.stop()

        try manager.setAttributes([.posixPermissions: 0o500], ofItemAtPath: parent.path)
        // Restored before teardown, which would otherwise be unable to remove it.
        defer { try? manager.setAttributes([.posixPermissions: 0o700], ofItemAtPath: parent.path) }

        let blocked = makeWriter(rootedAt: parent.appendingPathComponent("unreachable"))
        XCTAssertThrowsError(try blocked.start()) { error in
            guard case let .startFailed(code, detail)? = error as? SessionWriterError else {
                return XCTFail(
                    "a raw \(type(of: error)) reaches the caller's catch-all, which has no listed code for it"
                )
            }
            XCTAssertEqual(code, "session_dir_create_failed", "the code must be one the contract lists")
            XCTAssertEqual(
                detail, "unreachable",
                "root and session-directory failures share a code, so detail is what tells the two depths apart"
            )
        }
    }

}
