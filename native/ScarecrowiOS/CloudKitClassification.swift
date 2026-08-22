import CloudKit
import Foundation

/// What a CloudKit error means, decided once.
///
/// This is the whole of the CloudKit adapter that can be wrong.  The adapter
/// itself holds calls -- build a record, hand it to a database, await -- and
/// every judgement it would otherwise have made is made here, against values a
/// test can construct without a container, an entitlement, or a device.
///
/// The judgement matters more than its volume.  One error domain fans out to
/// four destinations, and the two mistakes are not symmetric:
///
/// * "could not reach iCloud" read as "the record is not there" re-uploads
///   45 MiB, and in the release path drops the only record that somebody's
///   storage is still holding chunks.
/// * "the record is not there" read as "could not reach iCloud" costs a retry.
///
/// So absence is asserted from exactly three codes and inferred from none, and
/// anything unrecognised lands on retry.  A code Apple adds next year must not
/// become absence by falling off the end of a switch -- that is this project's
/// standing defect wearing a CloudKit hat: "nothing happened" spelled the same
/// as a verdict.
public enum CloudKitDisposition: Equatable, Sendable {
    /// There is nothing there, and that is a fact rather than a failure to look.
    case absent
    /// T7.  The user's iCloud is full; no backoff clears it.
    case quotaExceeded
    /// The server already holds a record under this name.
    case alreadyPresent
    /// Waiting is the correct response, whether or not it will ever succeed.
    case retry(String)
    /// Waiting cannot help.  Retrying spends the user's battery to learn nothing.
    case permanent(String)
}

public enum CloudKitClassification {
    // MARK: - The one decision

    /// - Note: `error` is deliberately `Error` and not `CKError`.  Everything
    ///   an adapter catches arrives as `Error`, and a signature that demanded
    ///   `CKError` would push the `as?` -- and its else-branch -- back into the
    ///   adapter, which is the part with no tests.
    public static func disposition(of error: Error) -> CloudKitDisposition {
        if error is CancellationError {
            // Structured concurrency's cancellation is not a `CKError`, so
            // without this it would fall through to the cast's else-branch and
            // pick up `CancellationError`'s opaque description -- the same
            // condition as `.operationCancelled` reaching a user in a worse
            // sentence, one screen apart from where the good one is written.
            return .retry("the operation was cancelled")
        }
        guard let ck = error as? CKError else {
            // Includes URLErrors surfaced through CloudKit and anything a
            // future SDK throws that is not in this domain at all.
            return .retry("\(error.localizedDescription)")
        }
        return disposition(of: ck, depth: 0)
    }

