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
    /// A session the user deleted whose chunks iCloud would not let go of yet.
    /// Surfaced rather than swallowed: it is the user's storage, and T7 already
    /// says the software reports quota rather than deciding about it.
    case orphanedInCloud(sessionID: String)
    case releasedOrphan(sessionID: String)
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
    /// Sessions no longer on the phone that may still be occupying iCloud.
    /// Not folded into any other count: nothing the user does to this phone
    /// changes it, and it is resolved by a connection rather than by them.
    public var orphaned: Int = 0
}

public struct DrainSummary: Equatable, Sendable {
    public var acknowledged: [String] = []
    /// Uploaded in full and waiting for the Mac.  Deliberately not counted as
    /// done: T5 has no elapsed time that turns this into success.
    public var uploaded: [String] = []
    public var skipped: [String] = []
    public var setAside: [String] = []
    public var stuck: [String] = []
    /// Deleted sessions whose iCloud copies this drain finally got back.
    public var releasedOrphans: [String] = []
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
    private let isRecording: @Sendable (URL) -> Bool
    /// The session `drain()` is suspended inside.  Actor isolation does not help
    /// here: `drain` awaits the uploader, and a `delete` message is free to run
    /// at that suspension point, so without this the user could delete the
    /// directory a transfer is reading.
    private var uploading: String?
    /// Deleted since the current drain read its state.  `drain` holds `state`
    /// and `failures` in locals across every await and writes them back at the
    /// end, so a delete landing mid-drain would have its bookkeeping overwritten
    /// by a snapshot taken before it happened — the deleted session's failure
    /// count and stuck reason resurrected for a directory that is gone.
    private var deletedSinceDrainStarted: Set<String> = []

    public init(
        uploader: any SessionUploading,
        recordingsRoot: URL,
        staging: URL,
        setAsideAfter: Int = UploadQueue.defaultSetAsideAfter,
        now: @escaping @Sendable () -> Date = Date.init,
        isRecording: @escaping @Sendable (URL) -> Bool = { url in
            FileManager.default.fileExists(atPath: url.appendingPathComponent(".active").path)
        },
        onStatus: @escaping @Sendable (BacklogNotice) -> Void
    ) {
        self.uploader = uploader
        self.recordingsRoot = recordingsRoot
        self.staging = staging
        self.setAsideAfter = setAsideAfter
        self.now = now
        self.isRecording = isRecording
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
            .filter { state.stuckReasons[$0.lastPathComponent] == nil }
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
        // Counted against the directories that exist, not against the state
        // file.  The stuck set is durable and the directory is not, so a stuck
        // session removed by any means used to be counted forever — "1 needs
        // your decision" with no row anywhere to make it on, permanently.
        let onDisk = Set(sessionDirectories().map(\.lastPathComponent))
        return BacklogReport(
            pending: sessions.count,
            setAside: sessions.filter(\.setAside).count,
            stuck: loadState().stuckReasons.keys.filter(onDisk.contains).count,
            oldest: oldest,
            oldestAgeDays: oldest.flatMap(ageInDays),
            orphaned: orphans().count
        )
    }

