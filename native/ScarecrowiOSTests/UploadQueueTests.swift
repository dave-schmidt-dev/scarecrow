import CryptoKit
import XCTest

/// T8.  These are tests about ordering, about what a failure costs the sessions
/// behind it, and about what the user is told while nothing is happening.
final class UploadQueueTests: XCTestCase {
    private var root: URL!
    private var staging: URL!

    override func setUpWithError() throws {
        let unique = UUID().uuidString
        root = URL(fileURLWithPath: NSTemporaryDirectory())
            .appendingPathComponent("scarecrow-ios-queue-\(unique)")
        staging = URL(fileURLWithPath: NSTemporaryDirectory())
            .appendingPathComponent("scarecrow-ios-qstage-\(unique)")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: staging, withIntermediateDirectories: true)
    }

    override func tearDownWithError() throws {
        try? FileManager.default.removeItem(at: root)
        try? FileManager.default.removeItem(at: staging)
    }

    // MARK: - Fixtures

    /// A transport whose answer per session is whatever the test says.  The
    /// queue's job is to decide what to do with those answers, so the answers
    /// are the parameter.
    private final class ScriptedTransport: ChunkTransport, @unchecked Sendable {
        var quotaAfter: Int?
        var failSessions: Set<String> = []
        /// Sessions the Mac has ingested.  The digest is remembered from the
        /// manifest that was actually uploaded rather than invented, because a
        /// made-up digest is a mismatch (T5) and would test the opposite
        /// branch while looking like it tested this one.
        var acknowledgeSessions: Set<String> = []
        var mismatchSessions: Set<String> = []
        var uploadedSessions: [String] = []
        private var digests: [String: String] = [:]
        private var saves = 0

        func saveManifest(
            _ manifest: SessionManifest, json: Data, onPersisted: @Sendable (String) -> Void
        ) async throws {
            try check(manifest.sessionID)
            digests[manifest.sessionID] = SessionArchive.hex(SHA256.hash(data: json))
            onPersisted("op-manifest")
        }

        func saveChunk(
            _ n: Int, at url: URL, sessionID: String, manifestDigest: String,
            onPersisted: @Sendable (String) -> Void
        ) async throws {
            try check(sessionID)
            onPersisted("op-\(n)")
            if !uploadedSessions.contains(sessionID) { uploadedSessions.append(sessionID) }
        }

        private func check(_ sessionID: String) throws {
            saves += 1
            if let quotaAfter, saves > quotaAfter { throw TransportRefusal.quotaExceeded }
            if failSessions.contains(sessionID) { throw TransportRefusal.failed("scripted") }
        }

        func chunkExists(_ n: Int, sessionID: String, manifestDigest: String) async -> RecordLookup {
            .absent
        }

        func acknowledgment(sessionID: String) async -> AcknowledgmentLookup {
            if mismatchSessions.contains(sessionID) {
                return .acknowledged(manifestDigest: "a-different-seal")
            }
            guard acknowledgeSessions.contains(sessionID), let digest = digests[sessionID] else {
                return .notYet
            }
            return .acknowledged(manifestDigest: digest)
        }

        func deleteUploaded(sessionID: String) async throws {}
    }

    @discardableResult
    private func makeClosedSession(_ name: String, marker: Bool = false, terminal: Bool = true) throws -> URL {
        let directory = root.appendingPathComponent(name)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        try Data(repeating: 3, count: 32).write(to: directory.appendingPathComponent("audio.wav"))
        var lines = ["{\"type\":\"session_start\",\"schema_version\":1}"]
        if terminal {
            lines.append("{\"type\":\"session_metrics\",\"schema_version\":1,\"terminal\":true}")
        }
        try Data(lines.joined(separator: "\n").utf8)
            .write(to: directory.appendingPathComponent("transcript.jsonl"))
        if marker {
            try Data("{}".utf8).write(to: directory.appendingPathComponent(".active"))
        }
        return directory
    }

    private func makeQueue(
        _ transport: ScriptedTransport,
        setAsideAfter: Int = UploadQueue.defaultSetAsideAfter,
        cap: Int = SessionUploader.defaultResidentByteCap,
        now: @escaping @Sendable () -> Date = Date.init,
        status: (@Sendable (BacklogNotice) -> Void)? = nil
    ) -> UploadQueue {
        let uploader = SessionUploader(
            transport: transport, staging: staging, residentByteCap: cap,
            isExpensivePath: { false }, protectedDataAvailable: { true }, onStatus: { _ in }
        )
        return UploadQueue(
            uploader: uploader, recordingsRoot: root, staging: staging,
            setAsideAfter: setAsideAfter, now: now,
            onStatus: status ?? { _ in }
        )
    }

    // MARK: - Order

    func testTheQueueIsOldestFirst() async throws {
        try makeClosedSession("2026-08-20_09-00-00")
        try makeClosedSession("2026-08-18_09-00-00")
        try makeClosedSession("2026-08-19_09-00-00")
        let transport = ScriptedTransport()

        _ = await makeQueue(transport).drain()

        XCTAssertEqual(
            transport.uploadedSessions,
            ["2026-08-18_09-00-00", "2026-08-19_09-00-00", "2026-08-20_09-00-00"]
        )
    }

    func testASessionStillBeingRecordedIsSkippedWithoutCountingAgainstIt() async throws {
        try makeClosedSession("2026-08-18_09-00-00", marker: true)
        try makeClosedSession("2026-08-19_09-00-00")
        let transport = ScriptedTransport()

        let summary = await makeQueue(transport).drain()

        XCTAssertEqual(summary.skipped, ["2026-08-18_09-00-00"])
        XCTAssertEqual(summary.uploaded, ["2026-08-19_09-00-00"])
        let queue = await makeQueue(transport).queued()
        XCTAssertEqual(queue.first?.failures, 0, "a held session is not a failed one")
    }

    // MARK: - Head-of-line blocking

    func testARepeatedlyFailingSessionStopsBlockingTheOnesBehindIt() async throws {
        // The failure T8 is written against: without a set-aside, one broken
        // session turns into a phone that transfers nothing, ever.
        try makeClosedSession("2026-08-18_09-00-00")
        try makeClosedSession("2026-08-19_09-00-00")
        let transport = ScriptedTransport()
        transport.failSessions = ["2026-08-18_09-00-00"]
        var notices: [BacklogNotice] = []
        let status: @Sendable (BacklogNotice) -> Void = { notices.append($0) }

        for _ in 0 ..< 3 {
            _ = await makeQueue(transport, status: status).drain()
        }

        XCTAssertTrue(notices.contains(.setAside(sessionID: "2026-08-18_09-00-00", failures: 3)))
        let queue = await makeQueue(transport).queued()
        XCTAssertEqual(
            queue.map(\.sessionID),
            ["2026-08-19_09-00-00", "2026-08-18_09-00-00"],
            "the stuck session must be last, not gone"
        )
        XCTAssertTrue(queue.contains { $0.setAside }, "set aside is not abandoned")
    }

    func testASetAsideSessionIsStillRetriedAndCanRecover() async throws {
        try makeClosedSession("2026-08-18_09-00-00")
        let transport = ScriptedTransport()
        transport.failSessions = ["2026-08-18_09-00-00"]
        for _ in 0 ..< 3 { _ = await makeQueue(transport).drain() }

        transport.failSessions = []
        var retried: [String] = []
        let summary = await makeQueue(transport, status: {
            if case let .retryingSetAside(id) = $0 { retried.append(id) }
        }).drain()

        XCTAssertEqual(retried, ["2026-08-18_09-00-00"])
        XCTAssertEqual(summary.uploaded, ["2026-08-18_09-00-00"])
        let queue = await makeQueue(transport).queued()
        XCTAssertFalse(queue.contains { $0.setAside }, "a recovered session must leave the set-aside state")
    }

    func testASessionThatSucceedsAfterAFailureCarriesNoCountForward() async throws {
        try makeClosedSession("2026-08-18_09-00-00")
        let transport = ScriptedTransport()
        transport.failSessions = ["2026-08-18_09-00-00"]
        _ = await makeQueue(transport).drain()
        transport.failSessions = []
        _ = await makeQueue(transport).drain()

        let failures = await makeQueue(transport).queued().first?.failures
        XCTAssertEqual(failures, 0)
    }

    // MARK: - Conditions that are about the queue, not the session

    func testAFullAccountStopsTheDrainRatherThanRepeatingItselfPerSession() async throws {
        try makeClosedSession("2026-08-18_09-00-00")
        try makeClosedSession("2026-08-19_09-00-00")
        let transport = ScriptedTransport()
        transport.quotaAfter = 0
        var stops: [UploadPause] = []

        let summary = await makeQueue(transport, status: {
            if case let .stopped(pause) = $0 { stops.append(pause) }
        }).drain()

        XCTAssertEqual(summary.stopped, .quotaExceeded)
        XCTAssertEqual(stops, [.quotaExceeded], "one report of a condition, not one per session")
        XCTAssertTrue(summary.setAside.isEmpty, "a full account is not the session's fault")
        let failures = await makeQueue(transport).queued().first?.failures
        XCTAssertEqual(failures, 0)
    }

    func testTheCapStopsTheDrainAndHoldsTheRestLocally() async throws {
        try makeClosedSession("2026-08-18_09-00-00")
        try makeClosedSession("2026-08-19_09-00-00")
        let transport = ScriptedTransport()

        let summary = await makeQueue(transport, cap: 10).drain()

        guard case .residentCapReached = summary.stopped else {
            return XCTFail("expected the cap to stop the drain, got \(String(describing: summary.stopped))")
        }
        XCTAssertTrue(transport.uploadedSessions.isEmpty)
    }

    func testAMismatchedAcknowledgmentDoesNotStopTheQueue() async throws {
        // The collision is one session's problem.  Stopping the drain for it
        // would let a single unresolvable session do exactly what the set-aside
        // exists to prevent.
        try makeClosedSession("2026-08-18_09-00-00")
        try makeClosedSession("2026-08-19_09-00-00")
        let transport = ScriptedTransport()
        transport.mismatchSessions = ["2026-08-18_09-00-00"]

        let summary = await makeQueue(transport).drain()

        XCTAssertNil(summary.stopped)
        XCTAssertEqual(summary.uploaded, ["2026-08-19_09-00-00"])
    }

    func testAnAcknowledgedSessionLeavesTheQueueAndIsNotDeleted() async throws {
        // Without this the queue would re-seal every delivered session on every
        // drain, hashing hundreds of megabytes to be told again that the Mac
        // already has it.
        let directory = try makeClosedSession("2026-08-18_09-00-00")
        let transport = ScriptedTransport()
        _ = await makeQueue(transport).drain()
        transport.acknowledgeSessions = ["2026-08-18_09-00-00"]
        let summary = await makeQueue(transport).drain()

        XCTAssertEqual(summary.acknowledged, ["2026-08-18_09-00-00"])
        let report = await makeQueue(transport).report()
        XCTAssertEqual(report.pending, 0)
        XCTAssertTrue(
            FileManager.default.fileExists(atPath: directory.appendingPathComponent("audio.wav").path),
            "leaving the queue is not leaving the phone"
        )
    }

    // MARK: - Sessions that cannot be sealed (T10)

    /// An uploader whose outcome the test chooses.  The real one produces
    /// `.stuck` only against conditions a simulator cannot create, and the
    /// queue's handling of it is the part that matters here.
    private struct ScriptedUploader: SessionUploading {
        let outcomes: [String: UploadOutcome]
        func upload(session: URL) async -> UploadOutcome {
            outcomes[session.lastPathComponent] ?? .uploaded(sessionID: session.lastPathComponent)
        }
    }

    private func makeQueue(
        uploader: any SessionUploading,
        status: (@Sendable (BacklogNotice) -> Void)? = nil
    ) -> UploadQueue {
        UploadQueue(
            uploader: uploader, recordingsRoot: root, staging: staging,
            onStatus: status ?? { _ in }
        )
    }

    func testAStuckSessionStepsOutOfTheQueueWithoutStoppingIt() async throws {
        try makeClosedSession("2026-08-18_09-00-00")
        try makeClosedSession("2026-08-19_09-00-00")
        let uploader = ScriptedUploader(outcomes: [
            "2026-08-18_09-00-00": .stuck(sessionID: "2026-08-18_09-00-00", reason: "unreadable"),
        ])
        var notices: [BacklogNotice] = []

        let summary = await makeQueue(uploader: uploader, status: { notices.append($0) }).drain()

        XCTAssertEqual(summary.stuck, ["2026-08-18_09-00-00"])
        XCTAssertEqual(summary.uploaded, ["2026-08-19_09-00-00"], "the queue proceeded past it")
        XCTAssertNil(summary.stopped)
        XCTAssertTrue(notices.contains(
            .needsDecision(sessionID: "2026-08-18_09-00-00", reason: "unreadable")
        ))
    }

    func testAStuckSessionIsNotRetriedAndIsCountedSeparately() async throws {
        let directory = try makeClosedSession("2026-08-18_09-00-00")
        let uploader = ScriptedUploader(outcomes: [
            "2026-08-18_09-00-00": .stuck(sessionID: "2026-08-18_09-00-00", reason: "unreadable"),
        ])
        _ = await makeQueue(uploader: uploader).drain()

        let queue = makeQueue(uploader: uploader)
        let report = await queue.report()
        let summary = await queue.drain()

        XCTAssertEqual(report.pending, 0, "a session waiting on the user is not waiting on the network")
        XCTAssertEqual(report.stuck, 1)
        XCTAssertTrue(summary.stuck.isEmpty, "it must not be retried")
        XCTAssertTrue(
            FileManager.default.fileExists(atPath: directory.appendingPathComponent("audio.wav").path),
            "stuck is not deleted; both resolutions are the user's"
        )
    }

    func testALockedPhoneStopsTheDrainAndCountsAgainstNothing() async throws {
        // The real uploader, because this is the one T10 condition a simulator
        // can produce: a read that fails while protected data is unavailable.
        try makeClosedSession("2026-08-18_09-00-00")
        try FileManager.default.setAttributes(
            [.posixPermissions: 0],
            ofItemAtPath: root.appendingPathComponent("2026-08-18_09-00-00/audio.wav").path
        )
        let transport = ScriptedTransport()
        let uploader = SessionUploader(
            transport: transport, staging: staging,
            isExpensivePath: { false }, protectedDataAvailable: { false }, onStatus: { _ in }
        )
        var notices: [BacklogNotice] = []
        let queue = UploadQueue(
            uploader: uploader, recordingsRoot: root, staging: staging,
            onStatus: { notices.append($0) }
        )

        let summary = await queue.drain()

        XCTAssertEqual(summary.stopped, .deviceLocked)
        XCTAssertTrue(notices.contains(.stopped(.deviceLocked)))
        let queued = await queue.queued()
        XCTAssertEqual(queued.first?.failures, 0, "a locked phone is not a failing session")
        let stuck = await queue.report().stuck
        XCTAssertEqual(stuck, 0, "and it is not a damaged one")
    }

    // MARK: - What the user is told (INV-6)

    func testTheBacklogIsReportedWithItsSizeAndItsAge() async throws {
        // "The transfer has not been happening" is the condition T8 names, and
        // it is only visible as a count and an age.
        try makeClosedSession("2026-08-09_09-00-00")
        try makeClosedSession("2026-08-19_09-00-00")
        let transport = ScriptedTransport()
        transport.failSessions = ["2026-08-09_09-00-00", "2026-08-19_09-00-00"]
        let stamp = DateFormatter()
        stamp.dateFormat = "yyyy-MM-dd_HH-mm-ss"
        let today = stamp.date(from: "2026-08-21_09-00-00")!
        var notices: [BacklogNotice] = []

        _ = await makeQueue(transport, now: { today }, status: { notices.append($0) }).drain()

        XCTAssertEqual(
            notices.first,
            .pending(sessions: 2, oldest: "2026-08-09_09-00-00", ageDays: 12)
        )
    }

    func testAnUnparseableSessionNameGetsNoAgeRatherThanAnInventedOne() async throws {
        try makeClosedSession("imported-from-somewhere")
        let transport = ScriptedTransport()
        var notices: [BacklogNotice] = []

        _ = await makeQueue(transport, status: { notices.append($0) }).drain()

        XCTAssertEqual(notices.first, .pending(sessions: 1, oldest: "imported-from-somewhere", ageDays: nil))
    }

    func testTheReportSurvivesARelaunch() async throws {
        try makeClosedSession("2026-08-18_09-00-00")
        let transport = ScriptedTransport()
        transport.failSessions = ["2026-08-18_09-00-00"]
        for _ in 0 ..< 3 { _ = await makeQueue(transport).drain() }

        // A fresh queue, as after a relaunch: the set-aside state is on disk,
        // not in memory, or a phone that restarts nightly never sets anything
        // aside and never surfaces one.
        let report = await makeQueue(transport).report()

        XCTAssertEqual(report.pending, 1)
        XCTAssertEqual(report.setAside, 1)
        XCTAssertEqual(report.oldest, "2026-08-18_09-00-00")
    }

    func testALockedPhoneStopsTheDrainBeforeItDecidesTheBacklogIsEmpty() async throws {
        // The silent half of the same defect. A transcript that cannot be read
        // is refused by `eligibility`, and `notEligible` lands in `skipped` —
        // a count of sessions that were looked at and passed over. Every
        // session on a phone that had not been unlocked since boot would land
        // there, the drain would walk the whole backlog, and the report would
        // say nothing was pending while nothing had been read.
        try makeClosedSession("2026-08-18_09-00-00")
        try makeClosedSession("2026-08-19_09-00-00")
        for name in ["2026-08-18_09-00-00", "2026-08-19_09-00-00"] {
            try FileManager.default.setAttributes(
                [.posixPermissions: 0],
                ofItemAtPath: root.appendingPathComponent("\(name)/transcript.jsonl").path
            )
        }
        let transport = ScriptedTransport()
        let uploader = SessionUploader(
            transport: transport, staging: staging,
            isExpensivePath: { false }, protectedDataAvailable: { false }, onStatus: { _ in }
        )
        var notices: [BacklogNotice] = []
        let queue = UploadQueue(
            uploader: uploader, recordingsRoot: root, staging: staging,
            onStatus: { notices.append($0) }
        )

        let summary = await queue.drain()

        XCTAssertEqual(summary.stopped, .deviceLocked)
        XCTAssertTrue(summary.skipped.isEmpty, "a session nothing could read was not passed over; it was not read")
        XCTAssertTrue(notices.contains(.stopped(.deviceLocked)))
        let report = await queue.report()
        XCTAssertEqual(report.pending, 2, "the backlog is two sessions deep, not empty")
    }

}
