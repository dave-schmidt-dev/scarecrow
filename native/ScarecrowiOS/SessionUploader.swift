import CryptoKit
import Foundation

/// The phone's half of T0–T7, with CloudKit behind a seam.
///
/// Everything here is decisions: what may be written down and when, what is
/// safe to delete, what a silence means.  None of it is CloudKit, and that is
/// deliberate — no CloudKit operation can be executed in a simulator, so a
/// coordinator that talked to `CKDatabase` directly would be a coordinator
/// whose logic is unprovable until it runs on a device against a real account.
/// The adapter that does talk to CloudKit holds no branches — but that is a
/// property of `CloudKitClassification`, not a happy accident.  One error
/// domain fans out to four destinations here, and every one of those judgements
/// lives in that file precisely so it can be constructed and asserted on in a
/// simulator.  What is left in the adapter is calls.

// MARK: - What a transport has to be able to answer

/// Whether a record is there.  Three-valued because "the query failed" is not
/// "the record is absent", and treating it as absence re-uploads 45 MiB in the
/// good case and, in a design that deleted on absence, destroys a chunk in the
/// bad one.
public enum RecordLookup: Equatable, Sendable {
    case present
    case absent
    case unavailable(String)
}

/// T5's acknowledgment, with the same split.  `notYet` is a fact about the Mac;
/// `unavailable` is a fact about the network, and only the first one is
/// evidence about the transfer.
public enum AcknowledgmentLookup: Equatable, Sendable {
    case acknowledged(manifestDigest: String)
    case notYet
    case unavailable(String)
}

public enum TransportRefusal: Error, Equatable, Sendable {
    /// T7.  Not a transient — no backoff clears it, only the user can.
    case quotaExceeded
    /// The records this operation addressed are not there.
    ///
    /// Distinct from `failed` because only this one is *finished*: a delete
    /// that found nothing has achieved what it was for, and a delete that could
    /// not reach iCloud has not.  Folding them together is what left
    /// `ReleaseOutcome.nothingToRelease` unreachable from a real transport, and
    /// an unreachable case is a rule nobody is enforcing.
    case notFound
    case unavailable(String)
    /// Nobody is signed in to iCloud on this phone.
    ///
    /// Split out of `unavailable` because the two axes disagree here and only
    /// here.  On the *retry* axis this is `unavailable`: signing in resolves it,
    /// so the classifier calls it `.retry` and the uploader must keep the
    /// session rather than abandon a recording over a signed-out account.  On
    /// the *recourse* axis it is the opposite of `unavailable`: waiting will
    /// never clear it, and the only thing that will is an action the app cannot
    /// take.  T13.1 needs the second axis to decide whether a row asks the user
    /// for help, and folding this back into `unavailable` would make every such
    /// row silent about the one thing the user could actually fix.
    case notSignedIn
    case failed(String)
}

/// Who, if anyone, can clear a refusal.
///
/// Deliberately not derived from `CloudKitDisposition`, which answers a
/// different question: `notAuthenticated` is `.retry` there — correctly, the
/// app should keep the session — while being squarely the user's to fix.  And
/// `badContainer`/`missingEntitlement` are `.permanent` there while being
/// nobody's to fix from the phone.  A row that asked the user to resolve a
/// build problem, and a row that stayed silent about a sign-in, would both be
/// wrong in the way T13.1 names.
///
/// Carries no sentence.  The reason travels alongside in `ReleaseRefusal`, and
/// a second string here would be a second copy of it, free to drift.
public enum Recourse: String, Codable, Equatable, Sendable {
    /// The app will keep trying and waiting is the whole of the answer.  A row
    /// MUST NOT ask for help here: it is asking for an action it will take
    /// itself.
    case waiting
    /// Only the person holding the phone can clear this — signed out, or
    /// storage full under T7.  A row MUST ask.
    case user
    /// Waiting cannot help and neither can they.  A row says so and asks for
    /// nothing, which is not the same as staying silent.
    case neither
}

public extension TransportRefusal {
    /// `nil` for `notFound`, which is an answer rather than a refusal and has
    /// no recourse to offer.  Optional rather than a fifth `Recourse` case, so
    /// that "this was not a failure" cannot be mistaken at a call site for
    /// "this failed and nobody can help".
    var recourse: Recourse? {
        switch self {
        case .notFound: return nil
        case .quotaExceeded, .notSignedIn: return .user
        case .unavailable: return .waiting
        case .failed: return .neither
        }
    }
}