    /// Works the queue until it runs out or hits a condition that will apply to
    /// every later session too.
    @discardableResult
    public func drain() async -> DrainSummary {
        var summary = DrainSummary()
        deletedSinceDrainStarted.removeAll()
        summary.releasedOrphans = await releaseOrphans()
        var state = loadState()
        var failures = state.failures
        let sessions = queued()
        announce(sessions)

        for session in sessions {
            if Task.isCancelled {
                onStatus(.cancelled)
                return summary
            }
            // Deleted while this drain was suspended in an earlier session's
            // upload.  Its directory is gone; asking the uploader would return
            // `.notEligible` and count as a skip, which reads as "we looked and
            // it was not ready" rather than "the user removed it".
            if deletedSinceDrainStarted.contains(session.sessionID) { continue }
            if session.setAside { onStatus(.retryingSetAside(sessionID: session.sessionID)) }

            uploading = session.sessionID
            let outcome = await uploader.upload(session: session.url)
            uploading = nil
            switch outcome {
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
                state.stuckReasons[id] = reason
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

    // MARK: - What the user sees, and what they can remove

    /// Every session on the phone with what it is doing, for the screen T8 asks
    /// for: "warn early enough to act on it" needs somewhere to act.
    ///
    /// - Parameter protectedDataAvailable: read by the caller, on the main actor
    ///   where `isProtectedDataAvailable` lives.  Not defaulted, because a
    ///   default of `true` would turn a locked phone's unreadable root into a
    ///   confident empty list.
    public func catalog(protectedDataAvailable: Bool, interrupted: Set<String> = []) -> SessionCatalog {
        let listing = listRoot(protectedDataAvailable: protectedDataAvailable)
        let state = loadState()
        return SessionCatalog.partition(
            directories: listing.directories,
            live: Set(listing.directories.filter(isRecording).map(\.lastPathComponent)),
            stuck: state.stuckReasons,
            failures: state.failures,
            setAsideAfter: setAsideAfter,
            ledgers: ledgers(),
            interrupted: interrupted,
            root: listing.root,
            orphans: orphans()
        )
    }

    /// Remove a session at the user's request.  T8's other half: "delete
    /// nothing" constrains the software, not the person holding the phone.
    ///
    /// - Parameter confirmingLossOfOnlyCopy: the caller asserting it has shown
    ///   the consequence and been told to go ahead.  A session whose bytes exist
    ///   nowhere else is not deleted without it, and the default is the safe
    ///   answer so a new call site cannot destroy a recording by omission.
    public func delete(
        sessionID: String,
        protectedDataAvailable: Bool,
        confirmingLossOfOnlyCopy: Bool = false
    ) async -> DeletionOutcome {
        if uploading == sessionID {
            return .refused("This session is transferring right now. Try again in a moment.")
        }
        let catalogued = catalog(protectedDataAvailable: protectedDataAvailable)
        guard let entry = catalogued.entries.first(where: { $0.sessionID == sessionID }) else {
            // Distinguished from a successful delete on purpose.  Reporting
            // "removed, 0 bytes" for a session that was never found would make a
            // catalog read against an unreadable root — which lists nothing —
            // look like it had cleared the phone.
            return .refused("That session is not on this phone.")
        }
        switch entry.consequence {
        case let .refused(why):
            return .refused(why)
        case let .losesTheOnlyCopy(why) where !confirmingLossOfOnlyCopy:
            return .needsConfirmation(why)
        case .losesTheOnlyCopy, .reclaimsSpaceOnly:
            break
        }

        // Asked for every session that might be occupying iCloud, and the
        // delete proceeds whatever the answer.
        //
        // An earlier version refused when the release failed, on the grounds
        // that once the local session is gone nothing can be sealed and no
        // later drain reaches the acknowledgment that would have tidied the
        // chunks. The reasoning about the chunks was right and the conclusion
        // was wrong: what is lost is the *record of what to release*, not the
        // ability to release it. So the record is kept and the session is not.
        //
        // Refusing also produced the dead end T8 exists to prevent. A full
        // phone with no signal cannot start a session, because T8 forbids
        // deleting to make room; the sessions occupying the most space are
        // exactly the unacknowledged ones; and every delete would refuse. The
        // user could neither record nor recover, and the one action that fixes
        // it is the one being refused — reachable from an ordinary flight.
        // "Delete nothing" constrains software acting unprompted. It never
        // constrained the user.
        if resident(of: entry) > 0 {
            switch await uploader.release(sessionID: sessionID) {
            case .released, .nothingToRelease:
                break
            case let .failed(refusal):
                recordOrphan(entry, refusal: refusal)
            }
        }

        let reclaimed = byteSize(of: entry.directory)
        do {
            try FileManager.default.removeItem(at: entry.directory)
        } catch {
            // Not `try?`.  Under `completeUntilFirstUserAuthentication` a delete
            // before first unlock genuinely fails, and swallowing it would take
            // the row off the screen while the bytes stayed on the disk — the
            // exact opposite of what was tapped.
            return .failed("Could not delete this session: \(error.localizedDescription)")
        }

        deletedSinceDrainStarted.insert(sessionID)
        if orphans()[sessionID] != nil { onStatus(.orphanedInCloud(sessionID: sessionID)) }
        var state = loadState()
        var failures = state.failures
        failures[sessionID] = nil
        state.stuckReasons[sessionID] = nil
        save(state, failures)
        return .deleted(sessionID: sessionID, reclaimedBytes: reclaimed)
    }

    /// Bytes this session may still be occupying in iCloud.  Read for the
    /// delivered case too: `settle()` already tried to tidy and is documented as
    /// not caring whether it worked, so a delivered session can have chunks up
    /// there just as an unacknowledged one can.
    private func resident(of entry: CatalogEntry) -> Int {
        if case let .uploaded(bytes) = entry.standing { return bytes }
        return ledgers()[entry.sessionID]?.residentBytes ?? 0
    }

    /// A session that is gone from the phone and may still be in the user's
    /// iCloud.  Written before the directory is removed, into staging, which is
    /// outside the recordings root by design and outlives any session.
    public struct OrphanedUpload: Codable, Equatable, Sendable {
        public var sessionID: String
        public var manifestDigest: String
        public var residentBytes: Int
        public var attempts: Int
        /// The last thing iCloud said.  Carried so a user asking why their
        /// storage has not come back gets the reason rather than a count.
        public var lastReason: String
        /// Who can clear `lastReason`, as a value rather than as something to
        /// be inferred from its wording.
        ///
        /// Optional, and the `nil` is load-bearing: a record written before this
        /// field existed was never classified, and nothing here is entitled to
        /// decide retrospectively that it was somebody's to fix.  T13.1's row
        /// MUST treat `nil` as its own case -- neither "the app is handling it"
        /// nor "please go and fix this" -- because a `nil` that renders like
        /// `.waiting` is this file's own defect wearing a fourth hat.
        public var recourse: Recourse?
        /// True when this record was reconstructed from a filename because the
        /// file's contents could not be read.
        ///
        /// Deliberately absent from `CodingKeys`, so it is never written and
        /// never read back.  It is not a fact about the orphan; it is a fact
        /// about *this process's* attempt to read the file, and a persisted
        /// record asserting "I am unreadable" would be self-refuting -- it
        /// would have had to be read to say so.  Keeping it in memory also
        /// means it cannot participate in the schema problem the rest of this
        /// struct exists to survive.
        public var unreadable: Bool = false

        /// Only the persisted fields.  `unreadable` is not one of them.
        private enum CodingKeys: String, CodingKey {
            case sessionID, manifestDigest, residentBytes, attempts, lastReason, recourse
        }

        init(
            sessionID: String,
            manifestDigest: String,
            residentBytes: Int,
            attempts: Int,
            lastReason: String,
            recourse: Recourse? = nil,
            unreadable: Bool = false
        ) {
            self.sessionID = sessionID
            self.manifestDigest = manifestDigest
            self.residentBytes = residentBytes
            self.attempts = attempts
            self.lastReason = lastReason
            self.recourse = recourse
            self.unreadable = unreadable
        }

        /// Written by hand because the synthesized one would delete phones'
        /// records the next time this struct gains a field.
        ///
        /// Swift's synthesized `init(from:)` throws `keyNotFound` on a missing
        /// key even when the property has a default value -- verified against
        /// this toolchain, not assumed, because the default *reads* like a
        /// fallback and is not one.  Combined with the `try?` in `orphans()`,
        /// which skips what it cannot decode, adding one field would silently
        /// drop every orphan record already on a device: not "failed to read",
        /// but absent from the dictionary, never retried, and the user's iCloud
        /// left holding chunks with nothing on the phone recording that they
        /// are there.  This struct's whole purpose is not to forget that.
        ///
        /// So every field but the session id is optional on the way in.  A
        /// record from an older build decodes with the details it had; a record
        /// from a newer build decodes with the fields this build understands.
        public init(from decoder: Decoder) throws {
            let values = try decoder.container(keyedBy: CodingKeys.self)
            sessionID = try values.decode(String.self, forKey: .sessionID)
            manifestDigest = try values.decodeIfPresent(String.self, forKey: .manifestDigest) ?? ""
            residentBytes = try values.decodeIfPresent(Int.self, forKey: .residentBytes) ?? 0
            attempts = try values.decodeIfPresent(Int.self, forKey: .attempts) ?? 0
            lastReason = try values.decodeIfPresent(String.self, forKey: .lastReason) ?? ""
            // No `?? .waiting`.  An older record carries a reason and no
            // classification, and defaulting it would state as a finding the
            // one thing this record does not contain.
            recourse = try values.decodeIfPresent(Recourse.self, forKey: .recourse)
            // It decoded, so it was readable.  Stated rather than left to the
            // property's default, because that is the whole claim.
            unreadable = false
        }
    }

    /// T12.2/T12.3.  Whether enough time has passed since the last attempt.
    ///
    /// The clock is the orphan file's modification time, deliberately not a
    /// field.  A `lastAttemptAt` inside the record would have to be written on
    /// every tick, and writing is the one action an unreadable record cannot
    /// survive -- it would pace correctly while destroying exactly the records
    /// T11 exists to protect.  `attempts` is not the clock either: it resets
    /// whenever the record cannot be parsed, so pacing derived from it would
    /// retry the least recoverable entries at full cadence forever.
    private func dueForRetry(_ sessionID: String, _ record: OrphanedUpload) -> Bool {
        guard let attributes = try? FileManager.default
            .attributesOfItem(atPath: orphanURL(sessionID).path),
            let attempted = attributes[.modificationDate] as? Date
        else {
            // No readable clock is not "not due".  A record whose timestamp we
            // could not read is retried, which costs one request; treating it
            // as recently attempted would park it forever, and it would be the
            // damaged records -- the ones with the least else going for them --
            // that got parked.
            return true
        }
        let elapsed = now().timeIntervalSince(attempted)
        // A clock reading in the future means the mtime is not something we
        // can reason about (a device clock that moved, a restore). Retry.
        guard elapsed >= 0 else { return true }
        return elapsed >= UploadQueue.backoff(for: record.recourse)
    }

    static func backoff(for recourse: Recourse?) -> TimeInterval {
        switch recourse {
        case .waiting: return retryWaitingAfter
        case .user: return retryUserActionAfter
        case .neither: return retryPermanentAfter
        case nil:
            // Never classified -- a record from a build before the field
            // existed. Given the shortest wait deliberately: one attempt is all
            // it takes to classify it, after which it paces like everything
            // else. The alternative is guessing a cadence from the one thing
            // the record does not say.
            return retryWaitingAfter
        }
    }

    /// Advances the retry clock without touching the record's bytes.
    ///
    /// Measured, not assumed: `setAttributes([.modificationDate:])` advanced
    /// the clock by 3599s without opening the file for reading, leaving the
    /// contents intact and still unparseable.  T12.2 accepts another mechanism
    /// only if it has that property -- pacing correctly is not enough.
    ///
    /// `try?` because under `completeUntilFirstUserAuthentication` this fails
    /// before first unlock like every other access.  Unpaced-until-unlock is
    /// the safe direction: nothing retries before unlock either.
    private func pace(_ sessionID: String) {
        try? FileManager.default.setAttributes(
            [.modificationDate: now()], ofItemAtPath: orphanURL(sessionID).path
        )
    }

    private func orphanURL(_ sessionID: String) -> URL {
        staging.appendingPathComponent("\(sessionID).orphan.json")
    }

    public func orphans() -> [String: OrphanedUpload] {
        let names = (try? FileManager.default.contentsOfDirectory(atPath: staging.path)) ?? []
        var found: [String: OrphanedUpload] = [:]
        for name in names where name.hasSuffix(".orphan.json") {
            let sessionID = String(name.dropLast(".orphan.json".count))
            if let data = try? Data(contentsOf: staging.appendingPathComponent(name)),
               let entry = try? JSONDecoder().decode(OrphanedUpload.self, from: data) {
                found[entry.sessionID] = entry
                continue
            }
            // The file existing is the fact; its contents are only the details.
            //
            // This used to `continue`, which spelled "this phone cannot read its
            // own record" exactly like "there is no such record" -- and the
            // consequence was not a missing detail but a forgotten orphan: gone
            // from the dictionary, never passed to `releaseOrphans`, chunks left
            // in the user's iCloud with nothing anywhere saying so.
            //
            // A record that cannot be parsed still names its session, because
            // the session id is in the filename.  That is enough to keep asking
            // iCloud to let the chunks go, which is the only thing the record is
            // for.
            found[sessionID] = OrphanedUpload(
                sessionID: sessionID,
                manifestDigest: "",
                residentBytes: 0,
                attempts: 0,
                lastReason: "this phone could not read its own record of what iCloud is holding",
                unreadable: true
            )
        }
        return found
    }

    private func recordOrphan(_ entry: CatalogEntry, refusal: ReleaseRefusal) {
        let ledger = ledgers()[entry.sessionID]
        let record = OrphanedUpload(
            sessionID: entry.sessionID,
            manifestDigest: ledger?.manifestDigest ?? "",
            residentBytes: ledger?.residentBytes ?? resident(of: entry),
            attempts: (orphans()[entry.sessionID]?.attempts ?? 0) + 1,
            lastReason: refusal.reason,
            recourse: refusal.recourse
        )
        try? FileManager.default.createDirectory(
            at: staging, withIntermediateDirectories: true,
            attributes: RecordingsLocation.directoryAttributes
        )
        guard let data = try? JSONEncoder().encode(record) else { return }
        try? data.write(to: orphanURL(entry.sessionID), options: .atomic)
        // This record exists *because* a release just failed, so the file's
        // creation is itself the last attempt and the retry clock starts here.
        // Stamped with this queue's `now` rather than the filesystem's, so
        // there is one clock and a test that moves time moves all of it.
        pace(entry.sessionID)
        // The upload ledger goes: it is keyed to a session that no longer
        // exists, and leaving it would put a deleted session's bytes into the
        // resident-cap arithmetic under a record that reads like a live upload.
        // The orphan entry carries the same bytes, saying what they are.
        try? FileManager.default.removeItem(
            at: staging.appendingPathComponent("\(entry.sessionID).upload.json")
        )
    }

    /// T12.  How long to leave an orphan alone after a failed release, by who
    /// can actually clear it.
    ///
    /// Not tuned against anything measured; these are stated assumptions.  What
    /// is not an assumption is the ordering: a condition the app is waiting out
    /// deserves the next drain, one the user must act on deserves time for them
    /// to act, and one nobody can fix deserves to stop spending battery on the
    /// same answer.  T12.1 is explicit that permanence changes the cadence and
    /// never the persistence -- none of these ever drops the record.
    public static let retryWaitingAfter: TimeInterval = 60
    public static let retryUserActionAfter: TimeInterval = 15 * 60
    public static let retryPermanentAfter: TimeInterval = 6 * 60 * 60

    /// Try again for the sessions whose chunks were left behind.
    ///
    /// Runs at the head of every drain, so the retry rides the same connection
    /// the transfers do rather than needing a schedule of its own. A release
    /// that reports nothing to release is terminal and the entry is dropped; a
    /// failure keeps it, with the count and the reason updated, because the
    /// alternative is forgetting that somebody's storage is still occupied.
    @discardableResult
    public func releaseOrphans() async -> [String] {
        var cleared: [String] = []
        for (id, record) in orphans() {
            guard dueForRetry(id, record) else { continue }
            switch await uploader.release(sessionID: id) {
            case .released, .nothingToRelease:
                try? FileManager.default.removeItem(at: orphanURL(id))
                cleared.append(id)
                onStatus(.releasedOrphan(sessionID: id))
            case let .failed(refusal):
                // A record we could not read is not rewritten.  `record` would
                // be the placeholder `orphans()` synthesized, and encoding it
                // would replace the one copy of what iCloud is holding with a
                // manifest digest of "" and a resident count of 0 -- values
                // indistinguishable from a real orphan that genuinely occupies
                // nothing.  That is this file's own failure mode one step
                // later: `orphans()` stopped forgetting, and this arm would
                // launder the forgetting into a record that looks like a fact.
                // The bytes stay as they are, in case a later build can read
                // them; the filename is what keeps the retry reachable, and
                // nothing here touches that.
                //
                // It is still *paced*, which is the point of keeping the clock
                // outside the contents (T12.2): `pace` advances the file's
                // modification time without opening it, so a record we cannot
                // read is slowed down and kept byte-for-byte for a later build
                // that can.
                pace(id)
                guard !record.unreadable else { continue }
                var updated = record
                updated.attempts += 1
                updated.lastReason = refusal.reason
                updated.recourse = refusal.recourse
                if let data = try? JSONEncoder().encode(updated) {
                    try? data.write(to: orphanURL(id), options: .atomic)
                    // Re-stamped after the write, because the write set the
                    // clock to whatever the filesystem thought "now" was rather
                    // than to this queue's `now`.  One clock, read and written
                    // in one place, or a test can move time and the pacing
                    // will not notice.
                    pace(id)
                }
            }
        }
        return cleared
    }

    private func byteSize(of directory: URL) -> Int64 {
        let manager = FileManager.default
        guard let walk = manager.enumerator(
            at: directory,
            includingPropertiesForKeys: [.totalFileAllocatedSizeKey, .fileAllocatedSizeKey]
        ) else { return 0 }
        var total: Int64 = 0
        for case let url as URL in walk {
            let values = try? url.resourceValues(
                forKeys: [.totalFileAllocatedSizeKey, .fileAllocatedSizeKey]
            )
            // Allocated rather than logical size: what the user gets back is
            // blocks, and a WAV's logical length understates a sparse-free file
            // on APFS by whatever the tail block rounds up to.
            total += Int64(values?.totalFileAllocatedSize ?? values?.fileAllocatedSize ?? 0)
        }
        return total
    }

    /// The listing, and whether it happened.  `sessionDirectories()` answers
    /// `[]` to both "no sessions" and "could not read", which is fine for a
    /// drain — nothing to do either way — and wrong for a screen that would
    /// render the second as a cleared phone.
    private func listRoot(
        protectedDataAvailable: Bool
    ) -> (directories: [URL], root: SweepResult.RootStatus) {
        do {
            _ = try FileManager.default.contentsOfDirectory(atPath: recordingsRoot.path)
        } catch {
            return ([], protectedDataAvailable
                ? .unreadable(error.localizedDescription)
                : .deferredUntilUnlock)
        }
        return (sessionDirectories(), .listed)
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
        case .quotaExceeded, .residentCapReached, .transportUnavailable, .deviceLocked,
             .notSignedIn:
            // A signed-out account is as queue-level as a full one: it will
            // refuse the next session for the same reason it refused this one.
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
        Set(ledgers().values.filter(\.acknowledged).map(\.sessionID))
    }

    /// Every ledger in staging, by session id.  The catalog needs more than the
    /// acknowledged flag — it has to tell a session that uploaded and is waiting
    /// on the Mac from one that has never sent a byte — so the read that used to
    /// answer only the first question now answers both, and there is still one
    /// of it.
    public func ledgers() -> [String: UploadLedger] {
        let names = (try? FileManager.default.contentsOfDirectory(atPath: staging.path)) ?? []
        var found: [String: UploadLedger] = [:]
        for name in names where name.hasSuffix(".upload.json") {
            guard let data = try? Data(contentsOf: staging.appendingPathComponent(name)),
                  let ledger = try? JSONDecoder().decode(UploadLedger.self, from: data)
            else { continue }
            found[ledger.sessionID] = ledger
        }
        return found
    }

    private var stateURL: URL { staging.appendingPathComponent("queue.json") }

    private struct QueueState: Codable {
        var failures: [String: Int] = [:]
        /// Session id to why it can never be sealed, not just the set of ids.
        ///
        /// The reason used to exist only in the transient `.needsDecision`
        /// notice, so a relaunch could tell the user a session needed their
        /// decision and not what the decision was about.  T10 puts the choice on
        /// the user; a choice presented without its reason is not one.
        var stuckReasons: [String: String] = [:]

        init() {}

        enum CodingKeys: String, CodingKey {
            case failures, stuckReasons
            /// The old shape.  Read, never written.
            case stuck
        }

        /// Hand-written because the synthesised decoder throws on a missing key,
        /// and `loadState` swallows a throw into a fresh empty state — so adding
        /// any field to this struct would silently discard every failure count
        /// and every stuck session on the first launch after the upgrade.  The
        /// same hazard the docs name for widening a type, with the on-disk file
        /// as the consumer that does not appear in the diff.
        init(from decoder: Decoder) throws {
            let container = try decoder.container(keyedBy: CodingKeys.self)
            failures = try container.decodeIfPresent([String: Int].self, forKey: .failures) ?? [:]
            stuckReasons = try container.decodeIfPresent(
                [String: String].self, forKey: .stuckReasons
            ) ?? [:]
            guard let legacy = try container.decodeIfPresent(Set<String>.self, forKey: .stuck)
            else { return }
            // Migrated rather than dropped.  Forgetting that these are stuck
            // would put them back in the queue to fail three more times each and
            // arrive at the same place, having spent a backlog's worth of
            // attempts to do it.
            for id in legacy where stuckReasons[id] == nil {
                stuckReasons[id] = "an earlier version did not record the reason"
            }
        }

        func encode(to encoder: Encoder) throws {
            var container = encoder.container(keyedBy: CodingKeys.self)
            try container.encode(failures, forKey: .failures)
            try container.encode(stuckReasons, forKey: .stuckReasons)
        }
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
        // Applied on every write, including the drain's, so a snapshot taken
        // before a delete cannot put the deleted session's bookkeeping back.
        for id in deletedSinceDrainStarted {
            written.failures[id] = nil
            written.stuckReasons[id] = nil
        }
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

public enum DeletionOutcome: Equatable, Sendable {
    case deleted(sessionID: String, reclaimedBytes: Int64)
    /// The consequence has not been shown yet.  Separate from `.refused`
    /// because they need opposite responses: this one is answered by asking,
    /// and a UI that folded them together would either nag about deletes that
    /// can never happen or silently swallow the ones that can.
    case needsConfirmation(String)
    case refused(String)
    case failed(String)
}