    private static func disposition(of ck: CKError, depth: Int) -> CloudKitDisposition {
        switch ck.code {

        // -- Absence.  These three and no others. --

        case .unknownItem:
            // "An error that occurs when the specified record doesn't exist."
            return .absent

        case .zoneNotFound, .userDeletedZone:
            // A record cannot be present in a zone that is not.  `zoneNotFound`
            // also covers the zone this phone has not created yet, which is the
            // same answer: nothing of ours is up there.
            //
            // The consequence is deliberately identical on all three surfaces
            // and is worth reading in one place.  A chunk lookup says absent,
            // so the chunk re-uploads -- correct, the zone will be recreated.
            // An acknowledgment lookup says `notYet`, never "ingested" -- T9
            // requires a missing ack to mean "not told" indefinitely.  A
            // release says `nothingToRelease` -- correct, and it is the case
            // that makes that outcome reachable at all.
            return .absent

        // -- The user's problem, and only the user can clear it. --

        case .quotaExceeded:
            return .quotaExceeded

        // -- Already there. --

        case .serverRecordChanged:
            // Under T9's derived names this is not a conflict.  The name
            // carries the manifest digest and the chunk index, so a record
            // sitting under that name was produced from these bytes; there is
            // nothing to merge and nothing to lose.
            //
            // It arises at all because a `CKRecord` built fresh from a derived
            // id has no change tag, and `savePolicy` defaults to
            // `ifServerRecordUnchanged` -- so under the default policy every
            // resumed chunk save fails here.  The adapter sets `.allKeys` and
            // this should not be reachable; it is classified anyway, because
            // the alternative is that the day somebody changes that line, every
            // resume turns into a hard failure with no case naming why.
            return .alreadyPresent

        // -- Transient. --

        case .networkUnavailable, .networkFailure, .serviceUnavailable,
             .requestRateLimited, .zoneBusy, .serverResponseLost:
            return .retry(reason(ck))

        case .notAuthenticated:
            // Not permanent even though no backoff clears it: the user signing
            // in resolves it, and INV-6 has the reason on screen while they do.
            // Terminal classification would abandon a recording over a signed
            // out account.
            return .retry("not signed in to iCloud")

        case .accountTemporarilyUnavailable:
            // `CKError.h`, verbatim: "You receive this error when the user's
            // iCloud account is available, but isn't ready to support CloudKit
            // operations.  Don't delete any cached data and don't enqueue any
            // additional CloudKit operations."
            //
            // The second half is a caution this classification cannot enforce
            // on its own -- deciding *not to enqueue* is the queue's call, and
            // all a disposition can say is that waiting is right.
            return .retry("the iCloud account is not ready yet")

        case .changeTokenExpired:
            return .retry("the change token expired")

        case .assetFileModified:
            // Our chunks are immutable once materialised, so this should not
            // happen -- and if it does, the fix is a fresh materialisation,
            // which is what a retry does.
            return .retry("the staged chunk changed while CloudKit was reading it")

        case .operationCancelled:
            return .retry("the operation was cancelled")

        case .batchRequestFailed:
            // Says nothing about this item: something else in the batch failed
            // and a custom zone made the batch atomic.
            return .retry("another item in the same batch failed")

        case .partialFailure:
            return unwrapPartial(ck, depth: depth)

        // -- Permanent.  Waiting cannot help. --

        case .internalError:
            return .permanent(reason(ck))

        case .badContainer, .missingEntitlement, .badDatabase:
            // Configuration, not conditions.  A phone whose entitlement is
            // missing will still be missing it tomorrow, and retrying forever
            // hides a build problem behind a spinner.
            return .permanent(reason(ck))

        case .permissionFailure, .managedAccountRestricted:
            return .permanent(reason(ck))

        case .invalidArguments, .incompatibleVersion, .constraintViolation,
             .serverRejectedRequest, .referenceViolation:
            return .permanent(reason(ck))

        case .limitExceeded:
            // Permanent like the rest, but the cause is knowable and the knob
            // is one somebody can actually turn: Apple's documented guideline
            // is "2 MB per request (not counting asset sizes)", and `chunkBytes`
            // is a parameter of this uploader.  The generic description would
            // send a reader to the console; this sends them to the number.
            return .permanent(
                "a CloudKit request exceeded the server's size limit; "
                    + "the fields on a record, not the asset, are what count against it"
            )

        case .assetFileNotFound, .assetNotAvailable:
            // The staged chunk was gone by the time CloudKit read it.  Not
            // transient in the sense a retry of *this* handoff would fix, and
            // the file cannot be conjured back -- the session has to be sealed
            // again from the recording, which is a fresh attempt, not a retry
            // of this one.
            return .permanent("the staged chunk was not there when CloudKit read it")

        case .alreadyShared, .tooManyParticipants, .participantMayNeedVerification,
             .participantAlreadyInvited:
            // Nothing here is ever shared; the private database is the whole
            // design.  Reaching one of these means a record type or a database
            // is wrong, which no retry mends.
            return .permanent("a sharing error on a transport that never shares: \(reason(ck))")

        case .resultsTruncated:
            // Deprecated and documented as never returned.
            return .permanent(reason(ck))

        @unknown default:
            // The arm this file exists for.  A code Apple ships after this was
            // written is unknown, and unknown is not absence.  Retry surfaces
            // it under INV-6 and costs bandwidth; absence would delete or
            // re-upload on a guess.
            return .retry("unrecognised CloudKit error \(ck.errorCode): \(reason(ck))")
        }
    }

