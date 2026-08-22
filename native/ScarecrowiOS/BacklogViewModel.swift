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