/// Why a refusal's own sentence has to survive `localizedDescription`.
///
/// `TransportRefusal` is a Swift enum conforming to `Error`, so without this it
/// bridges to an `NSError` whose description is "The operation couldn't be
/// completed. (Scarecrow.TransportRefusal error 3.)" -- and every `catch` that
/// reaches for `localizedDescription` gets that instead of the string the case
/// is carrying.  `UploadQueue.OrphanedUpload.lastReason` is documented as "the
/// last thing iCloud said ... so a user asking why their storage has not come
/// back gets the reason rather than a count", and it was getting the count.
///
/// Fixed here rather than at the one call site, because the call site is not
/// the property that was wrong: a payload that only survives when somebody
/// remembers to unwrap it is a payload that will stop surviving.
extension TransportRefusal: LocalizedError {
    public var errorDescription: String? {
        switch self {
        case .quotaExceeded:
            return "iCloud storage is full."
        case .notFound:
            return "iCloud holds nothing under this session."
        case let .unavailable(why):
            return why
        case .notSignedIn:
            return "This phone is not signed in to iCloud."
        case let .failed(why):
            return why
        }
    }
}

/// The record names both sides derive rather than discover.
///
/// Server-generated ids would make a hand-off unreconcilable: after an app
/// exit the phone has to ask "is chunk 7 already there", and it can only ask
/// cheaply if it can name the record without having kept anything.  Derived
/// names also make a blind re-upload an overwrite rather than a second copy
/// billed against the user's quota (T7).
public enum UploadNaming {
    public static func manifestRecordName(sessionID: String) -> String { "manifest-\(sessionID)" }

    /// The manifest digest is in the name, not only in a field (T9).  The name
    /// is derived from the session; the *contents* are determined by the
    /// session and the seal, and those coincide only while the sealer is fixed.
    /// A backlog session can be days old — long enough to straddle an app
    /// update that changes the manifest — and under a session-only name the new
    /// build would overwrite chunk 7 with different bytes under the name the
    /// old manifest still points at.  Deterministic reseal means same digest,
    /// same name, so this costs nothing in the normal case: names diverge only
    /// when bytes do.
    public static func chunkRecordName(sessionID: String, manifestDigest: String, n: Int) -> String {
        "chunk-\(sessionID)-\(manifestDigest.prefix(16))-\(n)"
    }

    /// The acknowledgment deliberately is *not* digest-qualified.  The question
    /// it answers is "has any seal of this session been ingested" — if the Mac
    /// ingested seal A and the phone has since resealed to B, the recording is
    /// delivered and the phone must stop rather than re-send.
    public static func ackRecordName(sessionID: String) -> String { "ack-\(sessionID)" }
}

public protocol ChunkTransport: Sendable {
    /// - Parameter onPersisted: called when CloudKit has begun storing callbacks
    ///   for the operation, and never after it completes.  This is the *only*
    ///   moment at which the phone may write down that an upload exists (T0.1);
    ///   before it, the true statement is "an upload may or may not exist".
    func saveManifest(
        _ manifest: SessionManifest,
        json: Data,
        onPersisted: @escaping @Sendable (String) -> Void
    ) async throws

    func saveChunk(
        _ n: Int,
        at url: URL,
        sessionID: String,
        manifestDigest: String,
        onPersisted: @escaping @Sendable (String) -> Void
    ) async throws

    func chunkExists(_ n: Int, sessionID: String, manifestDigest: String) async -> RecordLookup
    func acknowledgment(sessionID: String) async -> AcknowledgmentLookup

    /// T5: only after the Mac's positive record, and never to reclaim quota
    /// mid-transfer.
    func deleteUploaded(sessionID: String) async throws
}

// MARK: - What the phone writes down

/// Three-valued for the reason everything in this repo is three-valued: a
/// hand-off whose completion the app never saw is neither "not started" nor
/// "done", and the process not existing is how that state is represented.
public enum RecordProgress: Equatable, Sendable, Codable {
    case notStarted
    case handedOff(operationID: String)
    case confirmed
}

/// Persisted next to the staged chunks, not inside the session's staging
/// directory — that directory is pruned the moment it holds no chunks, so it
/// cannot be resume state.  The ledger is the only source.
public struct UploadLedger: Equatable, Sendable, Codable {
    public var sessionID: String
    /// SHA-256 of the manifest JSON.  Identifies *which seal* this ledger is
    /// about: a session resealed after its bytes changed is a different upload,
    /// and reusing the old chunk states would confirm chunks that no longer
    /// describe anything.
    public var manifestDigest: String
    public var chunkBytes: Int
    public var totalBytes: Int
    public var manifest: RecordProgress
    public var chunks: [RecordProgress]
    public var acknowledged: Bool

