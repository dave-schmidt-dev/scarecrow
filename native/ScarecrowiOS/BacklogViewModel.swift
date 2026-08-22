import Foundation
import SwiftUI
#if canImport(UIKit)
import UIKit
#endif

/// What the backlog screen reads and acts through.
///
/// A protocol rather than `UploadQueue` directly so the screen's decisions can
/// be tested without a transport — which matters more than usual here, because
/// the transport does not exist yet and the phone this is for is precisely one
/// that has never transferred anything.
public protocol SessionCatalogSource: Sendable {
    func catalog(protectedDataAvailable: Bool, interrupted: Set<String>) async -> SessionCatalog
    func delete(
        sessionID: String,
        protectedDataAvailable: Bool,
        confirmingLossOfOnlyCopy: Bool
    ) async -> DeletionOutcome
}

extension UploadQueue: SessionCatalogSource {}

/// An uploader for a phone that has no way to upload yet.
///
/// T8's normal state is a queue rather than a transfer, and a phone with no
/// CloudKit entitlement is that state taken to its limit: everything is waiting,
/// forever, which is exactly the phone that fills up and exactly the phone that
/// needs this screen. Named for what it is so that nothing reads it as a
/// transport that happened to fail.
public struct NoTransportConfigured: SessionUploading {
    /// Carried rather than fixed, because "not set up yet" and "set up but this
    /// phone could not give itself a stable identity" are different facts and
    /// the second one is not fixed by the user finishing setup.  A single
    /// message would send them to the wrong screen.
    private let reason: String

    public init(reason: String = "iCloud transfer is not set up on this phone yet.") {
        self.reason = reason
    }

    public func upload(session: URL) async -> UploadOutcome {
        .paused(.transportUnavailable(reason))
    }

    /// `.nothingToRelease`, which is the literal truth: with no transport
    /// nothing was ever uploaded, so there is nothing up there to let go of.
    /// Deliberately not `.failed` — that would record an orphan entry for
    /// chunks that do not exist and leave the phone retrying a release forever
    /// against an account it has never contacted.
    public func release(sessionID: String) async -> ReleaseOutcome { .nothingToRelease }
}

// MARK: - The relay

/// T13.2's third state, spelled out.
///
/// `Int?` was the obvious type and it is the wrong one, because the surface has
/// three cases and an optional carries two.  "Nothing is transferring" and "a
/// transfer is running on a metered path and we could not work out what it will
/// cost" are both `nil`, and they want opposite things on screen: silence, and
/// a warning.  Collapsing them here would put the same bug at the last hop that
/// `residentBytes`, `Recourse` and `RootStatus` each had to be widened to
/// avoid.
public enum MeteredQuote: Equatable, Sendable {
    /// Not on a metered path, or nothing in flight.  Show nothing.
    case nothingToQuote
    /// On a metered path, and the ask that would have priced it did not answer.
    /// T13.2 forbids substituting the total and forbids showing zero, so this
    /// case exists to be shown as neither.
    case notYetKnown
    case bytes(Int)
}

public extension MeteredQuote {
    /// The disclosure, or nil when there is nothing to disclose.
    ///
    /// Here rather than in the view so the view has one branch — `if let` — and
    /// therefore no way to drop the third case.  A view written as
    /// `if case let .bytes(n) = quote` would compile, read fine, and silently
    /// reintroduce at the last hop the exact two-state collapse this enum was
    /// widened to avoid.  `.notYetKnown` returning a sentence instead of nil is
    /// the whole difference between `MeteredQuote` and `Int?`.
    var sentence: String? {
        switch self {
        case .nothingToQuote:
            return nil
        case .notYetKnown:
            return "This transfer is on mobile data, and how much is left to send "
                + "could not be worked out yet."
        case let .bytes(remaining):
            return "About \(BacklogViewModel.describe(bytes: Int64(remaining))) "
                + "left to send over mobile data."
        }
    }
}

/// Everything the transfer side has said, reduced to what a screen shows.
public struct TransferSnapshot: Equatable, Sendable {
    /// INV-1's line: what is happening right now, or nil when nothing is.
    public var line: String?
    public var quote: MeteredQuote = .nothingToQuote
    /// INV-6.  Metered bytes actually spent so far, cumulative, nil before any
    /// are.  Deliberately not `0` at rest: "spent nothing yet" and "not on a
    /// metered path" are the same sentence to a reader and different facts.
    public var meteredBytes: Int?
    /// A counter rather than an event, because the fact it stands for lives on
    /// disk.  An orphan record, a set-aside, a stuck session — each is already
    /// durable before the notice fires, so what the screen needs is not the
    /// notice but a nudge to go and re-read.  A counter coalesces: ten changes
    /// while the screen was away cost one re-read, and none of them is lost.
    public var catalogChanges: Int = 0