    /// A partial failure's own code says nothing; the per-item errors do.
    ///
    /// Unwrapping is not optional.  Every save here is a single record, so a
    /// partial failure is that record's error wearing an envelope -- and the
    /// envelope's code is `partialFailure` no matter what is inside, including
    /// `unknownItem`.  Classifying the envelope would turn every real absence
    /// arriving this way into a retry, and every quota failure into one too.
    private static func unwrapPartial(_ ck: CKError, depth: Int) -> CloudKitDisposition {
        // A partial error whose items are themselves partial errors is not a
        // thing CloudKit documents, and a cycle here would hang an upload
        // rather than fail it.
        guard depth < maxPartialDepth else {
            return .retry("a CloudKit partial failure nested deeper than expected")
        }
        let inner = perItem(ck)
        guard !inner.isEmpty else {
            // An envelope with nothing in it.  Not absence: we were told a
            // failure occurred and not told which.
            return .retry("a CloudKit partial failure carried no per-item error")
        }

        // `batchRequestFailed` means "some *other* item failed", so an item
        // reporting it is reporting somebody else's news.  Dropped by *code*
        // and not by the sentence its disposition carries: matching on the
        // reason string would make this filter stop filtering the day somebody
        // reworded that message, silently and with every test still green.
        let substantive = inner.filter { ($0 as? CKError)?.code != .batchRequestFailed }
        guard !substantive.isEmpty else {
            // Every item blamed another item.  The real cause is not in this
            // envelope, and waiting is all we can do with that.
            return .retry("every item in the batch was failed by another item")
        }

        let dispositions = substantive.map { item -> CloudKitDisposition in
            guard let inner = item as? CKError else { return .retry(item.localizedDescription) }
            return disposition(of: inner, depth: depth + 1)
        }

        // Severity order, and it is chosen rather than incidental: quota is the
        // only one that must not be retried into, permanence outranks a retry
        // because retrying a permanent failure spends battery forever, and
        // absence ranks last -- an item that is absent among items that failed
        // for other reasons has not established that anything is done.
        if dispositions.contains(.quotaExceeded) { return .quotaExceeded }
        if let permanent = dispositions.first(where: { if case .permanent = $0 { return true } else { return false } }) {
            return permanent
        }
        if let retry = dispositions.first(where: { if case .retry = $0 { return true } else { return false } }) {
            return retry
        }
        if dispositions.contains(.alreadyPresent) { return .alreadyPresent }
        return .absent
    }

    // MARK: - The five surfaces

    /// The codes whose disposition and whose *recourse* disagree.
    ///
    /// Exactly one today.  `notAuthenticated` is classified `.retry` above, and
    /// that is right on its own axis: signing in resolves it, and a terminal
    /// classification would abandon a recording over a signed-out account.  But
    /// no amount of waiting signs anybody in, so on the axis T13.1 asks about --
    /// can the person holding the phone do something -- it is the opposite of
    /// every other `.retry`.
    ///
    /// Consulted by both refusal surfaces before the disposition switch, so
    /// there is one place this disagreement is recorded rather than two that
    /// can drift.  `quotaExceeded` is deliberately *not* here: its disposition
    /// and its recourse already agree, so routing it through here as well would
    /// give one fact two sources.
    /// Reads the flattened tree rather than the top-level code, because
    /// `disposition(of:)` does and two paths in one file that disagree about
    /// how deep the same structure goes is finding 3 all over again.  A
    /// `notAuthenticated` arriving inside a `partialFailure` envelope has a
    /// top-level code of `.partialFailure`; a direct cast would miss it, the
    /// disposition path would unwrap it correctly to `.retry`, and the same
    /// condition would get two different recourses depending only on how it was
    /// delivered -- with the wrapped one silent about the one action only the
    /// user can take.
    ///
    /// Whether CloudKit ever actually delivers an account-level failure inside
    /// an envelope is not settled here: it may well surface only at the
    /// operation level, in which case this walk is redundant.  It is written
    /// this way anyway, because the *second* code added to this list is where a
    /// depth disagreement would bite, and whoever adds it will not be thinking
    /// about envelopes.
    ///
    /// Wins over a more severe sibling on purpose.  A signed-out account blocks
    /// everything, so nothing else in the envelope can be evaluated for
    /// fixability until it is cleared -- and this decides only what the user is
    /// told, never whether the record is kept.
    private static func onlyTheUserCanClear(_ error: Error) -> TransportRefusal? {
        guard let ck = error as? CKError else { return nil }
        guard flattened(ck).contains(where: { $0.code == .notAuthenticated }) else { return nil }
        return .notSignedIn
    }

    /// What to throw from **a save**, or `nil` when the error is not a refusal
    /// at all -- the server already holding the record is the outcome the save
    /// wanted.
    ///
    /// Returning an optional rather than a thrown-or-not decision keeps the
    /// adapter's only branch a nil-check.  A `Bool` plus a separate refusal
    /// would let the two disagree.
    ///
    /// - Important: the nil is a *save-specific* verdict and does not travel.
    ///   An earlier version of this comment said "a save or a delete", and on
    ///   the strength of that sentence the nil-check was copied to a delete, a
    ///   query and a zone creation -- where `nil` means the error was dropped
    ///   and the operation reported success it never had.  For those, use
    ///   ``refusal(forOperationThatSavesNothing:)``, which cannot return nil.
    public static func refusal(for error: Error) -> TransportRefusal? {
        if let userAction = onlyTheUserCanClear(error) { return userAction }
        switch disposition(of: error) {
        case .alreadyPresent: return nil
        case .absent: return .notFound
        case .quotaExceeded: return .quotaExceeded
        case let .retry(why): return .unavailable(why)
        case let .permanent(why): return .failed(why)
        }
    }

