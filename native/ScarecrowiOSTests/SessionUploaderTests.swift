import CryptoKit
import XCTest

/// The uploader's decisions, exercised against a transport that never touches
/// the network.  What is being tested is what the phone writes down and when,
/// what it deletes, and what it refuses to conclude from a silence — none of
/// which CloudKit is needed for, and none of which a simulator could reach if
/// CloudKit were used.
final class SessionUploaderTests: XCTestCase {
    private var root: URL!
    private var staging: URL!

    override func setUpWithError() throws {
        let unique = UUID().uuidString
        root = URL(fileURLWithPath: NSTemporaryDirectory())
            .appendingPathComponent("scarecrow-ios-upload-\(unique)")
        staging = URL(fileURLWithPath: NSTemporaryDirectory())
            .appendingPathComponent("scarecrow-ios-upstage-\(unique)")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: staging, withIntermediateDirectories: true)
    }

    override func tearDownWithError() throws {
        try? FileManager.default.removeItem(at: root)
        try? FileManager.default.removeItem(at: staging)
    }

    // MARK: - Fixtures

    /// A transport that records what it was asked to do and answers however the
    /// test needs it to.  Deliberately not a "successful CloudKit": several of
    /// these tests are about what happens when it is *not* successful, and a
    /// fake that can only succeed would make those tests unwritable.
    private final class FakeTransport: ChunkTransport, @unchecked Sendable {
        var savedManifests: [String] = []
        var savedChunks: [Int] = []
        var chunkURLsAtSaveTime: [Int: URL] = [:]
        var fileExistedAtSaveTime: [Int: Bool] = [:]
        var deleted: [String] = []
        var existing: Set<Int> = []
        var existsAnswer: RecordLookup = .absent
        var acknowledgments: [AcknowledgmentLookup] = [.notYet]
        var failChunk: (Int) -> Error? = { _ in nil }
        var failManifest: Error?
        var persistsBeforeFailing = true
        private var acknowledgmentCalls = 0

        func saveManifest(
            _ manifest: SessionManifest, json: Data, onPersisted: @Sendable (String) -> Void
        ) async throws {
            if let failManifest {
                if persistsBeforeFailing { onPersisted("op-manifest") }
                throw failManifest
            }
            onPersisted("op-manifest")
            savedManifests.append(manifest.sessionID)
        }

        func saveChunk(
            _ n: Int, at url: URL, sessionID: String, manifestDigest: String,
            onPersisted: @Sendable (String) -> Void
        ) async throws {
            chunkURLsAtSaveTime[n] = url
            fileExistedAtSaveTime[n] = FileManager.default.fileExists(atPath: url.path)
            if let error = failChunk(n) {
                if persistsBeforeFailing { onPersisted("op-\(n)") }
                throw error
            }
            onPersisted("op-\(n)")
            savedChunks.append(n)
            existing.insert(n)
        }

        func chunkExists(_ n: Int, sessionID: String, manifestDigest: String) async -> RecordLookup {
            existsAnswer
        }

        func acknowledgment(sessionID: String) async -> AcknowledgmentLookup {
            defer { acknowledgmentCalls += 1 }
            return acknowledgments[min(acknowledgmentCalls, acknowledgments.count - 1)]
        }

        var failDelete: Error?

        func deleteUploaded(sessionID: String) async throws {
            if let failDelete { throw failDelete }
            deleted.append(sessionID)
        }
    }

    @discardableResult
    private func makeClosedSession(
        _ name: String = "2026-08-21_15-04-05",
        marker: Bool = false,
        bytes: Int = 40
    ) throws -> URL {
        let directory = root.appendingPathComponent(name)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        try Data(repeating: 3, count: bytes).write(to: directory.appendingPathComponent("audio.wav"))
        let lines = [
            "{\"type\":\"session_start\",\"schema_version\":1}",
            "{\"type\":\"session_metrics\",\"schema_version\":1,\"terminal\":true}",
        ]
        try Data(lines.joined(separator: "\n").utf8)
            .write(to: directory.appendingPathComponent("transcript.jsonl"))
        if marker {
            try Data("{}".utf8).write(to: directory.appendingPathComponent(".active"))
        }
        return directory
    }

    private func makeUploader(
        _ transport: FakeTransport,
        cap: Int = SessionUploader.defaultResidentByteCap,
        cellular: Bool = false,
        status: (@Sendable (UploadProgress) -> Void)? = nil
    ) -> SessionUploader {
        SessionUploader(
            transport: transport,
            staging: staging,
            residentByteCap: cap,
            isExpensivePath: { cellular },
            protectedDataAvailable: { true },
            onStatus: status ?? { _ in }
        )
    }

    private func ledger(for sessionID: String) throws -> UploadLedger {
        let url = staging.appendingPathComponent("\(sessionID).upload.json")
        return try JSONDecoder().decode(UploadLedger.self, from: Data(contentsOf: url))
    }

    // MARK: - Eligibility

    func testAHeldSessionIsNotUploadedAndTheRefusalSaysWhy() async throws {
        let directory = try makeClosedSession(marker: true)
        let transport = FakeTransport()

        let outcome = await makeUploader(transport).upload(session: directory)

        XCTAssertEqual(outcome, .notEligible(.stillHeld))
        XCTAssertTrue(transport.savedManifests.isEmpty)
        XCTAssertTrue(transport.savedChunks.isEmpty)
    }

    // MARK: - The happy path, and what it does not claim

    func testTheManifestGoesUpBeforeAnyChunk() async throws {
        // T3.  Asserted by ordering rather than by counting: the manifest
        // declares a digest for every chunk, so a chunk that arrives first is
        // a chunk nothing can verify.
        let directory = try makeClosedSession()
        let transport = FakeTransport()
        var order: [String] = []
        let uploader = makeUploader(transport, status: { progress in
            switch progress {
            case .uploadingManifest: order.append("manifest")
            case let .uploadingChunk(n, _, _): order.append("chunk \(n)")
            default: break
            }
        })

        _ = await uploader.upload(session: directory)

        XCTAssertEqual(order.first, "manifest")
        XCTAssertEqual(order.count, 1 + transport.savedChunks.count)
    }

    func testEveryChunkUploadedWithoutAnAcknowledgmentIsNotSuccess() async throws {
        // T5's clause to defend: the Mac's positive record is the only thing
        // that ends a transfer, and there is no elapsed time that substitutes.
        let directory = try makeClosedSession()
        let transport = FakeTransport()

        let outcome = await makeUploader(transport).upload(session: directory)

        XCTAssertEqual(outcome, .uploaded(sessionID: "2026-08-21_15-04-05"))
        XCTAssertTrue(transport.deleted.isEmpty, "nothing may be released before the acknowledgment")
        XCTAssertFalse(try ledger(for: "2026-08-21_15-04-05").acknowledged)
    }

    func testAnAcknowledgmentReleasesTheICloudCopiesAndNotTheRecording() async throws {
        let directory = try makeClosedSession()
        let transport = FakeTransport()
        transport.acknowledgments = [.notYet]
        let uploader = makeUploader(transport)
        _ = await uploader.upload(session: directory)

        // Second run: the Mac has now spoken, with the digest of the seal it
        // actually ingested.
        let digest = try manifestDigest(of: directory)
        transport.acknowledgments = [.acknowledged(manifestDigest: digest)]
        let outcome = await uploader.upload(session: directory)

        XCTAssertEqual(outcome, .acknowledged(sessionID: "2026-08-21_15-04-05"))
        XCTAssertEqual(transport.deleted, ["2026-08-21_15-04-05"])
        XCTAssertTrue(
            FileManager.default.fileExists(atPath: directory.appendingPathComponent("audio.wav").path),
            "T5 releases the uploaded chunks, never the recording"
        )
    }

    func testAnAcknowledgmentOfADifferentSealIsSurfacedRatherThanAccepted() async throws {
        let directory = try makeClosedSession()
        let transport = FakeTransport()
        transport.acknowledgments = [.acknowledged(manifestDigest: "some-other-seal")]
        var pauses: [UploadPause] = []
        let uploader = makeUploader(transport, status: { if case let .paused(p) = $0 { pauses.append(p) } })

        let outcome = await uploader.upload(session: directory)

        guard case let .paused(.acknowledgmentMismatch(theirs, ours)) = outcome else {
            return XCTFail("expected a surfaced mismatch, got \(outcome)")
        }
        XCTAssertEqual(theirs, "some-other-seal")
        XCTAssertEqual(ours, try manifestDigest(of: directory))
        XCTAssertEqual(pauses.count, 1)
        XCTAssertTrue(transport.deleted.isEmpty, "a collision is surfaced, never resolved by deleting")
    }

    func testAnUnreachableMacIsNotReadAsAnAcknowledgment() async throws {
        let directory = try makeClosedSession()
        let transport = FakeTransport()
        transport.acknowledgments = [.unavailable("offline")]

        let outcome = await makeUploader(transport).upload(session: directory)

        XCTAssertEqual(outcome, .uploaded(sessionID: "2026-08-21_15-04-05"))
        XCTAssertTrue(transport.deleted.isEmpty)
        XCTAssertFalse(transport.savedChunks.isEmpty, "an unreachable Mac must not stop the upload either")
    }

    // MARK: - Hand-off, which is neither started nor finished

    func testAChunkIsOnDiskWhileTheTransportHasIt() async throws {
        // CloudKit reads the fileURL at a time it chooses, which for a
        // long-lived operation is after this app may have exited.  A chunk
        // discarded at hand-off is a chunk the daemon cannot read.
        let directory = try makeClosedSession()
        let transport = FakeTransport()

        _ = await makeUploader(transport).upload(session: directory)

        XCTAssertFalse(transport.fileExistedAtSaveTime.isEmpty)
        for (n, existed) in transport.fileExistedAtSaveTime {
            XCTAssertTrue(existed, "chunk \(n) was not on disk when the transport was handed it")
        }
    }

    func testTheHandOffIsWrittenDownBeforeTheSaveReturns() async throws {
        // T0.1: the persisted callback is the only moment at which an upload
        // may be recorded as existing.  Simulated by a save that persists and
        // then fails, which is exactly the shape of an app that exits.
        let directory = try makeClosedSession()
        let transport = FakeTransport()
        transport.failChunk = { $0 == 0 ? TransportRefusal.failed("killed") : nil }

        let outcome = await makeUploader(transport).upload(session: directory)

        XCTAssertEqual(outcome, .failed("failed(\"killed\")"))
        XCTAssertEqual(try ledger(for: "2026-08-21_15-04-05").chunks[0], .handedOff(operationID: "op-0"))
    }

    func testNothingIsWrittenDownWhenTheSaveNeverPersisted() async throws {
        let directory = try makeClosedSession()
        let transport = FakeTransport()
        transport.persistsBeforeFailing = false
        transport.failChunk = { $0 == 0 ? TransportRefusal.failed("never left") : nil }

        _ = await makeUploader(transport).upload(session: directory)

        XCTAssertEqual(
            try ledger(for: "2026-08-21_15-04-05").chunks[0], .notStarted,
            "an upload that may not exist must not be recorded as existing"
        )
    }

    func testAHandedOffChunkThatIsAlreadyThereIsNotSentAgain() async throws {
        let directory = try makeClosedSession()
        let transport = FakeTransport()
        transport.failChunk = { $0 == 0 ? TransportRefusal.failed("killed") : nil }
        _ = await makeUploader(transport).upload(session: directory)

        // Relaunch: the chunk did land, and the derived record name is what
        // makes that a cheap question.
        transport.failChunk = { _ in nil }
        transport.existsAnswer = .present
        var resumed: [Int] = []
        let uploader = makeUploader(transport, status: {
            if case let .resumedWithoutReupload(chunk, _) = $0 { resumed.append(chunk) }
        })
        _ = await uploader.upload(session: directory)

        XCTAssertEqual(resumed, [0])
        XCTAssertFalse(transport.savedChunks.contains(0), "chunk 0 was re-sent despite being present")
    }

    func testAHandedOffChunkIsResentWhenTheLookupFails() async throws {
        // `unavailable` is not `absent`, and the safe reading of a failed
        // lookup costs bandwidth rather than a missing chunk.
        let directory = try makeClosedSession()
        let transport = FakeTransport()
        transport.failChunk = { $0 == 0 ? TransportRefusal.failed("killed") : nil }
        _ = await makeUploader(transport).upload(session: directory)

        transport.failChunk = { _ in nil }
        transport.existsAnswer = .unavailable("no network")
        _ = await makeUploader(transport).upload(session: directory)

        XCTAssertTrue(transport.savedChunks.contains(0))
    }

    func testAConfirmedChunkIsNotSentTwiceAcrossRuns() async throws {
        let directory = try makeClosedSession()
        let transport = FakeTransport()
        transport.failChunk = { $0 == 1 ? TransportRefusal.failed("stop here") : nil }
        _ = await makeUploader(transport).upload(session: directory)
        let sentFirstRun = transport.savedChunks

        transport.failChunk = { _ in nil }
        _ = await makeUploader(transport).upload(session: directory)

        XCTAssertEqual(sentFirstRun, [0])
        XCTAssertFalse(
            transport.savedChunks.dropFirst(sentFirstRun.count).contains(0),
            "a confirmed chunk was re-uploaded"
        )
    }

    func testAResealedSessionStartsOverRatherThanTrustingOldChunkStates() async throws {
        let directory = try makeClosedSession()
        let transport = FakeTransport()
        transport.failChunk = { $0 == 1 ? TransportRefusal.failed("stop here") : nil }
        _ = await makeUploader(transport).upload(session: directory)

        // The session's bytes changed, so the old ledger describes chunks that
        // no longer exist.
        try Data(repeating: 9, count: 40).write(to: directory.appendingPathComponent("audio.wav"))
        transport.failChunk = { _ in nil }
        var resealed = false
        let uploader = makeUploader(transport, status: { if case .resealed = $0 { resealed = true } })
        _ = await uploader.upload(session: directory)

        XCTAssertTrue(resealed)
        XCTAssertTrue(transport.savedChunks.dropFirst(1).contains(0), "chunk 0 was not re-sent after a reseal")
        XCTAssertEqual(try ledger(for: "2026-08-21_15-04-05").manifestDigest, try manifestDigest(of: directory))
    }

    // MARK: - Quota (T7)

    func testQuotaExhaustionPausesAndDeletesNothing() async throws {
        let directory = try makeClosedSession()
        let transport = FakeTransport()
        transport.failChunk = { $0 == 0 ? TransportRefusal.quotaExceeded : nil }
        var pauses: [UploadPause] = []
        let uploader = makeUploader(transport, status: { if case let .paused(p) = $0 { pauses.append(p) } })

        let outcome = await uploader.upload(session: directory)

        XCTAssertEqual(outcome, .paused(.quotaExceeded))
        XCTAssertEqual(pauses, [.quotaExceeded], "INV-6: a full account is a condition the user can act on")
        XCTAssertTrue(transport.deleted.isEmpty, "nothing is deleted to make room")
        XCTAssertTrue(
            FileManager.default.fileExists(atPath: directory.appendingPathComponent("audio.wav").path)
        )
    }

    func testABacklogPastTheCapHoldsTheNextSessionLocally() async throws {
        // A Mac offline for a week: T5 bounds the steady state and says nothing
        // about the transient, which is the case that fills the user's iCloud.
        let first = try makeClosedSession("2026-08-21_10-00-00", bytes: 400)
        let transport = FakeTransport()
        _ = await makeUploader(transport, cap: 10_000).upload(session: first)
        let sentForFirst = transport.savedChunks.count

        let second = try makeClosedSession("2026-08-21_11-00-00", bytes: 400)
        var pauses: [UploadPause] = []
        let uploader = makeUploader(
            transport, cap: 600,
            status: { if case let .paused(p) = $0 { pauses.append(p) } }
        )
        let outcome = await uploader.upload(session: second)

        guard case let .paused(.residentCapReached(bytes, cap)) = outcome else {
            return XCTFail("expected the cap to hold the session back, got \(outcome)")
        }
        XCTAssertEqual(cap, 600)
        XCTAssertGreaterThan(bytes, cap)
        XCTAssertEqual(pauses.count, 1)
        XCTAssertEqual(transport.savedChunks.count, sentForFirst, "no chunk of the held session was sent")
    }

    func testAnAcknowledgedBacklogDoesNotCountAgainstTheCap() async throws {
        let first = try makeClosedSession("2026-08-21_10-00-00", bytes: 400)
        let transport = FakeTransport()
        _ = await makeUploader(transport, cap: 10_000).upload(session: first)
        let digest = try manifestDigest(of: first)
        transport.acknowledgments = [.acknowledged(manifestDigest: digest)]
        _ = await makeUploader(transport, cap: 10_000).upload(session: first)

        let second = try makeClosedSession("2026-08-21_11-00-00", bytes: 400)
        transport.acknowledgments = [.notYet]
        let outcome = await makeUploader(transport, cap: 600).upload(session: second)

        XCTAssertEqual(outcome, .uploaded(sessionID: "2026-08-21_11-00-00"))
    }

    func testAHandedOffBacklogCountsAgainstTheCapAsIfItLanded() async throws {
        // A chunk handed to the daemon may or may not be occupying the user's
        // iCloud.  A cap whose job is to protect somebody else's storage has to
        // assume the direction that spends it.
        let first = try makeClosedSession("2026-08-21_10-00-00", bytes: 400)
        let transport = FakeTransport()
        transport.failChunk = { _ in TransportRefusal.failed("exited after hand-off") }
        _ = await makeUploader(transport, cap: 10_000).upload(session: first)
        let ledger = try ledger(for: "2026-08-21_10-00-00")
        XCTAssertGreaterThan(ledger.residentBytes, 0, "the hand-off was not counted as resident")

        let second = try makeClosedSession("2026-08-21_11-00-00", bytes: 400)
        transport.failChunk = { _ in nil }
        let outcome = await makeUploader(transport, cap: 600).upload(session: second)

        guard case .paused(.residentCapReached) = outcome else {
            return XCTFail("a handed-off backlog did not count against the cap: \(outcome)")
        }
    }

    // MARK: - Cellular volume (INV-6)

    func testCellularVolumeIsReportedAsItAccrues() async throws {
        let directory = try makeClosedSession(bytes: 40)
        let transport = FakeTransport()
        var reported: [Int] = []
        let uploader = makeUploader(transport, cellular: true, status: {
            if case let .cellularBytes(total) = $0 { reported.append(total) }
        })

        _ = await uploader.upload(session: directory)

        XCTAssertFalse(reported.isEmpty, "a cellular upload that reports nothing is a bill, not a choice")
        XCTAssertEqual(reported, reported.sorted(), "the figure is cumulative")
        XCTAssertEqual(reported.last, try ledger(for: "2026-08-21_15-04-05").totalBytes)
    }

    func testNothingIsReportedAsCellularOnWiFi() async throws {
        let directory = try makeClosedSession()
        let transport = FakeTransport()
        var reported: [Int] = []
        let uploader = makeUploader(transport, cellular: false, status: {
            if case let .cellularBytes(total) = $0 { reported.append(total) }
        })

        _ = await uploader.upload(session: directory)

        XCTAssertTrue(reported.isEmpty)
    }

    // MARK: - T13.2: the cost is quoted before it is spent

    func testTheProjectedCostArrivesBeforeAnythingIsSent() async throws {
        let directory = try makeClosedSession()
        let transport = FakeTransport()
        var order: [String] = []
        let uploader = makeUploader(transport, cellular: true, status: {
            switch $0 {
            case .projectedRemainingBytes: order.append("projected")
            case .uploadingManifest: order.append("manifest")
            case .uploadingChunk: order.append("chunk")
            case .cellularBytes: order.append("spent")
            default: break
            }
        })

        _ = await uploader.upload(session: directory)

        XCTAssertEqual(
            order.first, "projected",
            """
            After the fact is not a disclosure, it is a receipt for a decision the user \
            was never offered. Order was: \(order)
            """
        )
        XCTAssertTrue(order.contains("spent"), "the running count is the other half of T13.2")
    }

    func testTheProjectionIsWhatIsLeftRatherThanWhatTheSessionWeighs() async throws {
        // A chunk that was handed off and did land: resume is normal (T0.1, T2),
        // and quoting the total would overstate the cost every time it succeeds.
        let directory = try makeClosedSession()
        let transport = FakeTransport()
        transport.failChunk = { $0 == 0 ? TransportRefusal.failed("killed") : nil }
        transport.persistsBeforeFailing = true
        _ = await makeUploader(transport).upload(session: directory)

        transport.failChunk = { _ in nil }
        transport.existsAnswer = .present
        var projected: [Int?] = []
        let uploader = makeUploader(transport, cellular: true, status: {
            if case let .projectedRemainingBytes(bytes, _) = $0 { projected.append(bytes) }
        })
        _ = await uploader.upload(session: directory)

        let total = try ledger(for: "2026-08-21_15-04-05").totalBytes
        XCTAssertEqual(projected, [0])
        XCTAssertNotEqual(
            projected.first ?? nil, total,
            "the total was quoted as the remaining cost, which overstates every resume"
        )
    }

    /// A chunk the ledger already calls confirmed is excluded without an ask.
    ///
    /// Split from the handed-off case above deliberately: that one leaves the
    /// chunk `.handedOff`, so it exercises the *lookup* arm and never touches
    /// the `.confirmed` one. Mutating `.confirmed` to count towards the total
    /// left it green, which is how this gap was found -- the projection agreed
    /// with the send by accident rather than by test.
    func testAChunkTheLedgerAlreadyConfirmedIsNotQuotedAgain() async throws {
        let directory = try makeClosedSession()
        let transport = FakeTransport()
        // `.notYet` keeps the ledger alive after a fully successful run, so the
        // second pass sees a confirmed chunk rather than a fresh session.
        transport.acknowledgments = [.notYet]
        _ = await makeUploader(transport).upload(session: directory)
        XCTAssertEqual(
            try ledger(for: "2026-08-21_15-04-05").chunks, [.confirmed],
            "the fixture did not reach the state this test is about"
        )

        var projected: [Int?] = []
        let uploader = makeUploader(transport, cellular: true, status: {
            if case let .projectedRemainingBytes(bytes, _) = $0 { projected.append(bytes) }
        })
        _ = await uploader.upload(session: directory)

        XCTAssertEqual(projected, [0])
        XCTAssertGreaterThan(
            try ledger(for: "2026-08-21_15-04-05").totalBytes, 0,
            "a zero-byte session would make the assertion above true for the wrong reason"
        )
    }

    /// The nil has to be reachable or the optionality is decoration.
    ///
    /// A projection derived only from the ledger's own `confirmed` set could
    /// never fail, so it would satisfy "must not substitute the total" and
    /// "must not show zero" by construction while exercising neither. The
    /// remaining set is known only after an ask, and that ask is the fragile
    /// step T9.3 exists for.
    func testACostThatCouldNotBeWorkedOutIsSaidToBeUnknown() async throws {
        let directory = try makeClosedSession()
        let transport = FakeTransport()
        transport.failChunk = { $0 == 0 ? TransportRefusal.failed("killed") : nil }
        transport.persistsBeforeFailing = true
        _ = await makeUploader(transport).upload(session: directory)

        transport.failChunk = { _ in nil }
        transport.existsAnswer = .unavailable("no network")
        var projected: [Int?] = []
        let uploader = makeUploader(transport, cellular: true, status: {
            if case let .projectedRemainingBytes(bytes, _) = $0 { projected.append(bytes) }
        })
        _ = await uploader.upload(session: directory)

        XCTAssertEqual(projected.count, 1, "the quote was not given at all")
        let quote = try XCTUnwrap(projected.first)
        XCTAssertNil(quote, "an unanswerable question became a number the user would act on")
        // Spelled out, because these are the two specific wrong answers: both
        // are figures somebody would act on and neither is measured.
        XCTAssertNotEqual(quote, 0)
        XCTAssertNotEqual(quote, try ledger(for: "2026-08-21_15-04-05").totalBytes)
    }

    func testNoCostIsQuotedOnWiFiBecauseThereIsNoneToDisclose() async throws {
        let directory = try makeClosedSession()
        let transport = FakeTransport()
        var projected: [Int?] = []
        let uploader = makeUploader(transport, cellular: false, status: {
            if case let .projectedRemainingBytes(bytes, _) = $0 { projected.append(bytes) }
        })

        _ = await uploader.upload(session: directory)

        XCTAssertTrue(projected.isEmpty)
    }

    // MARK: - Staging hygiene

    func testAConfirmedChunkIsNotLeftInStaging() async throws {
        let directory = try makeClosedSession()
        let transport = FakeTransport()

        _ = await makeUploader(transport).upload(session: directory)

        let names = try FileManager.default.contentsOfDirectory(atPath: staging.path)
        XCTAssertEqual(names, ["2026-08-21_15-04-05.upload.json"], "staged chunks outlived their upload")
    }

    // MARK: - Names both sides derive

    func testAChunkNameChangesWhenTheSealDoesAndNotOtherwise() async throws {
        // T9.  Same seal must reuse the name, or a re-upload becomes a second
        // copy billed against the user's quota; a different seal must not,
        // or a new build overwrites a chunk the old manifest still points at
        // and the Mac reassembles a mixture of two seals.
        let a = "aaaaaaaaaaaaaaaabbbbbbbb"
        let b = "aaaaaaaaaaaaaaaacccccccc"
        let c = "zzzzzzzzzzzzzzzzbbbbbbbb"
        XCTAssertEqual(
            UploadNaming.chunkRecordName(sessionID: "s", manifestDigest: a, n: 7),
            UploadNaming.chunkRecordName(sessionID: "s", manifestDigest: b, n: 7),
            "the name is keyed on a prefix; digests sharing it are the same seal for naming"
        )
        XCTAssertNotEqual(
            UploadNaming.chunkRecordName(sessionID: "s", manifestDigest: a, n: 7),
            UploadNaming.chunkRecordName(sessionID: "s", manifestDigest: c, n: 7)
        )
        XCTAssertNotEqual(
            UploadNaming.chunkRecordName(sessionID: "s", manifestDigest: a, n: 7),
            UploadNaming.chunkRecordName(sessionID: "s", manifestDigest: a, n: 8)
        )
        // The acknowledgment asks a different question and is not qualified.
        XCTAssertEqual(UploadNaming.ackRecordName(sessionID: "s"), "ack-s")
    }

    // MARK: - Helpers

    private func manifestDigest(of session: URL) throws -> String {
        let manifest = try SessionArchive.seal(session: session, protectedDataAvailable: { true })
        return SessionArchive.hex(SHA256.hash(data: try manifest.jsonData()))
    }

    // MARK: - Releasing what iCloud is still holding

    /// Reachable from a real transport for the first time.  Until
    /// `TransportRefusal.notFound` existed, only the null uploader could
    /// produce `.nothingToRelease`, so the outcome the queue branches on was a
    /// case no CloudKit error could ever cause.
    func test_a_release_that_finds_nothing_is_finished_and_drops_the_ledger() async throws {
        let transport = FakeTransport()
        transport.failDelete = TransportRefusal.notFound
        let ledger = staging.appendingPathComponent("2026-08-21_15-04-05.upload.json")
        try Data("{}".utf8).write(to: ledger)

        let outcome = await makeUploader(transport).release(sessionID: "2026-08-21_15-04-05")

        XCTAssertEqual(outcome, .nothingToRelease)
        XCTAssertFalse(
            FileManager.default.fileExists(atPath: ledger.path),
            "nothing is up there, so there is nothing for the ledger to track"
        )
    }

    /// The opposite direction, and the one that matters more: a release that
    /// could not reach iCloud must keep the ledger, because it is the only
    /// record that somebody's storage is still occupied.
    func test_a_release_that_could_not_reach_icloud_keeps_the_ledger() async throws {
        let transport = FakeTransport()
        transport.failDelete = TransportRefusal.unavailable("the network is unavailable")
        let ledger = staging.appendingPathComponent("2026-08-21_15-04-05.upload.json")
        try Data("{}".utf8).write(to: ledger)

        let outcome = await makeUploader(transport).release(sessionID: "2026-08-21_15-04-05")

        XCTAssertEqual(
            outcome,
            .failed(ReleaseRefusal(reason: "the network is unavailable", recourse: .waiting)),
            "a network that went away is the app's to keep retrying, not the user's to fix"
        )
        XCTAssertTrue(
            FileManager.default.fileExists(atPath: ledger.path),
            "the chunks may really be up there; forgetting them is the one outcome to avoid"
        )
    }

    /// What the user reads when they ask why their storage has not come back.
    ///
    /// `TransportRefusal` is a Swift enum conforming to `Error`, so before it
    /// conformed to `LocalizedError` this returned "The operation couldn't be
    /// completed. (Scarecrow.TransportRefusal error 0.)" -- a sentence with no
    /// information in it, landing in the field whose documented job is to carry
    /// the reason rather than a count.
    func test_a_refusals_own_sentence_survives_the_release_path() async {
        let transport = FakeTransport()
        transport.failDelete = TransportRefusal.quotaExceeded

        let outcome = await makeUploader(transport).release(sessionID: "2026-08-21_15-04-05")

        guard case let .failed(refusal) = outcome else {
            return XCTFail("expected a failure, got \(outcome)")
        }
        XCTAssertEqual(refusal.reason, "iCloud storage is full.")
        XCTAssertFalse(
            refusal.reason.contains("TransportRefusal"),
            "the bridged NSError description reached the user: \(refusal.reason)"
        )
        XCTAssertEqual(
            refusal.recourse, .user,
            "T13.1: a full account is the one thing here only the user can clear"
        )
    }

    // MARK: - T13.1: which failures are the user's to fix

    func test_a_signed_out_account_is_the_users_to_fix_and_a_dead_network_is_not() async {
        // The pair is the test. Both are retryable -- neither abandons the
        // session -- and they differ on the only axis a row can act on.
        let cases: [(TransportRefusal, Recourse, String)] = [
            (.notSignedIn, .user, "signing in is an action the app cannot take"),
            (.quotaExceeded, .user, "T7: clearing space is the user's"),
            (.unavailable("no route to host"), .waiting, "the app is already retrying this"),
            (.failed("the container is misconfigured"), .neither,
             "a build problem is not something the person holding the phone can fix"),
        ]

        for (refusal, expected, why) in cases {
            let transport = FakeTransport()
            transport.failDelete = refusal
            let outcome = await makeUploader(transport).release(sessionID: "2026-08-21_15-04-05")
            guard case let .failed(got) = outcome else {
                return XCTFail("expected a failure for \(refusal), got \(outcome)")
            }
            XCTAssertEqual(got.recourse, expected, why)
        }
    }

    func test_a_release_error_that_is_not_a_refusal_claims_no_recourse_at_all() async {
        struct Unclassified: Error {}
        let transport = FakeTransport()
        transport.failDelete = Unclassified()

        let outcome = await makeUploader(transport).release(sessionID: "2026-08-21_15-04-05")

        guard case let .failed(refusal) = outcome else {
            return XCTFail("expected a failure, got \(outcome)")
        }
        XCTAssertEqual(
            refusal.recourse, .neither,
            """
            Nothing classified this, so nothing is entitled to promise a retry or to send \
            the user off to fix something the error never named.
            """
        )
    }

    func test_a_successful_release_reports_released_and_drops_the_ledger() async throws {
        let transport = FakeTransport()
        let ledger = staging.appendingPathComponent("2026-08-21_15-04-05.upload.json")
        try Data("{}".utf8).write(to: ledger)

        let outcome = await makeUploader(transport).release(sessionID: "2026-08-21_15-04-05")

        XCTAssertEqual(outcome, .released)
        XCTAssertEqual(transport.deleted, ["2026-08-21_15-04-05"])
        XCTAssertFalse(FileManager.default.fileExists(atPath: ledger.path))
    }

    // MARK: - A ledger written by a build that is no longer this one (T11)

    /// The bytes are a literal and must stay one.
    ///
    /// Encoding a fixture with today's `JSONEncoder` writes today's fields, so
    /// the test would decode something it had just produced and prove nothing
    /// about the version it names. These are what a build without `manifest`
    /// and `acknowledged` wrote.
    func test_a_ledger_from_an_earlier_build_still_decodes() throws {
        let older = #"""
        {"sessionID":"2026-08-18_09-00-00","manifestDigest":"abc123","chunkBytes":47185920,
         "totalBytes":94371840,"chunks":[{"confirmed":{}},{"handedOff":{"operationID":"op-1"}}]}
        """#

        let ledger = try JSONDecoder().decode(UploadLedger.self, from: Data(older.utf8))

        XCTAssertEqual(ledger.manifest, .notStarted, "a missing manifest state should re-upload, not throw")
        XCTAssertFalse(ledger.acknowledged, "a missing acknowledgment must never read as acknowledged")
        XCTAssertEqual(ledger.residentBytes, 94_371_840, "the arithmetic fields survived intact")
    }

    /// The other half of the split, one field at a time, and the whole fixture
    /// first.
    ///
    /// `chunkBytes`, `totalBytes` and `chunks` are what `residentBytes` is
    /// computed from. Defaulting them to zero would not fail — it would report
    /// a session as occupying nothing and let the resident cap spend past a
    /// user's iCloud, which is worse than refusing to decode.
    ///
    /// A single gutted fixture missing several keys proves less than it looks:
    /// decoding stops at the first missing one, so the throw cannot say which
    /// field refused, and a test asserting only "it threw" stays green if the
    /// byte counts quietly become optional and some third key is doing all the
    /// refusing.  Omitting exactly one key per case, and checking the thrown
    /// `keyNotFound` names that key, pins each field individually.
    func test_a_ledger_missing_any_arithmetic_field_is_refused_rather_than_defaulted() {
        let required: [(String, String)] = [
            ("sessionID", #""2026-08-18_09-00-00""#),
            ("manifestDigest", #""abc123""#),
            ("chunkBytes", "47185920"),
            ("totalBytes", "94371840"),
            ("chunks", #"[{"confirmed":{}}]"#),
        ]
        func json(omitting omitted: String?) -> Data {
            let body = required.filter { $0.0 != omitted }
                .map { #""\#($0.0)":\#($0.1)"# }
                .joined(separator: ",")
            return Data("{\(body)}".utf8)
        }

        // The control.  Without it, every case below could be throwing for a
        // reason that has nothing to do with the field it removed.
        XCTAssertNoThrow(
            try JSONDecoder().decode(UploadLedger.self, from: json(omitting: nil)),
            "the intact fixture must decode, or the omissions prove nothing"
        )

        for (omitted, _) in required {
            XCTAssertThrowsError(
                try JSONDecoder().decode(UploadLedger.self, from: json(omitting: omitted)),
                "a ledger with no \(omitted) decoded anyway, defaulting what must not default"
            ) { error in
                guard case let DecodingError.keyNotFound(key, _) = error else {
                    return XCTFail("omitting \(omitted): expected keyNotFound, got \(error)")
                }
                XCTAssertEqual(
                    key.stringValue, omitted,
                    "a different field refused first, so \(omitted) is untested here"
                )
            }
        }
    }
}
