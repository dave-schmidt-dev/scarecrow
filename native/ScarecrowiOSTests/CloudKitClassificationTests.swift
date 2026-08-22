import CloudKit
import XCTest

/// The CloudKit adapter's judgement, without CloudKit.
///
/// Every error here is an `NSError` in `CKError`'s domain carrying a real code
/// from the SDK, which is what CloudKit itself hands back — no container, no
/// entitlement, no device, and nothing stubbed out that a real error would do
/// differently.  That is the whole reason the classification was pulled out of
/// the adapter: the part that can be wrong is the part a simulator can reach.
final class CloudKitClassificationTests: XCTestCase {
    /// - Parameter userInfo: merged over the domain and code, so a test can add
    ///   `CKErrorRetryAfterKey` or a partial-errors dictionary without
    ///   restating the rest.
    private func ckError(
        _ code: CKError.Code,
        userInfo: [String: Any] = [:]
    ) -> Error {
        NSError(domain: CKError.errorDomain, code: code.rawValue, userInfo: userInfo)
    }

    private func partial(_ items: [Error]) -> Error {
        let byItem = Dictionary(
            uniqueKeysWithValues: items.enumerated().map { (CKRecord.ID(recordName: "r\($0.offset)"), $0.element) }
        )
        return ckError(.partialFailure, userInfo: [CKPartialErrorsByItemIDKey: byItem])
    }

    // MARK: - Absence is asserted, never inferred

    /// The list is the test.  Adding a code to `absent` has to be a deliberate
    /// edit here as well as in the classifier, which is the point: absence is
    /// the classification that deletes things and re-uploads gigabytes.
    func test_exactly_three_codes_mean_the_record_is_not_there() {
        let absent: Set<Int> = [
            CKError.Code.unknownItem.rawValue,
            CKError.Code.zoneNotFound.rawValue,
            CKError.Code.userDeletedZone.rawValue,
        ]

        for code in Self.everyKnownCode {
            let disposition = CloudKitClassification.disposition(of: ckError(code))
            if absent.contains(code.rawValue) {
                XCTAssertEqual(disposition, .absent, "\(code) should mean the record is not there")
            } else {
                XCTAssertNotEqual(
                    disposition, .absent,
                    "\(code) must not be read as absence — that re-uploads chunks or drops an orphan entry"
                )
            }
        }
    }

    /// The arm that exists for codes Apple has not shipped yet.
    ///
    /// Constructed as a raw code no `CKError.Code` currently has, which is as
    /// close to "a future CloudKit" as a test can get.  It must not be absence,
    /// and it must not be silence: an unrecognised failure that classified as
    /// `absent` would delete a session's chunks on the strength of a number
    /// nobody has ever seen.
    func test_a_code_this_build_does_not_know_is_a_retry_and_says_so() {
        let future = NSError(domain: CKError.errorDomain, code: 9_999, userInfo: [:])
        guard case let .retry(why) = CloudKitClassification.disposition(of: future) else {
            return XCTFail("an unknown CloudKit code must classify as retry")
        }
        XCTAssertTrue(why.contains("9999"), "the reason should name the code so it can be looked up: \(why)")
    }

    /// Not every error CloudKit surfaces is a `CKError` — URLErrors come
    /// through on some paths.  The `as?` failing must not fall into absence.
    func test_an_error_from_another_domain_is_a_retry_and_not_an_absence() {
        let notCloudKit = URLError(.timedOut)
        let disposition = CloudKitClassification.disposition(of: notCloudKit)
        XCTAssertNotEqual(disposition, .absent)
        guard case .retry = disposition else {
            return XCTFail("a non-CloudKit error should be a retry, got \(disposition)")
        }
    }

    // MARK: - The three absent codes agree across all four surfaces

    /// A zone the user deleted from Settings means the same thing to every
    /// caller, and the four surfaces derive from one disposition so they cannot
    /// drift.  Written as one test because the bug it guards is disagreement.
    func test_a_deleted_zone_reads_the_same_way_everywhere() {
        let gone = ckError(.userDeletedZone)
        XCTAssertEqual(CloudKitClassification.lookup(for: gone), .absent)
        XCTAssertEqual(CloudKitClassification.acknowledgment(for: gone), .notYet)
        XCTAssertEqual(CloudKitClassification.refusal(for: gone), .notFound)
    }

    /// T9: a missing acknowledgment means "not told", never "not ingested", and
    /// never anything the phone can act on as a verdict.
    func test_an_unreachable_mac_is_never_reported_as_not_yet() {
        for code in [CKError.Code.networkFailure, .serviceUnavailable, .notAuthenticated, .internalError] {
            let lookup = CloudKitClassification.acknowledgment(for: ckError(code))
            guard case .unavailable = lookup else {
                return XCTFail("\(code) reported as \(lookup); only absence may be notYet")
            }
        }
    }

