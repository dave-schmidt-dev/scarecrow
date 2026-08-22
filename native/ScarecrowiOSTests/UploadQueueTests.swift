import CryptoKit
import XCTest

/// T8.  These are tests about ordering, about what a failure costs the sessions
/// behind it, and about what the user is told while nothing is happening.
/// A clock a test can move, so pacing can be exercised without a test that
/// sleeps for six hours.  `@Sendable` closures cannot capture a `var`, and the
/// clock has to move after the queue has already been handed it.
private final class Clock: @unchecked Sendable {
    private let lock = NSLock()
    private var value = Date(timeIntervalSince1970: 1_770_000_000)
    var now: Date {
        lock.lock(); defer { lock.unlock() }
        return value
    }

    func advance(_ seconds: TimeInterval) {
        lock.lock()
        value += seconds
        lock.unlock()
    }
}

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
    private final class ScriptedUploader: SessionUploading, @unchecked Sendable {
        let outcomes: [String: UploadOutcome]
        /// Sessions whose iCloud copies refuse to go.  The queue's handling of
        /// that is the difference between a delete that strands bytes in
        /// somebody's storage and one that does not.
        var releaseFails: Set<String> = []
        private(set) var released: [String] = []
        /// Run while an upload is suspended, so a test can land another actor
        /// message in the middle of a drain.
        var duringUpload: (@Sendable (String) async -> Void)?

        init(outcomes: [String: UploadOutcome]) { self.outcomes = outcomes }

        func upload(session: URL) async -> UploadOutcome {
            let id = session.lastPathComponent
            await duringUpload?(id)
            return outcomes[id] ?? .uploaded(sessionID: id)
        }

        func release(sessionID: String) async -> ReleaseOutcome {
            released.append(sessionID)
            if releaseFails.contains(sessionID) { return .failed(ReleaseRefusal(reason: "no connection", recourse: .waiting)) }
            return releaseOutcome
        }
        var releaseOutcome: ReleaseOutcome = .released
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

// MARK: - The backlog screen, and clearing it (T8)

/// T8's other half.  "Delete nothing" constrains the software; the person
/// holding the phone has to be able to see what is waiting and remove it.
final class BacklogDeletionTests: XCTestCase {
    private var root: URL!
    private var staging: URL!

    override func setUpWithError() throws {
        let unique = UUID().uuidString
        root = URL(fileURLWithPath: NSTemporaryDirectory())
            .appendingPathComponent("scarecrow-ios-del-\(unique)")
        staging = URL(fileURLWithPath: NSTemporaryDirectory())
            .appendingPathComponent("scarecrow-ios-delstage-\(unique)")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: staging, withIntermediateDirectories: true)
    }

    override func tearDownWithError() throws {
        try? FileManager.default.removeItem(at: root)
        try? FileManager.default.removeItem(at: staging)
    }

    private final class Uploader: SessionUploading, @unchecked Sendable {
        var releaseFails: Set<String> = []
        private(set) var released: [String] = []
        var duringUpload: (@Sendable (String) async -> Void)?
        var outcomes: [String: UploadOutcome] = [:]

        func upload(session: URL) async -> UploadOutcome {
            let id = session.lastPathComponent
            await duringUpload?(id)
            return outcomes[id] ?? .uploaded(sessionID: id)
        }

        func release(sessionID: String) async -> ReleaseOutcome {
            released.append(sessionID)
            if releaseFails.contains(sessionID) { return .failed(ReleaseRefusal(reason: "no connection", recourse: .waiting)) }
            return releaseOutcome
        }
        var releaseOutcome: ReleaseOutcome = .released

        func wasReleased(_ id: String) -> Bool { released.contains(id) }
    }

    @discardableResult
    private func makeSession(_ name: String, marker: Bool = false) throws -> URL {
        let directory = root.appendingPathComponent(name)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        try Data(repeating: 7, count: 64).write(to: directory.appendingPathComponent("audio.wav"))
        try Data("{\"type\":\"session_metrics\",\"terminal\":true}".utf8)
            .write(to: directory.appendingPathComponent("transcript.jsonl"))
        if marker { try Data("{}".utf8).write(to: directory.appendingPathComponent(".active")) }
        return directory
    }

    private func writeLedger(
        _ id: String, chunks: [RecordProgress], acknowledged: Bool
    ) throws {
        let manifest = SessionManifest(
            sessionID: id, chunkBytes: 32, chunkCount: chunks.count,
            chunks: chunks.indices.map { ArchiveChunkEntry(n: $0, sha256: "d") },
            files: [ArchiveFileEntry(
                name: "audio.wav", offset: 0, bytes: 32 * chunks.count,
                sha256: "d", unreadable: nil
            )],
            terminalRecordType: "session_metrics"
        )
        var ledger = UploadLedger(manifest: manifest, digest: "digest")
        ledger.chunks = chunks
        ledger.acknowledged = acknowledged
        try JSONEncoder().encode(ledger)
            .write(to: staging.appendingPathComponent("\(id).upload.json"))
    }

    /// T12 paces orphan retries off the record file's modification time, so a
    /// test that wants a second attempt has to move time rather than simply
    /// call again.  Shared by every queue this class builds, so the pacing is
    /// exercised rather than sidestepped.
    private let clock = Clock()

    private func makeQueue(
        _ uploader: Uploader,
        status: (@Sendable (BacklogNotice) -> Void)? = nil
    ) -> UploadQueue {
        let clock = self.clock
        return UploadQueue(
            uploader: uploader, recordingsRoot: root, staging: staging,
            now: { clock.now },
            onStatus: status ?? { _ in }
        )
    }

    private func exists(_ name: String) -> Bool {
        FileManager.default.fileExists(atPath: root.appendingPathComponent(name).path)
    }

    // MARK: - Consequences are shown before they happen

    func testDeletingAnUntransferredSessionAsksFirstAndChangesNothing() async throws {
        try makeSession("2026-08-18_09-00-00")
        let queue = makeQueue(Uploader())

        let outcome = await queue.delete(
            sessionID: "2026-08-18_09-00-00", protectedDataAvailable: true
        )

        guard case .needsConfirmation = outcome else {
            return XCTFail("deleted the only copy without asking: \(outcome)")
        }
        XCTAssertTrue(exists("2026-08-18_09-00-00"), "the recording was removed anyway")
    }

    func testTheSameDeleteGoesThroughOnceTheConsequenceIsAccepted() async throws {
        try makeSession("2026-08-18_09-00-00")
        let queue = makeQueue(Uploader())

        let outcome = await queue.delete(
            sessionID: "2026-08-18_09-00-00",
            protectedDataAvailable: true,
            confirmingLossOfOnlyCopy: true
        )

        guard case let .deleted(id, bytes) = outcome else {
            return XCTFail("confirmed delete did not happen: \(outcome)")
        }
        XCTAssertEqual(id, "2026-08-18_09-00-00")
        XCTAssertGreaterThan(bytes, 0, "reported reclaiming nothing for a session with audio in it")
        XCTAssertFalse(exists("2026-08-18_09-00-00"))
    }

    func testADeliveredSessionNeedsNoConfirmationBecauseTheMacHasIt() async throws {
        try makeSession("2026-08-18_09-00-00")
        try writeLedger("2026-08-18_09-00-00", chunks: [.confirmed], acknowledged: true)
        let queue = makeQueue(Uploader())

        let outcome = await queue.delete(
            sessionID: "2026-08-18_09-00-00", protectedDataAvailable: true
        )

        guard case .deleted = outcome else {
            return XCTFail("asked the user to confirm losing a copy the Mac already has: \(outcome)")
        }
        XCTAssertFalse(exists("2026-08-18_09-00-00"))
    }

    func testTheSessionBeingRecordedIsNotDeletableAtAll() async throws {
        try makeSession("2026-08-18_09-00-00", marker: true)
        let queue = makeQueue(Uploader())

        let outcome = await queue.delete(
            sessionID: "2026-08-18_09-00-00",
            protectedDataAvailable: true,
            confirmingLossOfOnlyCopy: true
        )

        guard case .refused = outcome else {
            return XCTFail("deleted a session that was being written to: \(outcome)")
        }
        XCTAssertTrue(exists("2026-08-18_09-00-00"))
    }

    // MARK: - Nothing is stranded in somebody else's iCloud

    func testDeletingAnUploadedSessionReleasesItsCopiesFirst() async throws {
        try makeSession("2026-08-18_09-00-00")
        try writeLedger("2026-08-18_09-00-00", chunks: [.confirmed], acknowledged: false)
        let uploader = Uploader()
        let queue = makeQueue(uploader)

        let outcome = await queue.delete(
            sessionID: "2026-08-18_09-00-00",
            protectedDataAvailable: true,
            confirmingLossOfOnlyCopy: true
        )

        guard case .deleted = outcome else { return XCTFail("\(outcome)") }
        XCTAssertTrue(
            uploader.wasReleased("2026-08-18_09-00-00"),
            "the local copy went and the iCloud chunks stayed, with nothing left to seal them"
        )
    }

    /// A failed release keeps the *record*, not the session.
    ///
    /// This used to refuse the delete, which produced the dead end T8 exists to
    /// prevent: a full phone with no signal cannot start a session, the sessions
    /// occupying the most space are the unacknowledged ones, and every delete
    /// would refuse — so the user could neither record nor recover, and the one
    /// action that fixes it was the one being blocked.  What is actually lost
    /// when the session goes is the record of what to release, so that is what
    /// is kept.
    func testAFailedReleaseRecordsAnOrphanAndDeletesAnyway() async throws {
        try makeSession("2026-08-18_09-00-00")
        try writeLedger("2026-08-18_09-00-00", chunks: [.confirmed], acknowledged: false)
        let uploader = Uploader()
        uploader.releaseFails = ["2026-08-18_09-00-00"]
        var notices: [BacklogNotice] = []
        let queue = makeQueue(uploader, status: { notices.append($0) })

        let outcome = await queue.delete(
            sessionID: "2026-08-18_09-00-00",
            protectedDataAvailable: true,
            confirmingLossOfOnlyCopy: true
        )

        guard case .deleted = outcome else {
            return XCTFail("the user could not clear their own phone: \(outcome)")
        }
        XCTAssertFalse(exists("2026-08-18_09-00-00"))
        let orphaned = await queue.orphans()
        XCTAssertEqual(orphaned["2026-08-18_09-00-00"]?.residentBytes, 32)
        XCTAssertEqual(orphaned["2026-08-18_09-00-00"]?.lastReason, "no connection")
        XCTAssertTrue(
            notices.contains(.orphanedInCloud(sessionID: "2026-08-18_09-00-00")),
            "the user was not told their iCloud still holds the chunks"
        )
    }

    /// The orphan's whole purpose: the next drain gets the storage back without
    /// the user doing anything, riding the same connection the transfers do.
    func testTheNextDrainReleasesWhatAnEarlierDeleteCouldNot() async throws {
        try makeSession("2026-08-18_09-00-00")
        try writeLedger("2026-08-18_09-00-00", chunks: [.confirmed], acknowledged: false)
        let uploader = Uploader()
        uploader.releaseFails = ["2026-08-18_09-00-00"]
        let queue = makeQueue(uploader)
        _ = await queue.delete(
            sessionID: "2026-08-18_09-00-00",
            protectedDataAvailable: true,
            confirmingLossOfOnlyCopy: true
        )
        let before = await queue.orphans()
        XCTAssertEqual(before.count, 1)

        uploader.releaseFails = []
        clock.advance(UploadQueue.retryPermanentAfter)
        let summary = await queue.drain()

        XCTAssertEqual(summary.releasedOrphans, ["2026-08-18_09-00-00"])
        let after = await queue.orphans()
        XCTAssertTrue(after.isEmpty, "the entry outlived the release it was waiting for")
    }

    /// Terminal, and the reason `release` is three cases rather than a `Bool`:
    /// "nothing there" and "could not reach" need opposite follow-up, and a
    /// `Bool` would have retried a permanently-unreleasable session forever.
    func testAnOrphanIsDroppedWhenICloudHasNothingLeftToRelease() async throws {
        try makeSession("2026-08-18_09-00-00")
        try writeLedger("2026-08-18_09-00-00", chunks: [.confirmed], acknowledged: false)
        let uploader = Uploader()
        uploader.releaseFails = ["2026-08-18_09-00-00"]
        let queue = makeQueue(uploader)
        _ = await queue.delete(
            sessionID: "2026-08-18_09-00-00",
            protectedDataAvailable: true,
            confirmingLossOfOnlyCopy: true
        )

        uploader.releaseFails = []
        uploader.releaseOutcome = .nothingToRelease
        clock.advance(UploadQueue.retryPermanentAfter)
        _ = await queue.releaseOrphans()

        let after = await queue.orphans()
        XCTAssertTrue(after.isEmpty)
    }

    /// A failure that keeps failing keeps the record, with the count going up.
    /// Forgetting it would forget that somebody's storage is still occupied.
    func testAnOrphanThatStillCannotBeReleasedKeepsItsRecordAndCountsUp() async throws {
        try makeSession("2026-08-18_09-00-00")
        try writeLedger("2026-08-18_09-00-00", chunks: [.confirmed], acknowledged: false)
        let uploader = Uploader()
        uploader.releaseFails = ["2026-08-18_09-00-00"]
        let queue = makeQueue(uploader)
        _ = await queue.delete(
            sessionID: "2026-08-18_09-00-00",
            protectedDataAvailable: true,
            confirmingLossOfOnlyCopy: true
        )

        clock.advance(UploadQueue.retryPermanentAfter)
        _ = await queue.releaseOrphans()
        clock.advance(UploadQueue.retryPermanentAfter)
        _ = await queue.releaseOrphans()

        let after = await queue.orphans()
        XCTAssertEqual(after["2026-08-18_09-00-00"]?.attempts, 3, "the retries were not recorded")
        let report = await queue.report()
        XCTAssertEqual(report.orphaned, 1)
        XCTAssertEqual(report.pending, 0, "an orphan was counted as something the user can act on")
    }

    /// The deleted session's ledger must not survive as a live upload record:
    /// it would put a gone session's bytes into the resident-cap arithmetic.
    func testAnOrphanedSessionsUploadLedgerDoesNotStayBehind() async throws {
        try makeSession("2026-08-18_09-00-00")
        try writeLedger("2026-08-18_09-00-00", chunks: [.confirmed], acknowledged: false)
        let uploader = Uploader()
        uploader.releaseFails = ["2026-08-18_09-00-00"]
        let queue = makeQueue(uploader)

        _ = await queue.delete(
            sessionID: "2026-08-18_09-00-00",
            protectedDataAvailable: true,
            confirmingLossOfOnlyCopy: true
        )

        XCTAssertFalse(
            FileManager.default.fileExists(
                atPath: staging.appendingPathComponent("2026-08-18_09-00-00.upload.json").path
            ),
            "a deleted session is still counted as a live upload against the cap"
        )
        let orphaned = await queue.orphans()
        XCTAssertEqual(orphaned["2026-08-18_09-00-00"]?.residentBytes, 32, "the bytes were forgotten")
    }

    /// The same rule for the delivered case, which is where it started.
    func testAFailedReleaseDoesNotBlockDeletingASessionTheMacAlreadyHas() async throws {
        try makeSession("2026-08-18_09-00-00")
        try writeLedger("2026-08-18_09-00-00", chunks: [.confirmed], acknowledged: true)
        let uploader = Uploader()
        uploader.releaseFails = ["2026-08-18_09-00-00"]
        let queue = makeQueue(uploader)

        let outcome = await queue.delete(
            sessionID: "2026-08-18_09-00-00", protectedDataAvailable: true
        )

        guard case .deleted = outcome else { return XCTFail("\(outcome)") }
        XCTAssertFalse(exists("2026-08-18_09-00-00"))
        XCTAssertTrue(
            uploader.wasReleased("2026-08-18_09-00-00"),
            "a delivered session's chunks were never asked about — settle() is documented "
                + "as not caring whether its own tidy-up worked, so they can still be up there"
        )
        let orphaned = await queue.orphans()
        XCTAssertEqual(
            orphaned["2026-08-18_09-00-00"]?.residentBytes, 32,
            "the failed release left no record that iCloud may still hold the chunks"
        )
    }

    // MARK: - Against a drain

    /// Actor isolation does not cover this.  `drain` awaits the uploader, and a
    /// `delete` message runs at that suspension point — so without an explicit
    /// in-flight id the user could delete the directory a transfer is reading.
    func testASessionCannotBeDeletedWhileItIsTheOneTransferring() async throws {
        try makeSession("2026-08-18_09-00-00")
        let uploader = Uploader()
        let queue = makeQueue(uploader)
        let captured = Captured()
        uploader.duringUpload = { [weak queue] id in
            guard let queue else { return }
            await captured.record(await queue.delete(
                sessionID: id, protectedDataAvailable: true, confirmingLossOfOnlyCopy: true
            ))
        }

        _ = await queue.drain()

        let outcome = await captured.value
        guard case .refused = outcome else {
            return XCTFail("deleted a session out from under its own upload: \(String(describing: outcome))")
        }
        XCTAssertTrue(exists("2026-08-18_09-00-00"))
    }

    /// A delete that lands while a *different* session is uploading must survive
    /// the drain's final write.  `drain` holds the queue state in locals across
    /// every await, so without stripping the deleted ids that snapshot puts the
    /// removed session's bookkeeping straight back.
    ///
    /// The order matters and the first version of this test got it wrong: it
    /// deleted the session the drain had not reached yet, which the loop's own
    /// `continue` skips before anything is written about it, so the strip was
    /// never involved and the test passed against a build without it.  The
    /// session has to be one the drain has *already recorded something about*.
    ///
    /// Asserted against the state file rather than `report()`, because `report`
    /// now counts stuck sessions against the directories on disk — so it answers
    /// zero whether the entry was stripped or merely orphaned, and the cost of
    /// not stripping is a `queue.json` that accumulates bookkeeping for sessions
    /// that will never exist again.
    func testADeleteDuringADrainIsNotPutBackByTheDrainsOwnSave() async throws {
        try makeSession("2026-08-18_09-00-00")
        try makeSession("2026-08-19_09-00-00")
        let uploader = Uploader()
        uploader.outcomes = [
            "2026-08-18_09-00-00": .stuck(sessionID: "2026-08-18_09-00-00", reason: "unreadable"),
        ]
        let queue = makeQueue(uploader)
        let captured = Captured()
        // Fires on the *second* session, by which time the first has already
        // been written into the drain's local state as stuck.
        uploader.duringUpload = { [weak queue] id in
            guard let queue, id == "2026-08-19_09-00-00" else { return }
            await captured.record(await queue.delete(
                sessionID: "2026-08-18_09-00-00",
                protectedDataAvailable: true,
                confirmingLossOfOnlyCopy: true
            ))
        }

        _ = await queue.drain()

        let recorded = await captured.value
        guard case .deleted = recorded else {
            return XCTFail("\(String(describing: recorded))")
        }
        XCTAssertFalse(exists("2026-08-18_09-00-00"))
        XCTAssertFalse(
            stuckIDsInStateFile().contains("2026-08-18_09-00-00"),
            "the drain's snapshot put a deleted session back into the state file"
        )
    }

    private func stuckIDsInStateFile() -> Set<String> {
        guard let data = try? Data(contentsOf: staging.appendingPathComponent("queue.json")),
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let reasons = object["stuckReasons"] as? [String: String]
        else { return [] }
        return Set(reasons.keys)
    }

    private actor Captured {
        var value: DeletionOutcome?
        func record(_ outcome: DeletionOutcome) { value = outcome }
    }

    // MARK: - Counting what is there

    /// The count used to come from the state file alone, so a stuck session
    /// whose directory went away was reported forever: "1 needs your decision",
    /// with no row anywhere to make it on.
    func testAStuckSessionNoLongerOnDiskIsNotStillCounted() async throws {
        try makeSession("2026-08-18_09-00-00")
        let uploader = Uploader()
        uploader.outcomes = [
            "2026-08-18_09-00-00": .stuck(sessionID: "2026-08-18_09-00-00", reason: "unreadable"),
        ]
        let queue = makeQueue(uploader)
        _ = await queue.drain()
        let before = await queue.report().stuck
        XCTAssertEqual(before, 1)

        try FileManager.default.removeItem(at: root.appendingPathComponent("2026-08-18_09-00-00"))

        let after = await queue.report().stuck
        XCTAssertEqual(after, 0)
    }

    // MARK: - Could not look

    /// A delete against a root that could not be listed must not report success.
    /// The catalog is empty either way, and "removed, 0 bytes" for a session
    /// that was never found would read as a phone that had just been cleared.
    func testADeleteAgainstAnUnreadableRootRefusesRatherThanReportingSuccess() async throws {
        try makeSession("2026-08-18_09-00-00")
        try FileManager.default.setAttributes([.posixPermissions: 0o000], ofItemAtPath: root.path)
        defer {
            try? FileManager.default.setAttributes(
                [.posixPermissions: 0o755], ofItemAtPath: root.path
            )
        }
        let queue = makeQueue(Uploader())

        let catalogued = await queue.catalog(protectedDataAvailable: true)
        let outcome = await queue.delete(
            sessionID: "2026-08-18_09-00-00",
            protectedDataAvailable: true,
            confirmingLossOfOnlyCopy: true
        )

        XCTAssertNotEqual(catalogued.root, .listed, "an unreadable root reported as listed")
        guard case .refused = outcome else {
            return XCTFail("reported a delete that could not have happened: \(outcome)")
        }
    }

    // MARK: - The state file survives its own schema changing

    /// `loadState` swallows a decode failure into a fresh empty state, so a
    /// `QueueState` that throws on a key it has not seen would silently discard
    /// every failure count and stuck session on the first launch after an
    /// upgrade.  Both directions are pinned here.
    /// The legacy stuck session has a directory on disk, and that is the whole
    /// point.  The first version used an id with nothing behind it, so `queued()`
    /// could never have returned it and the assertion held whether the migration
    /// ran or not — a test that passed because nothing could have happened,
    /// against code written to make sure something did.
    func testQueueStateReadsAFileWrittenBeforeTheReasonsExisted() async throws {
        try makeSession("2026-08-18_09-00-00")
        try makeSession("2026-08-17_09-00-00")
        try Data(#"{"failures":{"2026-08-18_09-00-00":2},"stuck":["2026-08-17_09-00-00"]}"#.utf8)
            .write(to: staging.appendingPathComponent("queue.json"))
        let queue = makeQueue(Uploader())

        let queued = await queue.queued()

        XCTAssertEqual(
            queued.first(where: { $0.sessionID == "2026-08-18_09-00-00" })?.failures, 2,
            "the failure counts were reset by a file the decoder did not recognise"
        )
        XCTAssertFalse(
            queued.contains { $0.sessionID == "2026-08-17_09-00-00" },
            "a session an older build recorded as stuck was put back in the queue to "
                + "fail three more times and arrive in the same place"
        )
        let catalogued = await queue.catalog(protectedDataAvailable: true)
        XCTAssertEqual(
            catalogued.entries.first { $0.sessionID == "2026-08-17_09-00-00" }?.standing,
            .needsDecision(reason: "an earlier version did not record the reason"),
            "the migrated session lost the fact that it needs a decision"
        )
    }

    func testQueueStateReadsAFileMissingTheKeysItDoesNotHaveYet() async throws {
        try makeSession("2026-08-18_09-00-00")
        try Data(#"{"failures":{"2026-08-18_09-00-00":1}}"#.utf8)
            .write(to: staging.appendingPathComponent("queue.json"))

        let queued = await makeQueue(Uploader()).queued()

        XCTAssertEqual(queued.first?.failures, 1)
    }
}


// MARK: - The record of what iCloud is still holding (T11)

/// An orphan record is the only thing on the phone that knows a deleted
/// session's chunks are occupying somebody's iCloud.  Everything here is about
/// not losing it.
final class OrphanRecordDurabilityTests: XCTestCase {
    private var root: URL!
    private var staging: URL!

    override func setUpWithError() throws {
        let unique = UUID().uuidString
        root = URL(fileURLWithPath: NSTemporaryDirectory())
            .appendingPathComponent("scarecrow-ios-orphan-\(unique)")
        staging = URL(fileURLWithPath: NSTemporaryDirectory())
            .appendingPathComponent("scarecrow-ios-orphanstage-\(unique)")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: staging, withIntermediateDirectories: true)
    }

    override func tearDownWithError() throws {
        try? FileManager.default.removeItem(at: root)
        try? FileManager.default.removeItem(at: staging)
    }

    private final class Uploader: SessionUploading, @unchecked Sendable {
        private(set) var released: [String] = []
        var releaseOutcome: ReleaseOutcome = .released
        func upload(session: URL) async -> UploadOutcome { .uploaded(sessionID: session.lastPathComponent) }
        func release(sessionID: String) async -> ReleaseOutcome {
            released.append(sessionID)
            return releaseOutcome
        }
    }

    private func makeQueue(_ uploader: Uploader) -> UploadQueue {
        UploadQueue(uploader: uploader, recordingsRoot: root, staging: staging, onStatus: { _ in })
    }

    /// A queue whose clock a test can move, so pacing can be exercised without
    /// a test that sleeps for six hours.
    private func makeQueue(_ uploader: Uploader, at clock: Clock) -> UploadQueue {
        UploadQueue(
            uploader: uploader, recordingsRoot: root, staging: staging,
            now: { clock.now }, onStatus: { _ in }
        )
    }

    private func write(_ json: String, as name: String) throws {
        try Data(json.utf8).write(to: staging.appendingPathComponent(name))
    }

    private func lastAttempt(_ name: String) throws -> Date {
        let attributes = try FileManager.default
            .attributesOfItem(atPath: staging.appendingPathComponent(name).path)
        return try XCTUnwrap(attributes[.modificationDate] as? Date)
    }

    private func stamp(_ name: String, _ date: Date) throws {
        try FileManager.default.setAttributes(
            [.modificationDate: date],
            ofItemAtPath: staging.appendingPathComponent(name).path
        )
    }

    /// A record written by a build that did not have the fields this build has.
    ///
    /// The JSON is a literal on purpose and must stay one.  Producing the
    /// fixture with today's `JSONEncoder` would write today's fields, so the
    /// test would decode a record it had just made and prove nothing about the
    /// version it claims to be about -- the tamper-that-did-not-apply hazard
    /// wearing schema clothes.  These bytes are what an older phone actually
    /// wrote, and they stay checked in even as the struct grows.
    func testARecordFromAnEarlierBuildIsStillRead() async throws {
        try write(
            #"{"sessionID":"2026-08-18_09-00-00","residentBytes":94371840}"#,
            as: "2026-08-18_09-00-00.orphan.json"
        )

        let found = await makeQueue(Uploader()).orphans()

        XCTAssertEqual(found["2026-08-18_09-00-00"]?.residentBytes, 94_371_840)
        XCTAssertEqual(
            found["2026-08-18_09-00-00"]?.attempts, 0,
            "a field the older build never wrote should default, not throw"
        )
        XCTAssertNil(
            found["2026-08-18_09-00-00"]?.recourse,
            """
            T13.1: this record was written before anything classified who could clear it, \
            and defaulting to .waiting would state as a finding the one thing it does not \
            contain -- a row would then say the app is handling something nobody ever \
            decided was the app's.
            """
        )
    }

    // MARK: - T12: pacing a record you must not touch

    func testAFreshlyFailedOrphanIsNotRetriedOnTheVeryNextDrain() async throws {
        let clock = Clock()
        let uploader = Uploader()
        uploader.releaseOutcome = .failed(
            ReleaseRefusal(reason: "the network went away", recourse: .waiting)
        )
        try write(
            #"{"sessionID":"2026-08-18_09-00-00","recourse":"waiting"}"#,
            as: "2026-08-18_09-00-00.orphan.json"
        )
        try stamp("2026-08-18_09-00-00.orphan.json", clock.now)

        let queue = makeQueue(uploader, at: clock)
        _ = await queue.releaseOrphans()

        XCTAssertEqual(
            uploader.released, [],
            "a release that failed a moment ago was asked again immediately"
        )

        clock.advance(UploadQueue.retryWaitingAfter)
        _ = await queue.releaseOrphans()

        XCTAssertEqual(
            uploader.released, ["2026-08-18_09-00-00"],
            "the backoff elapsed and the record was still not retried, which is abandonment"
        )
    }

    /// T12.1: permanence changes the cadence, never the persistence.
    func testAPermanentFailureIsSlowedRightDownAndStillKept() async throws {
        let clock = Clock()
        let uploader = Uploader()
        uploader.releaseOutcome = .failed(
            ReleaseRefusal(reason: "the container is misconfigured", recourse: .neither)
        )
        try write(
            #"{"sessionID":"2026-08-18_09-00-00","recourse":"neither"}"#,
            as: "2026-08-18_09-00-00.orphan.json"
        )
        try stamp("2026-08-18_09-00-00.orphan.json", clock.now)

        let queue = makeQueue(uploader, at: clock)
        clock.advance(UploadQueue.retryUserActionAfter)
        _ = await queue.releaseOrphans()

        XCTAssertEqual(
            uploader.released, [],
            "a permanent failure was retried on the cadence of one the user can fix"
        )

        clock.advance(UploadQueue.retryPermanentAfter)
        _ = await queue.releaseOrphans()

        XCTAssertEqual(uploader.released, ["2026-08-18_09-00-00"])
        let stillTracked = await queue.orphans()["2026-08-18_09-00-00"]
        XCTAssertNotNil(
            stillTracked,
            """
            T12.1: the chunks may genuinely be in the user's storage and this record is the \
            only thing that says so. Rarely retried is not the same as dropped.
            """
        )
    }

    /// The clause's whole content: the clock advances and the bytes do not move.
    ///
    /// A `lastAttemptAt` field would pace this correctly and destroy it, because
    /// writing the record is the one action an unreadable record cannot survive.
    func testAnUnreadableRecordIsPacedWithoutBeingRewritten() async throws {
        let clock = Clock()
        let uploader = Uploader()
        uploader.releaseOutcome = .failed(
            ReleaseRefusal(reason: "the network went away", recourse: .waiting)
        )
        let name = "2026-08-18_09-00-00.orphan.json"
        let corrupt = #"{ truncated mid-writ"#
        try write(corrupt, as: name)
        try stamp(name, clock.now.addingTimeInterval(-UploadQueue.retryWaitingAfter))

        _ = await makeQueue(uploader, at: clock).releaseOrphans()

        XCTAssertEqual(
            try String(contentsOf: staging.appendingPathComponent(name), encoding: .utf8),
            corrupt,
            "the one copy of what iCloud is holding was overwritten by a pacing tick"
        )
        XCTAssertEqual(
            try lastAttempt(name), clock.now,
            """
            T12.2: an unreadable record that cannot be paced is retried at full cadence \
            forever -- the inverse of the intent, on exactly the records that most need it.
            """
        )
    }

    /// T12.3, from the direction that bites: `attempts` resets whenever the
    /// record cannot be parsed, so a clock derived from it would run fastest on
    /// the least recoverable entries.
    func testPacingSurvivesTheCounterBeingReset() async throws {
        let clock = Clock()
        let uploader = Uploader()
        uploader.releaseOutcome = .failed(
            ReleaseRefusal(reason: "the network went away", recourse: .waiting)
        )
        let name = "2026-08-18_09-00-00.orphan.json"
        // Unparseable, so `orphans()` synthesizes a placeholder whose `attempts`
        // is 0 no matter how many times this has been tried.
        try write(#"{ truncated mid-writ"#, as: name)
        try stamp(name, clock.now)

        let queue = makeQueue(uploader, at: clock)
        _ = await queue.releaseOrphans()
        _ = await queue.releaseOrphans()

        XCTAssertEqual(
            uploader.released, [],
            "a record whose attempt count is stuck at zero was retried every drain"
        )
        let placeholder = await queue.orphans()["2026-08-18_09-00-00"]
        XCTAssertEqual(placeholder?.attempts, 0)
    }

    func testARecordWithNoReadableClockIsRetriedRatherThanParked() async throws {
        let clock = Clock()
        let uploader = Uploader()
        uploader.releaseOutcome = .failed(
            ReleaseRefusal(reason: "the network went away", recourse: .waiting)
        )
        let name = "2026-08-18_09-00-00.orphan.json"
        try write(#"{"sessionID":"2026-08-18_09-00-00"}"#, as: name)
        // A device clock that moved, or a restore: the last attempt is in the
        // future, so the elapsed time is negative and means nothing.
        try stamp(name, clock.now.addingTimeInterval(86_400))

        _ = await makeQueue(uploader, at: clock).releaseOrphans()

        XCTAssertEqual(
            uploader.released, ["2026-08-18_09-00-00"],
            "an unreasonable timestamp parked the record instead of costing one request"
        )
    }

    /// The nil has to stay visible all the way to the row.
    ///
    /// A classification and its absence are three states, not two, and the
    /// third one renders like the first if nobody separates them: "the app is
    /// retrying" and "nobody ever said" both come out as a row that asks the
    /// user for nothing.
    func testAnUnclassifiedRecordIsNotTheSameAsOneKnownToBeRetrying() async throws {
        try write(
            #"{"sessionID":"2026-08-18_09-00-00","lastReason":"the network went away"}"#,
            as: "2026-08-18_09-00-00.orphan.json"
        )
        try write(
            #"{"sessionID":"2026-08-19_09-00-00","lastReason":"x","recourse":"waiting"}"#,
            as: "2026-08-19_09-00-00.orphan.json"
        )

        let found = await makeQueue(Uploader()).orphans()

        XCTAssertNil(found["2026-08-18_09-00-00"]?.recourse)
        XCTAssertEqual(found["2026-08-19_09-00-00"]?.recourse, .waiting)
        XCTAssertNotEqual(
            found["2026-08-18_09-00-00"]?.recourse,
            found["2026-08-19_09-00-00"]?.recourse,
            "an unclassified record and a retrying one became indistinguishable"
        )
    }

    /// Persisted as its raw string, so an older build reading a newer record
    /// gets a value it can ignore rather than a decode failure -- and so the
    /// spelling is pinned rather than being whatever the enum's case order
    /// happens to make it.
    func testTheRecourseSurvivesBeingWrittenAndReadBack() async throws {
        let record = UploadQueue.OrphanedUpload(
            sessionID: "2026-08-18_09-00-00",
            manifestDigest: "abc",
            residentBytes: 94_371_840,
            attempts: 2,
            lastReason: "iCloud storage is full.",
            recourse: .user
        )

        let data = try JSONEncoder().encode(record)
        let text = try XCTUnwrap(String(data: data, encoding: .utf8))
        XCTAssertTrue(text.contains(#""recourse":"user""#), "written as: \(text)")
        XCTAssertEqual(
            try JSONDecoder().decode(UploadQueue.OrphanedUpload.self, from: data).recourse, .user
        )
    }

    /// The one that used to be fatal: unreadable spelled the same as absent.
    ///
    /// `orphans()` decoded with `try?` and skipped what it could not parse, so a
    /// corrupt record -- or any record written before a field was added -- did
    /// not come back as "could not read this", it came back as no record at all.
    /// `releaseOrphans` never saw it, and the chunks stayed in the user's iCloud
    /// with nothing on the phone saying so.
    func testARecordThisPhoneCannotParseIsNotForgotten() async throws {
        try write("{ this is not json", as: "2026-08-18_09-00-00.orphan.json")

        let found = await makeQueue(Uploader()).orphans()

        XCTAssertNotNil(
            found["2026-08-18_09-00-00"],
            "an unreadable record was dropped, which is how an orphan is forgotten"
        )
        XCTAssertFalse(
            found["2026-08-18_09-00-00"]?.lastReason.isEmpty ?? true,
            "the user should be told the phone could not read its own record"
        )
    }

    /// And it is not merely present in a dictionary: the release actually runs
    /// for it, which is the only thing the record is for.
    func testAnUnparseableRecordIsStillReleasedFromICloud() async throws {
        let clock = Clock()
        try write("\u{0}\u{1}garbage", as: "2026-08-18_09-00-00.orphan.json")
        // T12 paces retries off this file's modification time, and the file was
        // written a moment ago. Backdated so the attempt is due -- the subject
        // here is whether an unreadable record is released at all, not when.
        try stamp("2026-08-18_09-00-00.orphan.json",
                  clock.now.addingTimeInterval(-UploadQueue.retryPermanentAfter))
        let uploader = Uploader()

        let cleared = await makeQueue(uploader, at: clock).releaseOrphans()

        XCTAssertEqual(uploader.released, ["2026-08-18_09-00-00"])
        XCTAssertEqual(cleared, ["2026-08-18_09-00-00"])
        XCTAssertFalse(
            FileManager.default.fileExists(
                atPath: staging.appendingPathComponent("2026-08-18_09-00-00.orphan.json").path
            ),
            "iCloud let go of it, so the record has nothing left to track"
        )
    }

    /// The session id comes from the filename, so a record with nothing legible
    /// in it still names the session it is about.
    func testTheSessionIsNamedByTheFileEvenWhenTheContentsAreNot() async throws {
        try write("", as: "2026-08-18_09-00-00.orphan.json")

        let found = await makeQueue(Uploader()).orphans()

        XCTAssertEqual(found["2026-08-18_09-00-00"]?.sessionID, "2026-08-18_09-00-00")
    }

    /// The half of `releaseOrphans` the success path never reaches.
    ///
    /// When iCloud lets go, the record is deleted and nothing is written, so a
    /// test that only exercises the released arm goes green while the failure
    /// arm quietly re-encodes the synthesized placeholder over the bytes it was
    /// synthesized because it could not read -- turning "we do not know what
    /// this is" into a record claiming an empty digest and zero resident bytes,
    /// which is indistinguishable from a real orphan occupying nothing.
    func testAFailedReleaseDoesNotOverwriteWhatItCouldNotRead() async throws {
        let name = "2026-08-18_09-00-00.orphan.json"
        let original = "{ truncated mid-writ"
        let clock = Clock()
        try write(original, as: name)
        // Backdated, and this one matters more than the others.  Both of this
        // test's assertions -- nothing cleared, bytes unchanged -- also hold if
        // the release is never attempted at all, so under T12's pacing it would
        // pass without the guard it exists to check ever running.  A green test
        // that never reached its subject is the failure this file is about.
        try stamp(name, clock.now.addingTimeInterval(-UploadQueue.retryPermanentAfter))
        let uploader = Uploader()
        uploader.releaseOutcome = .failed(
            ReleaseRefusal(reason: "the network went away", recourse: .waiting)
        )

        let queue = makeQueue(uploader, at: clock)
        let cleared = await queue.releaseOrphans()

        XCTAssertEqual(cleared, [], "nothing was released")
        XCTAssertEqual(
            uploader.released, ["2026-08-18_09-00-00"],
            "the release was never attempted, so the guard under test never ran"
        )
        XCTAssertEqual(
            try String(contentsOf: staging.appendingPathComponent(name), encoding: .utf8),
            original,
            "the only copy of what iCloud is holding was replaced by a placeholder"
        )
    }

    /// The other side of that guard, so it cannot silently stop updating every
    /// record instead of only the unreadable ones.
    func testAFailedReleaseStillCountsTheAttemptOnARecordItCouldRead() async throws {
        let name = "2026-08-18_09-00-00.orphan.json"
        try write(
            #"""
            {"sessionID":"2026-08-18_09-00-00","manifestDigest":"abc123",
             "residentBytes":94371840,"attempts":1,"lastReason":"an earlier reason"}
            """#,
            as: name
        )
        let clock = Clock()
        // As above: due, so the failure arm is reached at all.
        try stamp(name, clock.now.addingTimeInterval(-UploadQueue.retryPermanentAfter))
        let uploader = Uploader()
        uploader.releaseOutcome = .failed(
            ReleaseRefusal(reason: "the network went away", recourse: .waiting)
        )
        let queue = makeQueue(uploader, at: clock)

        _ = await queue.releaseOrphans()
        let after = await queue.orphans()["2026-08-18_09-00-00"]

        XCTAssertEqual(after?.attempts, 2)
        XCTAssertEqual(after?.lastReason, "the network went away")
        XCTAssertEqual(
            after?.residentBytes, 94_371_840,
            "updating the attempt count must not lose what the record was for"
        )
    }
}