    public init() {}
}

public extension TransferSnapshot {
    /// INV-6's running total, or nil.  Never "0 bytes used", which reads as a
    /// measurement of a metered transfer rather than the absence of one.
    var spentLine: String? {
        guard let meteredBytes else { return nil }
        return "\(BacklogViewModel.describe(bytes: Int64(meteredBytes))) used on mobile data."
    }
}

/// The one place a status callback from a background actor becomes something a
/// `@MainActor` screen can read.
///
/// **Not an `AsyncStream`, and the reason is SwiftUI.** A stream is the
/// idiomatic bridge, but `.task {}` cancels its body when the view disappears
/// and runs it again when the view comes back — and an `AsyncStream` that has
/// been iterated and cancelled does not hand out a second working iterator.
/// The screen would come back silent, with nothing anywhere saying it had, which
/// is the failure this codebase keeps finding in other shapes.  A snapshot the
/// consumer re-reads has no iteration to lose and can be observed any number of
/// times.
///
/// It also removes an ordering hazard for free: unstructured `Task`s hopping to
/// the main actor have no guaranteed order between them, so two deliveries could
/// land swapped and leave a stale line on screen.  Events are folded into the
/// snapshot here, in the order the producer emitted them, under the lock — the
/// consumer only ever reads the latest, so a swapped delivery reads the same
/// answer twice instead of going backwards.
public final class TransferActivity: @unchecked Sendable {
    private let lock = NSLock()
    private var state = TransferSnapshot()
    private var observer: (@Sendable () -> Void)?

    public init() {}

    public var snapshot: TransferSnapshot {
        lock.lock()
        defer { lock.unlock() }
        return state
    }

    /// A single slot, not a list.  Registering twice replaces rather than
    /// accumulates, so a view that appears, disappears and appears again does
    /// not end up with two observers or with none.
    public func onChange(_ observer: (@Sendable () -> Void)?) {
        lock.lock()
        self.observer = observer
        lock.unlock()
    }

    public func record(_ event: UploadProgress) { fold { $0.apply(event) } }

    public func record(_ notice: BacklogNotice) { fold { $0.apply(notice) } }

    private func fold(_ change: (inout TransferSnapshot) -> Void) {
        lock.lock()
        let before = state
        change(&state)
        let moved = state != before
        let observer = self.observer
        lock.unlock()
        // Called outside the lock: the observer hops to the main actor, and a
        // callout under a lock is how that becomes a deadlock the first time
        // somebody makes the hop synchronous.
        if moved { observer?() }
    }
}

extension TransferSnapshot {
    mutating func apply(_ event: UploadProgress) {
        switch event {
        case let .sealing(progress):
            line = TransferSnapshot.describe(progress)
        case .uploadingManifest:
            line = "Sending the session details."
        case let .uploadingChunk(n, total, _):
            line = "Sending part \(n + 1) of \(total)."
        case let .resumedWithoutReupload(chunk, _):
            line = "Part \(chunk + 1) was already in iCloud."
        case .resealed:
            line = "Prepared this session again."
        case .waitingForAcknowledgment:
            line = "Waiting for the Mac to confirm it arrived."
        case let .cellularBytes(total):
            // Deliberately leaves `line` alone.  This is an accruing total, not
            // a step, and letting it write the line would erase whatever the
            // transfer is actually doing every time a chunk lands.
            meteredBytes = total
        case let .projectedRemainingBytes(bytes, _):
            quote = bytes.map(MeteredQuote.bytes) ?? .notYetKnown
        case let .paused(pause):
            line = pause.sentence
        case let .acknowledged(sessionID):
            line = "\(sessionID) is on the Mac."
            // Nothing further will be spent on this one, so the estimate stops
            // being a disclosure and starts being a stale number.
            quote = .nothingToQuote
        }
    }

    mutating func apply(_ notice: BacklogNotice) {
        switch notice {
        case let .pending(sessions, _, _) where sessions > 0:
            line = "\(sessions) waiting to transfer."
        case .pending:
            line = nil
        case .setAside, .needsDecision, .retryingSetAside,
             .orphanedInCloud, .releasedOrphan:
            // Each of these has already been written to disk by the time it is
            // announced, so the screen re-reads rather than being told.
            catalogChanges += 1
        case let .stopped(pause):
            line = pause.sentence
        case .cancelled:
            line = nil
        }
    }