    /// The chunk-existence lookup's asymmetry, pinned: `unavailable` costs a
    /// re-upload and `absent` costs a missing chunk, so a failure to ask must
    /// never come back as an answer.
    func test_a_failed_existence_check_is_unavailable_rather_than_absent() {
        for code in [CKError.Code.requestRateLimited, .zoneBusy, .serverResponseLost, .quotaExceeded] {
            let lookup = CloudKitClassification.lookup(for: ckError(code))
            XCTAssertNotEqual(lookup, .absent, "\(code) must not be read as the chunk not being there")
        }
    }

    // MARK: - Quota

    func test_quota_is_its_own_terminal_case_and_not_a_retry() {
        XCTAssertEqual(CloudKitClassification.disposition(of: ckError(.quotaExceeded)), .quotaExceeded)
        XCTAssertEqual(CloudKitClassification.refusal(for: ckError(.quotaExceeded)), .quotaExceeded)
    }

    // MARK: - The save policy trap

    /// `serverRecordChanged` is what a resumed chunk save gets under
    /// `savePolicy`'s default, because a record built from a derived id has no
    /// change tag.  Under T9's naming the record already there is ours, so this
    /// is the save's own outcome — `refusal` returns nil and the adapter
    /// proceeds rather than throwing.
    func test_a_record_the_server_already_holds_is_not_a_refusal() {
        XCTAssertNil(CloudKitClassification.refusal(for: ckError(.serverRecordChanged)))
        XCTAssertEqual(CloudKitClassification.lookup(for: ckError(.serverRecordChanged)), .present)
    }

    // MARK: - Partial failures

    /// The envelope's code is `partialFailure` whatever is inside it, so
    /// classifying the envelope would turn every absence arriving this way into
    /// a retry and every quota failure into one too.
    func test_a_partial_failure_is_classified_by_what_is_inside_it() {
        XCTAssertEqual(
            CloudKitClassification.disposition(of: partial([ckError(.unknownItem)])),
            .absent
        )
        XCTAssertEqual(
            CloudKitClassification.disposition(of: partial([ckError(.quotaExceeded)])),
            .quotaExceeded
        )
    }

    /// Quota outranks everything: it is the one disposition that must not be
    /// retried into, so an envelope holding it plus transient noise is a quota
    /// failure and not a retry.
    func test_quota_inside_a_partial_failure_outranks_a_transient_sibling() {
        let mixed = partial([ckError(.networkFailure), ckError(.quotaExceeded)])
        XCTAssertEqual(CloudKitClassification.disposition(of: mixed), .quotaExceeded)
    }

    /// `batchRequestFailed` is an item reporting somebody else's failure. It is
    /// dropped by code rather than by the sentence its disposition carries —
    /// the string-matching version of this filter would stop filtering the day
    /// somebody reworded the message, with every test still green.
    func test_items_failed_by_another_item_do_not_mask_the_real_cause() {
        let masked = partial([
            ckError(.batchRequestFailed),
            ckError(.quotaExceeded),
            ckError(.batchRequestFailed),
        ])
        XCTAssertEqual(CloudKitClassification.disposition(of: masked), .quotaExceeded)
    }

    /// Every item blaming another item leaves no cause in the envelope. Not
    /// absence, and not a permanent failure: we were told something failed and
    /// not told what.
    func test_a_batch_where_everything_blamed_everything_else_is_a_retry() {
        let circular = partial([ckError(.batchRequestFailed), ckError(.batchRequestFailed)])
        guard case .retry = CloudKitClassification.disposition(of: circular) else {
            return XCTFail("an all-batchRequestFailed envelope should be a retry")
        }
    }

    /// An envelope with no per-item dictionary at all. The tempting reading is
    /// that nothing failed; the true one is that we were not told.
    func test_an_empty_partial_failure_is_not_read_as_nothing_wrong() {
        let empty = ckError(.partialFailure)
        let disposition = CloudKitClassification.disposition(of: empty)
        XCTAssertNotEqual(disposition, .absent)
        guard case .retry = disposition else {
            return XCTFail("an empty partial failure should be a retry, got \(disposition)")
        }
    }