    /// What to throw from an operation that saves no record -- a delete, a
    /// query, a zone creation.
    ///
    /// Non-optional, and that is the whole design.  These callers have no
    /// success that an error can turn out to be, so there is no nil for them
    /// to interpret and no way to write the swallowing branch by accident.
    ///
    /// `.alreadyPresent` is the case that forces this to be a separate
    /// function.  It arrives as `serverRecordChanged`, which in a save means
    /// "your bytes are up there already" and is therefore success; in a delete
    /// it means our request lost a version race and we **do not know** whether
    /// the records went.  So it becomes `.unavailable`: retryable, and it
    /// leaves the orphan record standing.  Guessing "gone" would delete the one
    /// note that chunks still occupy the user's iCloud, which is what T11 and
    /// T12 exist to keep alive.
    public static func refusal(forOperationThatSavesNothing error: Error) -> TransportRefusal {
        if let userAction = onlyTheUserCanClear(error) { return userAction }
        switch disposition(of: error) {
        case .alreadyPresent:
            return .unavailable("iCloud reported a record change we did not expect")
        case .absent: return .notFound
        case .quotaExceeded: return .quotaExceeded
        case let .retry(why): return .unavailable(why)
        case let .permanent(why): return .failed(why)
        }
    }

    /// Whether a record is there, given that asking threw.
    public static func lookup(for error: Error) -> RecordLookup {
        switch disposition(of: error) {
        case .absent: return .absent
        case .alreadyPresent: return .present
        case .quotaExceeded: return .unavailable("iCloud storage is full")
        case let .retry(why): return .unavailable(why)
        case let .permanent(why): return .unavailable(why)
        }
    }

    /// T5's question, given that asking threw.
    ///
    /// Absence is `notYet` and never anything stronger: the Mac not having
    /// spoken is not the Mac having declined.
    public static func acknowledgment(for error: Error) -> AcknowledgmentLookup {
        switch disposition(of: error) {
        case .absent: return .notYet
        case .alreadyPresent: return .unavailable("the acknowledgment record was rejected as changed")
        case .quotaExceeded: return .unavailable("iCloud storage is full")
        case let .retry(why): return .unavailable(why)
        case let .permanent(why): return .unavailable(why)
        }
    }

    /// How long CloudKit asked us to wait, if it said.
    ///
    /// Looked for inside a partial failure as well: the envelope carries the
    /// key on some paths and the item carries it on others, and a backoff that
    /// silently defaults because it read the wrong level is a rate limit the
    /// app keeps walking into.
    public static func retryAfter(_ error: Error) -> TimeInterval? {
        guard let ck = error as? CKError else { return nil }
        return flattened(ck).compactMap {
            ($0.userInfo[CKErrorRetryAfterKey] as? NSNumber)?.doubleValue
        }.max()
    }

    // MARK: - Reading a partial failure's tree

    /// One bound, read by both walkers.
    ///
    /// It used to be two: `unwrapPartial` defended to four levels and
    /// `retryAfter` read exactly one, a screen apart, so a backoff riding on an
    /// error nested two deep was silently dropped -- which is the harm
    /// `retryAfter`'s own docstring names.  Two functions walking the same tree
    /// to different depths is a disagreement waiting for an input that can tell
    /// them apart.
    private static let maxPartialDepth = 4

    private static func perItem(_ ck: CKError) -> [Error] {
        let byItem = ck.userInfo[CKPartialErrorsByItemIDKey] as? [AnyHashable: Error]
        return (byItem?.values).map(Array.init) ?? []
    }

    /// Every CloudKit error in the tree, root first.
    private static func flattened(_ ck: CKError, depth: Int = 0) -> [CKError] {
        guard depth < maxPartialDepth else { return [ck] }
        return [ck] + perItem(ck)
            .compactMap { $0 as? CKError }
            .flatMap { flattened($0, depth: depth + 1) }
    }

    private static func reason(_ ck: CKError) -> String {
        ck.localizedDescription
    }
}
