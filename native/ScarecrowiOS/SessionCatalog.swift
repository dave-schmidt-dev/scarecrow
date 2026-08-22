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
public struct SessionCatalog: Equatable, Sendable {
    public let entries: [CatalogEntry]
    public let root: SweepResult.RootStatus

    public init(entries: [CatalogEntry], root: SweepResult.RootStatus) {
        self.entries = entries
        self.root = root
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
        root: SweepResult.RootStatus = .listed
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
        return SessionCatalog(entries: entries, root: root)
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