    /// Hand-written for the same reason `OrphanedUpload`'s is: Swift's
    /// synthesized `init(from:)` throws `keyNotFound` on a missing key even
    /// when the property carries a default, so a build that adds a field
    /// retroactively makes every ledger on the device undecodable.
    ///
    /// Which fields may default is not a matter of taste, and the split is the
    /// point.  `manifest` and `acknowledged` default because their fallbacks
    /// err toward doing the work again -- re-uploading a manifest costs a few
    /// hundred bytes, and "not acknowledged" is what stops anything from being
    /// deleted.  Nothing else may: `chunkBytes`, `totalBytes` and `chunks` are
    /// what `residentBytes` is computed from, and a default of zero would not
    /// fail, it would quietly report a session as occupying nothing and let the
    /// resident cap spend past a user's iCloud.  A future field belongs in the
    /// first group only if its absence is safe in that sense.
    public init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        sessionID = try values.decode(String.self, forKey: .sessionID)
        manifestDigest = try values.decode(String.self, forKey: .manifestDigest)
        chunkBytes = try values.decode(Int.self, forKey: .chunkBytes)
        totalBytes = try values.decode(Int.self, forKey: .totalBytes)
        chunks = try values.decode([RecordProgress].self, forKey: .chunks)
        manifest = try values.decodeIfPresent(RecordProgress.self, forKey: .manifest) ?? .notStarted
        acknowledged = try values.decodeIfPresent(Bool.self, forKey: .acknowledged) ?? false
    }

    init(manifest: SessionManifest, digest: String) {
        self.sessionID = manifest.sessionID
        self.manifestDigest = digest
        self.chunkBytes = manifest.chunkBytes
        self.totalBytes = manifest.totalBytes
        self.manifest = .notStarted
        self.chunks = Array(repeating: .notStarted, count: manifest.chunkCount)
        self.acknowledged = false
    }

    func size(ofChunk n: Int) -> Int {
        let start = n * chunkBytes
        return min(chunkBytes, max(0, totalBytes - start))
    }

    /// Bytes this session may be occupying in the user's iCloud right now.
    ///
    /// A handed-off chunk counts.  It may or may not have landed, and a cap
    /// whose job is to protect somebody else's storage has to assume the
    /// direction that spends it.
    public var residentBytes: Int {
        chunks.indices.reduce(0) { total, n in
            chunks[n] == .notStarted ? total : total + size(ofChunk: n)
        }
    }
}

// MARK: - What the user is told

public enum UploadPause: Equatable, Sendable {
    /// T7.  The transfer is paused, the recording is safe on the phone, and
    /// iCloud storage needs the user's attention.
    case quotaExceeded
    /// Holding sessions locally rather than pushing further into the pool that
    /// also holds their backups and photos.  Local storage is ours to fill.
    case residentCapReached(bytes: Int, cap: Int)
    case transportUnavailable(String)
    /// Distinct from `transportUnavailable` on the recourse axis: the network
    /// coming back does not fix a signed-out account, and a queue reporting
    /// "waiting for a connection" about one teaches the user to wait for
    /// something that will never arrive.
    case notSignedIn
    /// The Mac acknowledged a *different* seal of this session id.  Nothing is
    /// deleted and nothing is presumed; a collision is surfaced, not resolved.
    case acknowledgmentMismatch(theirs: String, ours: String)
    /// T10.  The device is locked and the session's files are protected.  It
    /// resolves itself the moment the user unlocks, and it applies to every
    /// session equally, so it is a pause rather than anything's failure.
    case deviceLocked
}

