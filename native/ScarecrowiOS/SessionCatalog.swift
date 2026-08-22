import Foundation

/// What a session sitting on this phone is actually doing, in the terms the
/// person holding the phone would use.
///
/// The queue already knows all of this — `queued()` reads the failure counts,
/// the stuck set and the staging ledgers to decide what to work on next. It
/// then *discards* the two categories a user most needs: the delivered sessions
/// (filtered out as uninteresting to a drain) and the stuck ones (filtered out
/// so they cannot hold a slot). Those are precisely the safe delete and the
/// decision T10 says is the user's.
///
/// So this type does no reading of its own. It is handed what the queue already
/// read and partitions it, because `acknowledgedSessionIDs()` is documented as
/// "one record of a fact, not two that can disagree" and a catalog with its own
/// ledger reader would be the second one.
public enum SessionStanding: Equatable, Sendable {
    /// Being written to right now.  Not a queue state at all — it is here so
    /// that the one session that must never be deleted has somewhere to be.
    case recording
    /// Closed, nothing uploaded.  `failures` is attempts that did not stick;
    /// `setAside` means it has stepped out of the queue's way but is still in it.
    case waiting(failures: Int, setAside: Bool)
    /// Chunks are in iCloud and the Mac has not spoken.  T5: there is no elapsed
    /// time that turns this into success, which is why it is not `.delivered`
    /// and why deleting it still loses the only copy anybody has confirmed.
    case uploaded(residentBytes: Int)
    /// The Mac acknowledged it.  The only standing where deleting costs nothing.
    case delivered
    /// T10.  Cannot be sealed and never will be.  Both resolutions are the
    /// user's, and the software does neither on its own.
    case needsDecision(reason: String)
}

/// What deleting would actually do, as a value rather than a boolean.
///
/// A boolean here would have to be `isSafe`, and every state added later would
/// default to one side of it. This way the mapping is a `switch` with no
/// `default`, so a sixth standing does not compile until somebody has decided
/// whether losing it is recoverable.
public enum DeletionConsequence: Equatable, Sendable {
    /// The bytes exist somewhere the user has been told about.
    case reclaimsSpaceOnly
    /// Deleting destroys the recording.  The string is the reason, and it is
    /// shown, not logged — this is the confirmation's whole content.
    case losesTheOnlyCopy(String)
    /// Not offered at all.
    case refused(String)
}

public struct CatalogEntry: Equatable, Sendable {
    public let sessionID: String
    public let directory: URL
    public let standing: SessionStanding
    /// True when the launch sweep found this session marked live by a process
    /// that had died.  A property of how it *ended*, orthogonal to where it is
    /// in the queue — a session can be both interrupted and delivered.  Carried
    /// on the row so the two facts appear together instead of in two lists that
    /// each show the same session saying different things about it.
    public let endedWithoutClosing: Bool

    public init(
        sessionID: String,
        directory: URL,
        standing: SessionStanding,
        endedWithoutClosing: Bool = false
    ) {
        self.sessionID = sessionID
        self.directory = directory
        self.standing = standing
        self.endedWithoutClosing = endedWithoutClosing
    }

    public var consequence: DeletionConsequence {
        switch standing {
        case .recording:
            return .refused("This session is recording right now.")
        case .delivered:
            return .reclaimsSpaceOnly
        case .uploaded:
            return .losesTheOnlyCopy(
                "This session finished uploading, but the Mac has not confirmed it yet. "
                    + "Deleting it now is permanent if the Mac never picks it up."
            )
        case .waiting:
            return .losesTheOnlyCopy(
                "This session has not transferred. This phone holds the only copy."
            )
        case let .needsDecision(reason):
            return .losesTheOnlyCopy(
                "This session cannot be transferred (\(reason)). "
                    + "This phone holds the only copy, and deleting it is how it ends."
            )
        }
    }
}

/// The catalog, and whether the phone could be looked at.
///
/// `root` is `SweepResult.RootStatus` rather than a second enum saying the same
/// thing: it is the same question about the same directory, asked by a different
/// caller. And it is here for the reason it is there — `entries: []` means both
/// "nothing is waiting" and "nothing could be read", and a backlog screen that
/// renders the second as the first tells the user their phone is clear at the
/// exact moment it cannot know that.
/// T13.1.  A session that is no longer on the phone and whose chunks iCloud may
/// still be holding.
///
/// Separate from `CatalogEntry` because it is not a session on this device: the
/// directory is gone, there is nothing to play, nothing to delete and nothing
/// to retry by hand.  Folding it into the same list would give every consumer
/// a row where half the affordances mean nothing.
///
/// `attempts` is deliberately **not a field here**.  T13.1 says the count must
/// not be shown, and the strongest form of that is a row that cannot show it --
/// stronger than a test, because a test only catches the person who adds it
/// back where a test was looking.
public struct OrphanedRow: Equatable, Sendable, Identifiable {
    public let sessionID: String
    /// nil when the amount is not known, and never `0`.
    ///
    /// T11's placeholder for an unreadable record carries `residentBytes: 0`,
    /// so a row printing that number would state as measured fact the one thing
    /// the record could not tell us -- T11.1's collapse arriving at the last
    /// step before the user, where there is nothing after it to catch it.
    ///
    /// A readable record claiming zero collapses to nil too.  A real orphan
    /// occupying nothing is not a thing this can distinguish from the
    /// placeholder, and "not known" is the honest reading of both.
    public let residentBytes: Int?
    /// The last thing iCloud said, which is what belongs here instead of a count.
    public let lastReason: String
    /// nil when this record was written before anything classified it.  Its own
    /// case, never folded into `.waiting`: an unclassified record is not a
    /// promise that the app is working on it.
    public let recourse: Recourse?