    private static func describe(_ progress: ArchiveProgress) -> String {
        switch progress {
        case let .sealing(hashed, total) where total > 0:
            return "Preparing to send (\(min(100, hashed * 100 / total))%)."
        case .sealing:
            return "Preparing to send."
        case let .materialising(chunk, total):
            return "Preparing part \(chunk + 1) of \(total)."
        }
    }
}

/// The backlog screen's state and its two actions.
///
/// Every consequence shown here comes back from `delete` rather than being
/// re-derived from the standing. The screen asks to delete, is told the
/// consequence, and shows that sentence — so the confirmation text and the rule
/// it describes cannot drift apart, which they would the moment two places both
/// knew which standings were destructive.
@MainActor
public final class BacklogViewModel: ObservableObject {
    @Published public private(set) var entries: [CatalogEntry] = []
    /// T13.1.  Sessions that are gone from this phone and whose chunks iCloud
    /// may still hold.  A separate list because they are not sessions on this
    /// device: nothing here can be played, deleted or retried by hand.
    @Published public private(set) var orphaned: [OrphanedRow] = []
    /// Set when the phone could not be read.  Separate from `entries` being
    /// empty, which is what a clear phone looks like.
    @Published public private(set) var condition: String?
    @Published public private(set) var notice: String?
    /// What the transfer side is doing, as of the last thing it said.
    /// Empty at rest: a phone that is not transferring shows no line rather
    /// than a line saying it is not transferring.
    @Published public private(set) var transfer = TransferSnapshot()
    /// The session whose destructive consequence is on screen awaiting an
    /// answer, and the sentence to show with it.
    @Published public var confirming: PendingDeletion?

    public struct PendingDeletion: Identifiable, Equatable {
        public let sessionID: String
        public let consequence: String
        public var id: String { sessionID }
    }

    /// Optional, and there is no substitute for it.
    ///
    /// The app used to build this with `(try? RecordingsLocation.root()) ?? tmp`.
    /// That is the collapse `RootStatus` exists to prevent, arriving from the
    /// far side: substituting a path that *works* means the listing succeeds,
    /// `.listed` is returned, and the screen says "Nothing is waiting" about a
    /// phone whose container could not be opened. Nothing failed, so nothing
    /// reported. And `root()` fails on a full disk — so the phone that most
    /// needs this screen is the one it would lie to.
    private let source: (any SessionCatalogSource)?
    private let protectedDataReader: @MainActor () -> Bool
    private var seenCatalogChanges = 0
    /// Remembered so a re-read the screen did not ask for carries the same
    /// question the screen last asked.  `interrupted` decides which sessions
    /// are badged as having ended without closing, and a refresh that arrived
    /// without it would take every one of those badges off — a fact dropped by
    /// a code path whose job was to keep the screen current.
    private var lastInterrupted: Set<String> = []

    public init(
        source: (any SessionCatalogSource)?,
        protectedDataReader: @escaping @MainActor () -> Bool = {
            #if canImport(UIKit)
            UIApplication.shared.isProtectedDataAvailable
            #else
            true
            #endif
        }
    ) {
        self.source = source
        self.protectedDataReader = protectedDataReader
    }

    public func refresh(interrupted: Set<String> = []) async {
        lastInterrupted = interrupted
        guard let source else {
            // Entries are left exactly as they are, for the same reason an
            // unreadable root leaves them: this is a phone that could not be
            // checked, not a phone with nothing on it.
            condition = "Could not open the recordings folder on this phone, so what "
                + "is stored here cannot be listed."
            return
        }
        let available = protectedDataReader()
        let catalogued = await source.catalog(
            protectedDataAvailable: available, interrupted: interrupted
        )
        switch catalogued.root {
        case .listed:
            entries = catalogued.entries
            orphaned = catalogued.orphaned
            condition = nil
        case .deferredUntilUnlock:
            // The list is *not* replaced.  A sweep that could not look found
            // nothing, and writing that over what is on screen would take every
            // session off it and put a one-line condition in their place — the
            // same silent drop the sweep's own merge had to be fixed for, one
            // screen up.  What is shown is stale rather than absent, and the
            // condition says so.
            condition = "Waiting for this phone to be unlocked before checking what is stored."
        case let .unreadable(reason):
            condition = "Could not check what is stored on this phone (\(reason))."
        }
    }