/// The words for a pause, kept beside the cases rather than at the screen.
///
/// Every one of these is a sentence a person reads and then decides something
/// from, and the decisions differ: `quotaExceeded` sends them to iCloud
/// settings, `deviceLocked` asks them to do nothing at all.  Written once
/// because a second copy at a second surface is how two screens end up telling
/// the same person to take two different actions about one fact.
public extension UploadPause {
    var sentence: String {
        switch self {
        case .quotaExceeded:
            return "iCloud storage is full, so transfers are paused. "
                + "The recordings are safe on this phone."
        case let .residentCapReached(bytes, cap):
            return "This phone is holding \(BacklogViewModel.describe(bytes: Int64(bytes))) "
                + "of recordings, which is the limit of "
                + "\(BacklogViewModel.describe(bytes: Int64(cap))). "
                + "Transfers resume as sessions reach the Mac."
        case let .transportUnavailable(why):
            return why
        case .notSignedIn:
            return "This phone is not signed in to iCloud, so transfers are paused."
        case .acknowledgmentMismatch:
            return "The Mac confirmed a different copy of this session, so nothing was deleted."
        case .deviceLocked:
            return "Waiting for this phone to be unlocked before transferring."
        }
    }
}

/// What came of asking iCloud to let go of a session's chunks.
///
/// Three cases and not a `Bool`, because the two failures need opposite
/// follow-up: nothing there is finished, and could-not-reach is a retry. A
/// `Bool` would have made a permanently-unreleasable session retry forever with
/// no terminal state, which is the shape of a queue that never drains.
public enum ReleaseOutcome: Equatable, Sendable {
    case released
    /// iCloud holds nothing under this session id.  Terminal: whatever record
    /// was tracking it can go.
    case nothingToRelease
    case failed(ReleaseRefusal)
}

/// Why a release did not happen, and whose problem that is.
///
/// The reason alone was not enough.  `OrphanedUpload.lastReason` is a sentence,
/// and deciding from a sentence whether the user can act would mean matching on
/// its wording — which stops matching the day somebody rewords it, silently and
/// with every test still green.  The recourse is carried as a value for the
/// same reason `batchRequestFailed` is filtered by code and not by its message.
public struct ReleaseRefusal: Equatable, Sendable {
    public let reason: String
    public let recourse: Recourse

    public init(reason: String, recourse: Recourse) {
        self.reason = reason
        self.recourse = recourse
    }
}

public enum UploadProgress: Equatable, Sendable {
    case sealing(ArchiveProgress)
    case uploadingManifest(sessionID: String)
    case uploadingChunk(n: Int, of: Int, sessionID: String)
    case resumedWithoutReupload(chunk: Int, sessionID: String)
    case resealed(sessionID: String)
    case waitingForAcknowledgment(sessionID: String)
    /// INV-6.  Consenting to cellular upload is not consenting to an unbounded
    /// number of gigabytes, so the volume is reported as it accrues rather than
    /// discovered on a bill.
    case cellularBytes(Int)
    /// T13.2.  What this transfer is about to cost on a metered path, before it
    /// costs it.  After the fact is not a disclosure; it is a receipt for a
    /// decision the user was never offered.
    ///
    /// *Remaining*, never total: T0.1 and T2 make resume normal, so a total
    /// overstates the cost every time a resume succeeds.
    ///
    /// Optional, and the nil is the point.  The remaining set is known only
    /// after asking which chunks are already up there, and that ask is exactly
    /// the fragile step T9.3 exists for.  When it fails the surface says the
    /// cost is not yet known -- it must not substitute the total and must not
    /// show zero, both of which are numbers the user would act on.
    case projectedRemainingBytes(Int?, sessionID: String)
    case paused(UploadPause)
    case acknowledged(sessionID: String)
}

public enum UploadOutcome: Equatable, Sendable {
    case notEligible(ArchiveRefusal)
    /// Every chunk is confirmed and the Mac has not spoken yet.  Not success:
    /// T5 says nothing is released until the acknowledgment, and there is no
    /// time-based fallback that turns this into success later.
    case uploaded(sessionID: String)
    case acknowledged(sessionID: String)
    case paused(UploadPause)
    /// T10's one genuinely stuck case: the session cannot be sealed and never
    /// will be.  It is not retried, not deleted, and not counted against
    /// anything — a session that cannot succeed must not spend the budget of
    /// the ones that can.  Both resolutions are the user's.
    case stuck(sessionID: String, reason: String)
    case failed(String)
    case cancelled
}

// MARK: - The coordinator

/// The queue depends on this rather than on the actor, so a test can hand it
/// outcomes the real uploader can only produce against conditions a simulator
/// cannot create — a locked device, a session with nothing readable in it.
public protocol SessionUploading: Sendable {
    func upload(session: URL) async -> UploadOutcome