    /// A partial failure nested inside a partial failure is not something
    /// CloudKit documents, and unbounded recursion here would hang an upload
    /// rather than fail it.
    func test_partial_failures_nested_past_the_bound_terminate() {
        var nested: Error = ckError(.quotaExceeded)
        for _ in 0 ..< 12 { nested = partial([nested]) }
        let disposition = CloudKitClassification.disposition(of: nested)
        guard case .retry = disposition else {
            return XCTFail("deep nesting should bottom out in a retry, got \(disposition)")
        }
    }

    // MARK: - Retry-after

    func test_the_servers_backoff_is_read_from_the_envelope() {
        let limited = ckError(.requestRateLimited, userInfo: [CKErrorRetryAfterKey: NSNumber(value: 42.5)])
        XCTAssertEqual(CloudKitClassification.retryAfter(limited), 42.5)
    }

    /// The key rides on the item on some paths and the envelope on others. A
    /// backoff that silently defaults because it read the wrong level is a rate
    /// limit the app keeps walking into.
    func test_the_servers_backoff_is_also_read_from_inside_a_partial_failure() {
        let inner = ckError(.zoneBusy, userInfo: [CKErrorRetryAfterKey: NSNumber(value: 17)])
        XCTAssertEqual(CloudKitClassification.retryAfter(partial([inner])), 17)
    }

    /// The case that told the two walkers apart.
    ///
    /// `unwrapPartial` defended to four levels of nesting and `retryAfter` read
    /// exactly one, a screen apart in the same file, so a backoff riding on an
    /// error nested two deep was dropped -- the precise harm `retryAfter`'s own
    /// docstring names. One level of nesting could not have caught it: both
    /// implementations agree there.
    func test_a_backoff_nested_two_deep_is_still_read() {
        let inner = ckError(.requestRateLimited, userInfo: [CKErrorRetryAfterKey: NSNumber(value: 9)])
        XCTAssertEqual(CloudKitClassification.retryAfter(partial([partial([inner])])), 9)
    }

    /// Two envelopes carrying different waits: the longer one is what the
    /// server asked for on some item, and honouring the shorter would walk back
    /// into the limit that produced it.
    func test_the_longest_requested_backoff_wins() {
        let brief = ckError(.zoneBusy, userInfo: [CKErrorRetryAfterKey: NSNumber(value: 2)])
        let long = ckError(.requestRateLimited, userInfo: [CKErrorRetryAfterKey: NSNumber(value: 30)])
        XCTAssertEqual(CloudKitClassification.retryAfter(partial([brief, long])), 30)
    }

    func test_no_backoff_is_nil_rather_than_zero() {
        XCTAssertNil(CloudKitClassification.retryAfter(ckError(.networkFailure)))
    }

    /// Structured concurrency's cancellation is not a `CKError`, so it reached
    /// the fallback arm and picked up `CancellationError`'s opaque description
    /// -- the same condition as `.operationCancelled`, in a worse sentence,
    /// from one screen away.
    func test_a_cancelled_task_reads_the_same_as_a_cancelled_operation() {
        XCTAssertEqual(
            CloudKitClassification.disposition(of: CancellationError()),
            CloudKitClassification.disposition(of: ckError(.operationCancelled))
        )
    }

    /// A permanent failure whose message sends the reader to a number they can
    /// change rather than to the console.
    func test_a_request_over_the_size_limit_names_what_to_change() {
        guard case let .permanent(why) = CloudKitClassification.disposition(of: ckError(.limitExceeded)) else {
            return XCTFail("limitExceeded should be permanent")
        }
        XCTAssertTrue(why.contains("size limit"), "the reason should name the cause: \(why)")
        XCTAssertFalse(why.contains("CKErrorDomain"), "the generic description leaked: \(why)")
    }

    // MARK: - Permanence

    /// Retrying these spends the user's battery to learn nothing, and a missing
    /// entitlement in particular would otherwise hide a build problem behind a
    /// spinner that never stops.
    func test_configuration_errors_are_permanent_rather_than_retried_forever() {
        for code in [CKError.Code.missingEntitlement, .badContainer, .badDatabase, .permissionFailure] {
            guard case .permanent = CloudKitClassification.disposition(of: ckError(code)) else {
                return XCTFail("\(code) should be permanent")
            }
        }
    }

    /// A signed-out account is not a permanent failure even though no backoff
    /// clears it: the user signing in resolves it, and classifying it terminally
    /// would abandon a recording over a toggle.
    func test_a_signed_out_account_is_retried_rather_than_abandoned() {
        guard case let .retry(why) = CloudKitClassification.disposition(of: ckError(.notAuthenticated)) else {
            return XCTFail("notAuthenticated should be a retry")
        }
        XCTAssertTrue(why.contains("signed in"), "the reason is what the user sees: \(why)")
    }