    public var id: String { sessionID }

    public init(
        sessionID: String, residentBytes: Int?, lastReason: String, recourse: Recourse?
    ) {
        self.sessionID = sessionID
        self.residentBytes = residentBytes
        self.lastReason = lastReason
        self.recourse = recourse
    }
}

public extension OrphanedRow {
    /// Whether the row asks the person holding the phone to do something.
    ///
    /// Exposed as a decision rather than left implicit in the wording, so a
    /// test can check the rule T13.1 states -- ask when only they can act, and
    /// never when the app will act by itself -- without asserting on prose.
    var asksTheUser: Bool { recourse == .user }

    /// The fact.  Everything else on the row qualifies it.
    var headline: String {
        "This session is no longer on this phone, and iCloud may still be holding its data."
    }

    var amountLine: String {
        guard let residentBytes else { return "Amount held: not known" }
        return "Amount held: \(BacklogViewModel.describe(bytes: Int64(residentBytes)))"
    }

    /// What is happening and whose move it is.
    var summaryLine: String {
        switch recourse {
        case .user:
            // The only arm that asks.  `lastReason` is already the specific
            // sentence -- signed out, storage full -- so the request follows it
            // rather than replacing it with something vaguer.
            return "\(lastReason) This one needs you."
        case .waiting:
            return "\(lastReason) Still trying."
        case .neither:
            // Says it is not working and asks for nothing.  Inventing an action
            // to fill the space sends somebody to re-enter a password that was
            // never the problem.
            return "\(lastReason) This cannot be cleared from here."
        case nil:
            // No claim in either direction.  "Still trying" would be a promise
            // nothing made, and asking would be a request nothing justified.
            return lastReason.isEmpty ? "The reason was not recorded." : lastReason
        }
    }
}

public struct SessionCatalog: Equatable, Sendable {
    public let entries: [CatalogEntry]
    public let root: SweepResult.RootStatus
    /// T13.1.  Read in the same pass as `entries` so the screen cannot show a
    /// backlog from one moment and its orphans from another.
    public let orphaned: [OrphanedRow]

    public init(
        entries: [CatalogEntry],
        root: SweepResult.RootStatus,
        orphaned: [OrphanedRow] = []
    ) {
        self.entries = entries
        self.root = root
        self.orphaned = orphaned
    }

    public var deliverable: [CatalogEntry] {
        entries.filter { if case .delivered = $0.standing { return true } else { return false } }
    }

    /// Sort the queue's own readings into standings.  Everything here was read
    /// by the caller; nothing is read again.
    public static func partition(
        directories: [URL],
        live: Set<String>,
        stuck: [String: String],
        failures: [String: Int],
        setAsideAfter: Int,
        ledgers: [String: UploadLedger],
        interrupted: Set<String> = [],
        root: SweepResult.RootStatus = .listed,
        orphans: [String: UploadQueue.OrphanedUpload] = [:]
    ) -> SessionCatalog {
        let entries = directories.map { url -> CatalogEntry in
            let id = url.lastPathComponent
            return CatalogEntry(
                sessionID: id,
                directory: url,
                standing: standing(
                    for: id,
                    live: live,
                    stuck: stuck,
                    failures: failures,
                    setAsideAfter: setAsideAfter,
                    ledger: ledgers[id]
                ),
                endedWithoutClosing: interrupted.contains(id)
            )
        }
        return SessionCatalog(
            entries: entries,
            root: root,
            orphaned: orphans.values
                .sorted { $0.sessionID < $1.sessionID }
                .map(OrphanedRow.init)
        )
    }

    private static func standing(
        for id: String,
        live: Set<String>,
        stuck: [String: String],
        failures: [String: Int],
        setAsideAfter: Int,
        ledger: UploadLedger?
    ) -> SessionStanding {
        // Ahead of everything else, including `stuck`.  A session being written
        // to cannot be deleted whatever else is true of it, and deciding that
        // first means no later branch has to remember to re-check.
        if live.contains(id) { return .recording }
        if let reason = stuck[id] { return .needsDecision(reason: reason) }
        guard let ledger else {
            let count = failures[id] ?? 0
            return .waiting(failures: count, setAside: count >= setAsideAfter)
        }
        if ledger.acknowledged { return .delivered }
        // `residentBytes` counts handed-off chunks as well as confirmed ones,
        // for the same reason the cap does: a chunk in flight may already be
        // occupying the user's iCloud, and the direction that spends storage is
        // the one to assume.
        let resident = ledger.residentBytes
        if resident > 0 { return .uploaded(residentBytes: resident) }
        // A ledger exists but nothing has moved — a seal that got as far as
        // writing its ledger and no further.  That is waiting, not uploaded;
        // reporting it as uploaded would put a session the Mac has never seen a
        // byte of behind the softer of the two delete confirmations.
        let count = failures[id] ?? 0
        return .waiting(failures: count, setAside: count >= setAsideAfter)
    }
}

public extension OrphanedRow {
    /// The one place a record becomes a row, so the "never zero" rule has a
    /// single home rather than being re-decided at each display site.
    init(_ record: UploadQueue.OrphanedUpload) {
        let known = !record.unreadable && record.residentBytes > 0
        self.init(
            sessionID: record.sessionID,
            residentBytes: known ? record.residentBytes : nil,
            lastReason: record.lastReason,
            recourse: record.recourse
        )
    }
}