    /// Starts reading what the transfer side is saying.
    ///
    /// Safe to call more than once — SwiftUI runs `.task {}` again every time a
    /// view comes back, and `onChange` holds one slot, so a second call replaces
    /// the first instead of doubling or splitting the delivery.
    ///
    /// The hop is a fresh `Task` per change rather than a long-lived loop, so
    /// there is nothing here to cancel and nothing that can be left cancelled.
    /// Order between those tasks is not guaranteed and does not need to be:
    /// each one re-reads the whole snapshot, so a pair that lands swapped reads
    /// the same latest answer twice rather than stepping backwards.
    public func observe(_ activity: TransferActivity) {
        activity.onChange { [weak self] in
            Task { @MainActor in await self?.absorb(activity) }
        }
    }

    /// Re-reads the snapshot, and re-reads the phone if anything durable moved.
    func absorb(_ activity: TransferActivity) async {
        let snapshot = activity.snapshot
        transfer = snapshot
        // Compared rather than reset to zero, because several changes can arrive
        // between two hops and the screen only needs to look once.  The counter
        // is the queue's, so it also survives this view model being replaced.
        guard snapshot.catalogChanges != seenCatalogChanges else { return }
        seenCatalogChanges = snapshot.catalogChanges
        await refresh(interrupted: lastInterrupted)
    }

    /// Asks. The queue decides whether that is enough.
    public func requestDelete(_ entry: CatalogEntry, interrupted: Set<String> = []) async {
        guard let source else { return unavailable() }
        let available = protectedDataReader()
        let outcome = await source.delete(
            sessionID: entry.sessionID,
            protectedDataAvailable: available,
            confirmingLossOfOnlyCopy: false
        )
        await apply(outcome, for: entry.sessionID, interrupted: interrupted)
    }

    public func confirmDelete(interrupted: Set<String> = []) async {
        guard let pending = confirming else { return }
        confirming = nil
        guard let source else { return unavailable() }
        let available = protectedDataReader()
        let outcome = await source.delete(
            sessionID: pending.sessionID,
            protectedDataAvailable: available,
            confirmingLossOfOnlyCopy: true
        )
        await apply(outcome, for: pending.sessionID, interrupted: interrupted)
    }

    /// A button that cannot do anything says so.  Silence here would be a delete
    /// that looks like it worked.
    private func unavailable() {
        notice = "Could not open the recordings folder on this phone, so nothing was deleted."
    }

    public func cancelDelete() {
        confirming = nil
        // Deliberately no notice.  Cancelling is the user changing their mind,
        // not an outcome, and a phone that announces "nothing was deleted" every
        // time somebody backs out teaches them to dismiss the notices that mean
        // something.
    }

    private func apply(
        _ outcome: DeletionOutcome, for sessionID: String, interrupted: Set<String>
    ) async {
        switch outcome {
        case let .needsConfirmation(why):
            confirming = PendingDeletion(sessionID: sessionID, consequence: why)
        case let .deleted(id, bytes):
            notice = "Deleted \(id). \(BacklogViewModel.describe(bytes: bytes)) freed."
            await refresh(interrupted: interrupted)
        case let .refused(why), let .failed(why):
            // Both say what happened and both leave the session on screen.  A
            // refusal the user cannot see is a button that does nothing.
            notice = why
            await refresh(interrupted: interrupted)
        }
    }

    nonisolated static func describe(bytes: Int64) -> String {
        let formatter = ByteCountFormatter()
        formatter.allowedUnits = [.useMB, .useGB]
        formatter.countStyle = .file
        return formatter.string(fromByteCount: bytes)
    }
}

public extension CatalogEntry {
    /// One line, in the terms the person holding the phone would use.
    var summaryLine: String {
        switch standing {
        case .recording:
            return "Recording now"
        case let .waiting(failures, setAside) where setAside:
            return "Waiting — \(failures) attempts failed, retried behind the others"
        case let .waiting(failures, _) where failures > 0:
            return "Waiting — \(failures) attempts failed"
        case .waiting:
            return "Waiting to transfer"
        case let .uploaded(bytes):
            return "Uploaded (\(BacklogViewModel.describe(bytes: Int64(bytes)))) — waiting for the Mac"
        case .delivered:
            return "On the Mac — safe to delete"
        case let .needsDecision(reason):
            return "Cannot transfer: \(reason)"
        }
    }

    var isDeletable: Bool {
        if case .refused = consequence { return false }
        return true
    }
}
