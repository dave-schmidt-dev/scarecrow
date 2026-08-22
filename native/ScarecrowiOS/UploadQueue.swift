import Foundation

/// T8.  The design's normal state is a queue, not a transfer: the Mac is asleep,
/// travelling or rebuilt, and the phone keeps recording.
///
/// Oldest first, because that bounds the worst-case age of the backlog and keeps
/// the archive contiguous — and with a set-aside, because oldest-first on its
/// own has head-of-line blocking, which turns one session that cannot upload
/// into a phone that transfers nothing ever again.

/// What the queue tells the user.  T8's reportable condition is not "the
/// transfer failed" but "the transfer has not been happening", which is the
/// harder one to notice because nothing goes wrong at any single moment.
public enum BacklogNotice: Equatable, Sendable {
    case pending(sessions: Int, oldest: String?, ageDays: Int?)
    case setAside(sessionID: String, failures: Int)
    /// T10.  A session that cannot be sealed and never will be.  Surfaced
    /// because both resolutions — keep it or delete it — are the user's, and
    /// the software does neither on its own.
    case needsDecision(sessionID: String, reason: String)
    case retryingSetAside(sessionID: String)
    /// The drain stopped for a reason that will apply equally to every later
    /// session, so continuing would only repeat it.
    case stopped(UploadPause)
    case cancelled
}

public struct BacklogReport: Equatable, Sendable {
    public let pending: Int
    public let setAside: Int
    /// Not part of `pending`: a stuck session is waiting on the user, not on
    /// the network, and folding the two would make "14 sessions waiting" a
    /// number that no amount of connectivity ever reduces.
    public let stuck: Int
    public let oldest: String?
    public let oldestAgeDays: Int?
}

public struct DrainSummary: Equatable, Sendable {
    public var acknowledged: [String] = []
    /// Uploaded in full and waiting for the Mac.  Deliberately not counted as
    /// done: T5 has no elapsed time that turns this into success.
    public var uploaded: [String] = []
    public var skipped: [String] = []
    public var setAside: [String] = []
    public var stuck: [String] = []
    public var stopped: UploadPause?
}