    // MARK: - Coverage of the enum itself

    /// Every code the SDK defines classifies as something deliberate.
    ///
    /// The `@unknown default` arm makes the classifier total by construction,
    /// which is exactly what would let a case Apple already ships fall into it
    /// unnoticed. This walks the list and asserts every one of them lands
    /// somewhere a human chose.
    func test_every_code_in_this_sdk_is_classified_deliberately() {
        for code in Self.everyKnownCode {
            let disposition = CloudKitClassification.disposition(of: ckError(code))
            if case let .retry(why) = disposition {
                XCTAssertFalse(
                    why.contains("unrecognised"),
                    "\(code) fell into the unknown-code arm; it is in this SDK and needs a decision"
                )
            }
        }
    }

    /// Written out rather than derived, because it cannot be derived.
    ///
    /// `CKError.Code` is an imported `NS_ENUM`, and Swift's `init?(rawValue:)`
    /// on one of those returns non-nil for *every* integer -- `CKError.Code(rawValue: 9999)`
    /// is a `CKErrorCode` whose `rawValue` is 9999, verified against this SDK
    /// rather than assumed. So "is this a real code" has no runtime answer, and
    /// a drift check written that way would report codes 38 through 60 as
    /// missing from this list forever.
    ///
    /// Two things cover the gap instead. `tests/test_cloudkit_code_coverage.py`
    /// reads `CKError.h` out of the installed SDK and fails when it defines a
    /// code the classifier has no case for -- a source-level question, answered
    /// where the source is. And the classifier's `@unknown default` is
    /// genuinely reachable at runtime (that is what the 9999 test above
    /// exercises), so a code that slips past both lands on retry, which is the
    /// safe direction. Absence is unreachable without an explicit case, which
    /// is the property that actually matters.
    private static let everyKnownCode: [CKError.Code] = [
        .internalError, .partialFailure, .networkUnavailable, .networkFailure,
        .badContainer, .serviceUnavailable, .requestRateLimited, .missingEntitlement,
        .notAuthenticated, .permissionFailure, .unknownItem, .invalidArguments,
        .resultsTruncated, .serverRecordChanged, .serverRejectedRequest,
        .assetFileNotFound, .assetFileModified, .incompatibleVersion,
        .constraintViolation, .operationCancelled, .changeTokenExpired,
        .batchRequestFailed, .zoneBusy, .badDatabase, .quotaExceeded,
        .zoneNotFound, .limitExceeded, .userDeletedZone, .tooManyParticipants,
        .alreadyShared, .referenceViolation, .managedAccountRestricted,
        .participantMayNeedVerification, .serverResponseLost, .assetNotAvailable,
        .accountTemporarilyUnavailable,
    ]

    // MARK: - The nil belongs to saves and does not travel

    /// The two refusal surfaces, compared over every code the SDK has.
    ///
    /// This is written as a difference rather than as a table of expectations
    /// because the difference is the entire reason the second function exists,
    /// and a table would still pass if `refusal(forOperationThatSavesNothing:)`
    /// were quietly reduced to a wrapper around the optional one.
    func test_the_two_refusal_surfaces_differ_on_exactly_one_code() {
        var disagreed: [CKError.Code] = []

        for code in Self.everyKnownCode {
            let error = ckError(code)
            let save = CloudKitClassification.refusal(for: error)
            let other = CloudKitClassification.refusal(forOperationThatSavesNothing: error)

            guard let save else {
                // The nil case. For a save this is success; for anything else
                // it is an error about to be dropped, which is why the second
                // surface is not optional and has to say something here.
                disagreed.append(code)
                XCTAssertEqual(
                    other, .unavailable("iCloud reported a record change we did not expect"),
                    """
                    \(code) is success for a save and unknown for a delete. Anything but a \
                    retryable refusal here either drops the orphan record or gives up on it.
                    """
                )
                continue
            }
            XCTAssertEqual(
                other, save,
                "\(code) is not about saving, so the two surfaces must not disagree on it"
            )
        }

        XCTAssertEqual(
            disagreed, [.serverRecordChanged],
            """
            If this list grew, a new code now classifies as .alreadyPresent and every \
            non-save caller needs re-reading. If it emptied, the nil branch this pair \
            was built to separate is gone and one of the two functions is now dead.
            """
        )
    }