    /// Give back whatever this session is still occupying in the user's iCloud,
    /// without touching the local recording.
    ///
    /// Needed because a user deleting a session that has uploaded but not been
    /// acknowledged would otherwise strand its chunks: nothing local is left to
    /// seal, so no later drain would ever reach the acknowledgment that tidies
    /// them, and they would sit in somebody's storage with no record on the
    /// phone that they are there.
    ///
    /// Deliberately not defaulted in an extension: a conformer that has not
    /// thought about this should fail to compile rather than inherit a
    /// "released" that means "we did not check".
    func release(sessionID: String) async -> ReleaseOutcome
}

public actor SessionUploader: SessionUploading {
    /// No number for this exists in T7, so this is an assumption, stated: two
    /// gibibytes is a handful of sessions' worth of backlog — enough that a Mac
    /// away for a weekend keeps flowing, small enough that a Mac gone for a
    /// month cannot quietly consume an iCloud tier.  A parameter, like
    /// `chunkBytes`, because the right number is a device-and-account question.
    public static let defaultResidentByteCap = 2 * 1024 * 1024 * 1024

    private let transport: ChunkTransport
    private let staging: URL
    private let residentByteCap: Int
    private let isExpensivePath: @Sendable () -> Bool
    private let protectedDataAvailable: @Sendable () -> Bool
    private let onStatus: @Sendable (UploadProgress) -> Void
    private var cellularBytesSent = 0

    /// - Parameter isExpensivePath: no default.  A default of `false` would be
    ///   a lie on a phone, and the property that decides whether a background
    ///   daemon spends metered data is assigned at the construction site for
    ///   the same reason `allowsCellularAccess` is.
    public init(
        transport: ChunkTransport,
        staging: URL,
        residentByteCap: Int = SessionUploader.defaultResidentByteCap,
        isExpensivePath: @escaping @Sendable () -> Bool,
        protectedDataAvailable: @escaping @Sendable () -> Bool,
        onStatus: @escaping @Sendable (UploadProgress) -> Void
    ) {
        self.transport = transport
        self.staging = staging
        self.residentByteCap = residentByteCap
        self.isExpensivePath = isExpensivePath
        self.protectedDataAvailable = protectedDataAvailable
        self.onStatus = onStatus
    }

    /// Seals `session` if it is eligible and moves it as far along the transfer
    /// as this run can take it.  Safe to call again on the same session: every
    /// step is either resumed from the ledger or idempotent by record name.
    public func upload(session: URL) async -> UploadOutcome {
        switch SessionArchive.eligibility(of: session, protectedDataAvailable: protectedDataAvailable) {
        case let .failure(refusal):
            // Ahead of the generic arm, and the ordering is the whole point: a
            // locked phone is not a fact about this session, and
            // `notEligible` lands in the queue's `skipped` list, which is a
            // count of sessions that were looked at and passed over.  Every
            // session on the phone would land there, the drain would move on
            // through all of them, and the backlog would report zero pending
            // while nothing had been read at all.
            if case .deviceLocked = refusal {
                onStatus(.paused(.deviceLocked))
                return .paused(.deviceLocked)
            }
            return .notEligible(refusal)
        case .success:
            break
        }

        let manifest: SessionManifest
        let json: Data
        do {
            manifest = try SessionArchive.seal(
                session: session,
                protectedDataAvailable: protectedDataAvailable,
                onProgress: { [onStatus] in onStatus(.sealing($0)) },
                isCancelled: { Task.isCancelled }
            )
            json = try manifest.jsonData()
        } catch ArchiveRefusal.cancelled {
            return .cancelled
        } catch ArchiveRefusal.deviceLocked {
            // Transient and self-resolving, and it says nothing about this
            // session in particular.
            onStatus(.paused(.deviceLocked))
            return .paused(.deviceLocked)
        } catch ArchiveRefusal.sessionUnreadable {
            return .stuck(sessionID: session.lastPathComponent, reason: "unreadable")
        } catch let refusal as ArchiveRefusal {
            return .notEligible(refusal)
        } catch {
            // The manifest could not be written at all, which T10 puts in the
            // same state as a session with nothing readable in it.
            return .stuck(sessionID: session.lastPathComponent, reason: "\(error)")
        }

        let digest = SessionArchive.hex(SHA256.hash(data: json))
        var ledger = loadLedger(sessionID: manifest.sessionID, matching: digest)
            ?? UploadLedger(manifest: manifest, digest: digest)

        switch await transport.acknowledgment(sessionID: manifest.sessionID) {
        case let .acknowledged(theirs) where theirs == digest:
            return await settle(&ledger)
        case let .acknowledged(theirs):
            let pause = UploadPause.acknowledgmentMismatch(theirs: theirs, ours: digest)
            onStatus(.paused(pause))
            return .paused(pause)
        case .notYet, .unavailable:
            // An unreachable Mac is not a fact about the transfer.  Carry on:
            // every save is an overwrite by derived name, so re-running costs
            // bandwidth and never a duplicate.
            break
        }

        if let pause = capExceeded(by: ledger) {
            onStatus(.paused(pause))
            return .paused(pause)
        }

        // T13.2.  Before the first byte, and only on a path that charges for
        // them -- on wifi there is no spend to disclose and the lookups would
        // be a round trip bought for nothing.
        if isExpensivePath() {
            let projected = await projectRemainingBytes(of: manifest, ledger: &ledger)
            onStatus(.projectedRemainingBytes(projected, sessionID: manifest.sessionID))
        }

        do {
            try await sendManifest(manifest, json: json, ledger: &ledger)
            for n in ledger.chunks.indices {
                if Task.isCancelled { return .cancelled }
                try await sendChunk(n, of: manifest, from: session, ledger: &ledger)
            }
        } catch TransportRefusal.quotaExceeded {
            onStatus(.paused(.quotaExceeded))
            return .paused(.quotaExceeded)
        } catch let TransportRefusal.unavailable(reason) {
            onStatus(.paused(.transportUnavailable(reason)))
            return .paused(.transportUnavailable(reason))
        } catch TransportRefusal.notSignedIn {
            // A pause, exactly like `unavailable`: the session stays, nothing is
            // deleted, and the drain resumes when the condition clears.  What
            // differs is only what the user is told, which is the whole reason
            // the case exists.
            onStatus(.paused(.notSignedIn))
            return .paused(.notSignedIn)
        } catch ArchiveRefusal.cancelled {
            return .cancelled
        } catch {
            return .failed("\(error)")
        }

        onStatus(.waitingForAcknowledgment(sessionID: manifest.sessionID))
        switch await transport.acknowledgment(sessionID: manifest.sessionID) {
        case let .acknowledged(theirs) where theirs == digest:
            return await settle(&ledger)
        case let .acknowledged(theirs):
            let pause = UploadPause.acknowledgmentMismatch(theirs: theirs, ours: digest)
            onStatus(.paused(pause))
            return .paused(pause)
        case .notYet, .unavailable:
            return .uploaded(sessionID: manifest.sessionID)
        }
    }

    // MARK: - Steps

    private func sendManifest(
        _ manifest: SessionManifest,
        json: Data,
        ledger: inout UploadLedger
    ) async throws {
        guard ledger.manifest != .confirmed else { return }
        onStatus(.uploadingManifest(sessionID: manifest.sessionID))
        let sessionID = manifest.sessionID
        let staging = staging
        try await transport.saveManifest(manifest, json: json) { [ledger] operationID in
            // Synchronously, inside the callback: the app may not exist by the
            // time the await returns.
            var written = ledger
            written.manifest = .handedOff(operationID: operationID)
            SessionUploader.write(written, sessionID: sessionID, in: staging)
        }
        ledger.manifest = .confirmed
        save(ledger)
    }

    /// Asks whether a handed-off chunk is already up there, and writes the
    /// answer down if it is.
    ///
    /// Shared by the send and by T13.2's projection rather than written twice.
    /// Two copies would be two places that decide what "already there" means,
    /// and they would drift in the direction that matters most: a projection
    /// disagreeing with the send is a quoted cost that is not the cost.
    /// Sharing it also means the projection's lookups are not wasted -- a chunk
    /// it confirms is one `sendChunk` no longer has to ask about.
    private func confirmIfAlreadyPresent(
        _ n: Int, of manifest: SessionManifest, ledger: inout UploadLedger
    ) async -> RecordLookup {
        let lookup = await transport.chunkExists(
            n, sessionID: manifest.sessionID, manifestDigest: ledger.manifestDigest
        )
        if case .present = lookup {
            ledger.chunks[n] = .confirmed
            save(ledger)
            onStatus(.resumedWithoutReupload(chunk: n, sessionID: manifest.sessionID))
        }
        return lookup
    }

    /// T13.2.  Bytes still to send, or nil when that could not be established.
    ///
    /// The nil is reachable and has to be.  A projection derived only from the
    /// ledger's own `confirmed` set would never fail, so the optionality would
    /// be decoration and the clause's "must not substitute the total, must not
    /// show zero" would be satisfied by construction while exercising neither.
    /// So a handed-off chunk is *asked* about, and one unanswerable question
    /// makes the whole figure unknown rather than being quietly counted as
    /// either sent or unsent.
    ///
    /// Not a partial total with a caveat: a number that is wrong by an unknown
    /// amount is worse than no number, because a user acts on the number and
    /// cannot act on the caveat.
    private func projectRemainingBytes(
        of manifest: SessionManifest, ledger: inout UploadLedger
    ) async -> Int? {
        var remaining = 0
        for n in ledger.chunks.indices {
            switch ledger.chunks[n] {
            case .confirmed:
                continue
            case .notStarted:
                remaining += ledger.size(ofChunk: n)
            case .handedOff:
                switch await confirmIfAlreadyPresent(n, of: manifest, ledger: &ledger) {
                case .present: continue
                case .absent: remaining += ledger.size(ofChunk: n)
                case .unavailable: return nil
                }
            }
        }
        return remaining
    }

    private func sendChunk(
        _ n: Int,
        of manifest: SessionManifest,
        from session: URL,
        ledger: inout UploadLedger
    ) async throws {
        switch ledger.chunks[n] {
        case .confirmed:
            return
        case .handedOff:
            // The cheap question the derived record name buys.  `absent` and
            // `unavailable` both re-upload; only `present` skips, so a failed
            // lookup costs bandwidth rather than a missing chunk.
            if case .present = await confirmIfAlreadyPresent(n, of: manifest, ledger: &ledger) {
                return
            }
        case .notStarted:
            break
        }

        onStatus(.uploadingChunk(n: n, of: manifest.chunkCount, sessionID: manifest.sessionID))
        let url = try SessionArchive.materialiseChunk(
            n, of: manifest, from: session, into: staging,
            isCancelled: { Task.isCancelled }
        )
        let sessionID = manifest.sessionID
        let staging = staging
        do {
            try await transport.saveChunk(
                n, at: url, sessionID: sessionID, manifestDigest: ledger.manifestDigest
            ) { [ledger] operationID in
                var written = ledger
                written.chunks[n] = .handedOff(operationID: operationID)
                SessionUploader.write(written, sessionID: sessionID, in: staging)
            }
        } catch {
            // The save failed, so nothing will read the file: discarding it is
            // safe here and only here.  A hand-off that the app exits during
            // leaves the chunk on disk, which is required — CloudKit reads the
            // `fileURL` at a time it chooses, not at hand-off.
            SessionArchive.discardChunk(n, of: manifest, in: staging)
            throw error
        }
        ledger.chunks[n] = .confirmed
        save(ledger)
        SessionArchive.discardChunk(n, of: manifest, in: staging)
        countCellular(ledger.size(ofChunk: n))
    }

    /// The acknowledgment arrived: iCloud's copies of the chunks may go.
    ///
    /// The *session* stays.  T5 releases the uploaded chunks, not the
    /// recording, and nothing here deletes a local recording for any reason —
    /// not after an acknowledgment, not under storage pressure, not to make
    /// room in a quota.
    private func settle(_ ledger: inout UploadLedger) async -> UploadOutcome {
        ledger.acknowledged = true
        save(ledger)
        do {
            try await transport.deleteUploaded(sessionID: ledger.sessionID)
        } catch {
            // The acknowledgment stands regardless: failing to tidy iCloud is
            // not a reason to re-upload, and the ledger already says so.
        }
        onStatus(.acknowledged(sessionID: ledger.sessionID))
        return .acknowledged(sessionID: ledger.sessionID)
    }

    /// T5's release, reachable without a local session.
    ///
    /// `deleteUploaded` is addressed by session id, so it needs nothing from
    /// the recording — which is what makes it usable from a delete.  The ledger
    /// is removed only on success: one that outlived its chunks would keep
    /// counting bytes that no longer exist against the resident cap, and one
    /// removed after a failed release would lose the only record that bytes are
    /// still up there.
    public func release(sessionID: String) async -> ReleaseOutcome {
        do {
            try await transport.deleteUploaded(sessionID: sessionID)
        } catch TransportRefusal.notFound {
            // The one error that is an answer.  Telling "already gone" from
            // "could not reach iCloud" is the transport's job and not this
            // actor's — guessing it from an error's shape here would drop the
            // orphan entry for chunks still occupying somebody's storage, which
            // is the one outcome the entry exists to prevent.
            //
            // The ledger goes with it: there is nothing left for it to track.
            try? FileManager.default.removeItem(
                at: SessionUploader.ledgerURL(sessionID: sessionID, in: staging)
            )
            return .nothingToRelease
        } catch let refusal as TransportRefusal {
            return .failed(ReleaseRefusal(
                reason: refusal.errorDescription ?? "\(refusal)",
                // `notFound` is caught above, so `recourse` is never nil here.
                // `.neither` rather than `.waiting` if it somehow were: claiming
                // the app is still working on it would be the worse guess.
                recourse: refusal.recourse ?? .neither
            ))
        } catch {
            // Not a `TransportRefusal` at all, so nothing classified it and
            // nothing here is entitled to.  `.neither` states that as far as
            // this phone knows nobody can clear it, rather than promising a
            // retry that may never help or asking the user for an action the
            // error has not named.
            return .failed(ReleaseRefusal(
                reason: error.localizedDescription, recourse: .neither
            ))
        }
        try? FileManager.default.removeItem(
            at: SessionUploader.ledgerURL(sessionID: sessionID, in: staging)
        )
        return .released
    }

    private func countCellular(_ bytes: Int) {
        guard isExpensivePath() else { return }
        cellularBytesSent += bytes
        onStatus(.cellularBytes(cellularBytesSent))
    }

    // MARK: - The cap

    /// T7's transient bound.  Counts every *other* unacknowledged session's
    /// resident bytes, plus what this one would add if it ran to completion —
    /// the question is whether starting is safe, so the whole session is
    /// weighed rather than the next chunk.
    private func capExceeded(by ledger: UploadLedger) -> UploadPause? {
        let others = otherLedgers(excluding: ledger.sessionID)
            .filter { !$0.acknowledged }
            .reduce(0) { $0 + $1.residentBytes }
        let prospective = others + ledger.totalBytes
        guard prospective > residentByteCap else { return nil }
        return .residentCapReached(bytes: prospective, cap: residentByteCap)
    }

    // MARK: - Ledger IO

    private static func ledgerURL(sessionID: String, in staging: URL) -> URL {
        staging.appendingPathComponent("\(sessionID).upload.json")
    }

    private static func write(_ ledger: UploadLedger, sessionID: String, in staging: URL) {
        guard let data = try? JSONEncoder().encode(ledger) else { return }
        try? FileManager.default.createDirectory(
            at: staging, withIntermediateDirectories: true,
            attributes: RecordingsLocation.directoryAttributes
        )
        try? data.write(to: ledgerURL(sessionID: sessionID, in: staging), options: .atomic)
    }

    private func save(_ ledger: UploadLedger) {
        SessionUploader.write(ledger, sessionID: ledger.sessionID, in: staging)
    }

    /// Returns the stored ledger only if it describes the seal in hand.  A
    /// digest that has moved means the session's bytes changed, and the old
    /// chunk states describe chunks that no longer exist.
    private func loadLedger(sessionID: String, matching digest: String) -> UploadLedger? {
        let url = SessionUploader.ledgerURL(sessionID: sessionID, in: staging)
        guard let data = try? Data(contentsOf: url),
              let ledger = try? JSONDecoder().decode(UploadLedger.self, from: data)
        else { return nil }
        guard ledger.manifestDigest == digest else {
            onStatus(.resealed(sessionID: sessionID))
            return nil
        }
        return ledger
    }

    /// A ledger this build cannot decode is skipped, and the direction of that
    /// error is worth naming: the cap under-counts, so the phone may start one
    /// more session's upload than the cap intended.  It is not the direction
    /// that loses a recording, and the alternative -- refusing to upload
    /// anything while a single unreadable file sits in staging -- would turn one
    /// corrupt byte into a phone that never transfers again.
    ///
    /// The tolerant decoder above is what makes this rare rather than routine;
    /// before it, one added field would have put every ledger on the device
    /// here at once, and the cap would have read zero.
    private func otherLedgers(excluding sessionID: String) -> [UploadLedger] {
        let names = (try? FileManager.default.contentsOfDirectory(atPath: staging.path)) ?? []
        return names.filter { $0.hasSuffix(".upload.json") }.compactMap { name in
            guard let data = try? Data(contentsOf: staging.appendingPathComponent(name)),
                  let ledger = try? JSONDecoder().decode(UploadLedger.self, from: data),
                  ledger.sessionID != sessionID
            else { return nil }
            return ledger
        }
    }
}