public actor UploadQueue {
    /// How many failures before a session steps out of the way.  Three attempts
    /// distinguishes a session that is broken from one that met a bad network,
    /// without holding the queue for long if it is the former.
    public static let defaultSetAsideAfter = 3

    private let uploader: any SessionUploading
    private let recordingsRoot: URL
    private let staging: URL
    private let setAsideAfter: Int
    private let now: @Sendable () -> Date
    private let onStatus: @Sendable (BacklogNotice) -> Void

    public init(
        uploader: any SessionUploading,
        recordingsRoot: URL,
        staging: URL,
        setAsideAfter: Int = UploadQueue.defaultSetAsideAfter,
        now: @escaping @Sendable () -> Date = Date.init,
        onStatus: @escaping @Sendable (BacklogNotice) -> Void
    ) {
        self.uploader = uploader
        self.recordingsRoot = recordingsRoot
        self.staging = staging
        self.setAsideAfter = setAsideAfter
        self.now = now
        self.onStatus = onStatus
    }

    /// Sessions waiting, oldest first, with the set-aside ones last.
    ///
    /// Set aside is not abandoned (T5): they are still in the queue, still
    /// retried, and nothing about them is deleted or presumed delivered.  They
    /// are simply not allowed to stand in front of everyone else.
    public func queued() -> [QueuedSession] {
        let state = loadState()
        let failures = state.failures
        let delivered = acknowledgedSessionIDs()
        let sessions = sessionDirectories()
            // T10: a session that cannot succeed must not hold a queue slot.
            .filter { !state.stuck.contains($0.lastPathComponent) }
            // A delivered session stays on the phone — T5 releases the iCloud
            // copies, not the recording — so without this it would sit in the
            // queue forever and be re-sealed, and re-hashed, on every drain.
            .filter { !delivered.contains($0.lastPathComponent) }
            .map { url -> QueuedSession in
            let id = url.lastPathComponent
            let count = failures[id] ?? 0
            return QueuedSession(sessionID: id, url: url, failures: count, setAside: count >= setAsideAfter)
        }
        return sessions.filter { !$0.setAside } + sessions.filter { $0.setAside }
    }

    public func report() -> BacklogReport {
        let sessions = queued()
        let oldest = sessions.first?.sessionID
        return BacklogReport(
            pending: sessions.count,
            setAside: sessions.filter(\.setAside).count,
            stuck: loadState().stuck.count,
            oldest: oldest,
            oldestAgeDays: oldest.flatMap(ageInDays)
        )
    }

    /// Works the queue until it runs out or hits a condition that will apply to
    /// every later session too.
    @discardableResult
    public func drain() async -> DrainSummary {
        var summary = DrainSummary()
        var state = loadState()
        var failures = state.failures
        let sessions = queued()
        announce(sessions)

        for session in sessions {
            if Task.isCancelled {
                onStatus(.cancelled)
                return summary
            }
            if session.setAside { onStatus(.retryingSetAside(sessionID: session.sessionID)) }

            switch await uploader.upload(session: session.url) {
            case let .acknowledged(id):
                failures[session.sessionID] = nil
                summary.acknowledged.append(id)
            case let .uploaded(id):
                // Progress, not failure: the chunks are up and the Mac has not
                // spoken.  Clearing the count matters — a session that needed
                // two attempts to finish must not carry them into the next
                // week of waiting.
                failures[session.sessionID] = nil
                summary.uploaded.append(id)
            case .notEligible:
                // A session still being recorded, or one whose transcript never
                // reached a terminal record.  Neither is a transfer failure and
                // neither is fixed by retrying, so no count is kept.
                summary.skipped.append(session.sessionID)
            case let .stuck(id, reason):
                // Recorded, not retried, and the drain continues: one dead
                // session must not become a phone that transfers nothing.
                state.stuck.insert(id)
                failures[id] = nil
                summary.stuck.append(id)
                onStatus(.needsDecision(sessionID: id, reason: reason))
            case .cancelled:
                onStatus(.cancelled)
                summary.stopped = nil
                save(state, failures)
                return summary
            case let .paused(pause):
                if let pause = queueLevel(pause) {
                    // Quota, cap, network: every later session meets the same
                    // wall, so draining on would be a retry loop that reports
                    // the same condition n times.
                    onStatus(.stopped(pause))
                    summary.stopped = pause
                    save(state, failures)
                    return summary
                }
                record(&failures, session, into: &summary)
            case .failed:
                record(&failures, session, into: &summary)
            }
        }

        save(state, failures)
        announce(queued())
        return summary
    }

    // MARK: - Failure bookkeeping

    private func record(_ failures: inout [String: Int], _ session: QueuedSession, into summary: inout DrainSummary) {
        let count = (failures[session.sessionID] ?? 0) + 1
        failures[session.sessionID] = count
        if count >= setAsideAfter, !session.setAside {
            onStatus(.setAside(sessionID: session.sessionID, failures: count))
            summary.setAside.append(session.sessionID)
        }
    }

    private func announce(_ sessions: [QueuedSession]) {
        let oldest = sessions.first?.sessionID
        onStatus(.pending(
            sessions: sessions.count,
            oldest: oldest,
            ageDays: oldest.flatMap(ageInDays)
        ))
    }

    /// Which pauses are about the queue rather than about one session.
    ///
    /// A mismatched acknowledgment is the session's own problem and the next
    /// one may be fine; a full account is not.
    private func queueLevel(_ pause: UploadPause) -> UploadPause? {
        switch pause {
        case .quotaExceeded, .residentCapReached, .transportUnavailable, .deviceLocked:
            return pause
        case .acknowledgmentMismatch:
            return nil
        }
    }

    // MARK: - Disk

    /// Directory names are R2's timestamps, so lexicographic order is
    /// chronological order and no attribute has to be read to sort the queue.
    private func sessionDirectories() -> [URL] {
        let manager = FileManager.default
        let names = (try? manager.contentsOfDirectory(atPath: recordingsRoot.path)) ?? []
        return names.sorted().compactMap { name in
            var isDirectory: ObjCBool = false
            let url = recordingsRoot.appendingPathComponent(name, isDirectory: true)
            guard manager.fileExists(atPath: url.path, isDirectory: &isDirectory), isDirectory.boolValue
            else { return nil }
            return url
        }
    }

    private func ageInDays(of sessionID: String) -> Int? {
        let formatter = DateFormatter()
        formatter.dateFormat = "yyyy-MM-dd_HH-mm-ss"
        formatter.timeZone = .current
        // A session id that does not parse gets no age rather than an age of
        // zero: "today" is a claim, and this one would be invented.
        guard let start = formatter.date(from: String(sessionID.prefix(19))) else { return nil }
        return Calendar.current.dateComponents([.day], from: start, to: now()).day
    }

    /// Sessions the Mac has acknowledged, read from their ledgers rather than
    /// from a list of its own: one record of a fact, not two that can disagree.
    public func acknowledgedSessionIDs() -> Set<String> {
        let names = (try? FileManager.default.contentsOfDirectory(atPath: staging.path)) ?? []
        var delivered: Set<String> = []
        for name in names where name.hasSuffix(".upload.json") {
            guard let data = try? Data(contentsOf: staging.appendingPathComponent(name)),
                  let ledger = try? JSONDecoder().decode(UploadLedger.self, from: data),
                  ledger.acknowledged
            else { continue }
            delivered.insert(ledger.sessionID)
        }
        return delivered
    }

    private var stateURL: URL { staging.appendingPathComponent("queue.json") }

    private struct QueueState: Codable {
        var failures: [String: Int] = [:]
        var stuck: Set<String> = []
    }

    private func loadState() -> QueueState {
        guard let data = try? Data(contentsOf: stateURL),
              let state = try? JSONDecoder().decode(QueueState.self, from: data)
        else { return QueueState() }
        return state
    }

    private func save(_ state: QueueState, _ failures: [String: Int]) {
        var written = state
        written.failures = failures
        try? FileManager.default.createDirectory(
            at: staging, withIntermediateDirectories: true,
            attributes: RecordingsLocation.directoryAttributes
        )
        guard let data = try? JSONEncoder().encode(written) else { return }
        try? data.write(to: stateURL, options: .atomic)
    }
}

public struct QueuedSession: Equatable, Sendable {
    public let sessionID: String
    public let url: URL
    public let failures: Int
    public let setAside: Bool
}