    /// The two axes disagree on exactly one code, and both readings are right.
    ///
    /// If this ever collapses to one answer, something has decided that
    /// retryable and user-actionable are the same question. They are not, and
    /// this code is the proof: waiting never signs anybody in, and giving up
    /// would abandon a recording over a signed-out account.
    func test_being_signed_out_is_retryable_and_still_the_users_to_fix() {
        let error = ckError(.notAuthenticated)

        guard case let .retry(why) = CloudKitClassification.disposition(of: error) else {
            return XCTFail("a signed-out account must not be terminal: the session stays")
        }
        XCTAssertEqual(why, "not signed in to iCloud")

        XCTAssertEqual(
            CloudKitClassification.refusal(for: error), .notSignedIn,
            "folded back into .unavailable, a row goes silent about the one fixable thing"
        )
        XCTAssertEqual(
            CloudKitClassification.refusal(forOperationThatSavesNothing: error), .notSignedIn,
            "both surfaces consult the same list, or the disagreement has two homes"
        )
        XCTAssertEqual(TransportRefusal.notSignedIn.recourse, .user)
    }

    /// The recourse path must walk as deep as the disposition path.
    ///
    /// Otherwise the same condition gets two different answers depending only
    /// on how CloudKit chose to wrap it, and the wrapped one is the one that
    /// goes silent about the only thing the user could have fixed.
    func test_being_signed_out_inside_an_envelope_is_still_the_users_to_fix() {
        let wrapped = partial([ckError(.notAuthenticated)])

        XCTAssertEqual(CloudKitClassification.refusal(for: wrapped), .notSignedIn)
        XCTAssertEqual(
            CloudKitClassification.refusal(forOperationThatSavesNothing: wrapped), .notSignedIn
        )
    }

    /// Nested, because `disposition` unwraps to `maxPartialDepth` and a
    /// single-level walk would agree with it at depth one and diverge at two.
    func test_being_signed_out_two_envelopes_deep_is_still_the_users_to_fix() {
        XCTAssertEqual(
            CloudKitClassification.refusal(for: partial([partial([ckError(.notAuthenticated)])])),
            .notSignedIn
        )
    }

    /// It wins over a more severe sibling deliberately: nothing else in the
    /// envelope can be judged fixable until somebody signs in.
    func test_a_signed_out_account_beside_a_permanent_error_still_asks_the_user() {
        let mixed = partial([ckError(.notAuthenticated), ckError(.serverRejectedRequest)])

        XCTAssertEqual(CloudKitClassification.refusal(for: mixed), .notSignedIn)
        XCTAssertEqual(
            CloudKitClassification.disposition(of: mixed), .permanent(
                ckError(.serverRejectedRequest).localizedDescription
            ),
            """
            The two axes are meant to disagree here. If the disposition followed the \
            recourse, a rejected request would become retryable and spin forever.
            """
        )
    }

    /// An envelope with nothing user-actionable in it must not acquire a
    /// recourse just by being walked.
    func test_an_envelope_with_no_account_failure_is_not_the_users_to_fix() {
        XCTAssertNotEqual(
            CloudKitClassification.refusal(for: partial([ckError(.networkUnavailable)])),
            .notSignedIn
        )
    }

    /// Quota is deliberately *not* routed through the user-actionable list: its
    /// two axes already agree, so a second source for it could disagree.
    func test_a_full_account_reaches_recourse_through_its_ordinary_disposition() {
        XCTAssertEqual(CloudKitClassification.refusal(for: ckError(.quotaExceeded)), .quotaExceeded)
        XCTAssertEqual(TransportRefusal.quotaExceeded.recourse, .user)
    }

    /// A build problem is nobody's to fix from the phone, and T13.1 names a row
    /// that asks anyway as the same defect as a row that stays silent.
    func test_a_misconfigured_container_asks_the_user_for_nothing() {
        guard case let .failed(why) = CloudKitClassification
            .refusal(forOperationThatSavesNothing: ckError(.missingEntitlement))
        else {
            return XCTFail("a missing entitlement is not a condition that clears")
        }
        XCTAssertEqual(TransportRefusal.failed(why).recourse, .neither)
    }

    /// `notFound` is an answer, not a refusal, and has no recourse to offer.
    /// Optional rather than a fourth case so that "this did not fail" cannot be
    /// read at a call site as "this failed and nobody can help".
    func test_an_answer_is_not_a_refusal_and_offers_no_recourse() {
        XCTAssertNil(TransportRefusal.notFound.recourse)
    }

    /// The absence case has to survive the split intact: `.notFound` is the one
    /// refusal `SessionUploader.release` treats as licence to drop the ledger,
    /// so a delete that genuinely found nothing must still say so.
    func test_a_delete_that_found_nothing_still_reads_as_finished() {
        XCTAssertEqual(
            CloudKitClassification.refusal(forOperationThatSavesNothing: ckError(.unknownItem)),
            .notFound
        )
    }
}
