import XCTest

/// The backlog screen's decisions, without a transport — which is the phone this
/// screen is for. Nothing has ever transferred, so everything is waiting, and
/// that is exactly the phone that fills up.
@MainActor
final class BacklogViewModelTests: XCTestCase {
    private let root = URL(fileURLWithPath: "/tmp/backlog-vm")

    private final class FakeSource: SessionCatalogSource, @unchecked Sendable {
        var catalogs: [SessionCatalog] = []
        var outcomes: [DeletionOutcome] = []
        private(set) var deleteCalls: [(id: String, confirmed: Bool)] = []
        private(set) var catalogCalls = 0
        private(set) var askedAbout: Set<String> = []

        func catalog(protectedDataAvailable: Bool, interrupted: Set<String>) async -> SessionCatalog {
            catalogCalls += 1
            askedAbout = interrupted
            return catalogs.count > 1 ? catalogs.removeFirst() : (catalogs.first
                ?? SessionCatalog(entries: [], root: .listed))
        }

        func delete(
            sessionID: String, protectedDataAvailable: Bool, confirmingLossOfOnlyCopy: Bool
        ) async -> DeletionOutcome {
            deleteCalls.append((sessionID, confirmingLossOfOnlyCopy))
            return outcomes.count > 1 ? outcomes.removeFirst() : (outcomes.first
                ?? .deleted(sessionID: sessionID, reclaimedBytes: 0))
        }
    }

    private func entry(
        _ id: String, _ standing: SessionStanding = .waiting(failures: 0, setAside: false)
    ) -> CatalogEntry {
        CatalogEntry(
            sessionID: id, directory: root.appendingPathComponent(id), standing: standing
        )
    }

    private func model(_ source: FakeSource) -> BacklogViewModel {
        BacklogViewModel(source: source, protectedDataReader: { true })
    }

    // MARK: - A read that failed is not a phone that is clear

    /// The same defect the sweep's merge had to be fixed for, one screen up.
    /// Writing an unreadable catalog's empty list over what is on screen takes
    /// every session off it and leaves a one-line condition in their place.
    func testAnUnreadableCatalogDoesNotClearWhatIsAlreadyOnScreen() async {
        let source = FakeSource()
        source.catalogs = [
            SessionCatalog(entries: [entry("2026-08-18_09-00-00")], root: .listed),
            SessionCatalog(entries: [], root: .unreadable("permission denied")),
        ]
        let backlog = model(source)

        await backlog.refresh()
        XCTAssertEqual(backlog.entries.count, 1)
        await backlog.refresh()

        XCTAssertEqual(
            backlog.entries.map(\.sessionID), ["2026-08-18_09-00-00"],
            "a failed read took every session off the screen"
        )
        XCTAssertNotNil(backlog.condition)
    }

    func testALockedPhoneAlsoKeepsTheListAndSaysWhy() async {
        let source = FakeSource()
        source.catalogs = [
            SessionCatalog(entries: [entry("2026-08-18_09-00-00")], root: .listed),
            SessionCatalog(entries: [], root: .deferredUntilUnlock),
        ]
        let backlog = model(source)

        await backlog.refresh()
        await backlog.refresh()

        XCTAssertEqual(backlog.entries.count, 1)
        XCTAssertEqual(
            backlog.condition,
            "Waiting for this phone to be unlocked before checking what is stored."
        )
    }

    /// The other direction: a listing that worked and found nothing is a clear
    /// phone, and says nothing.
    func testAListedEmptyCatalogIsAClearPhoneWithNoCondition() async {
        let source = FakeSource()
        source.catalogs = [
            SessionCatalog(entries: [entry("2026-08-18_09-00-00")], root: .listed),
            SessionCatalog(entries: [], root: .listed),
        ]
        let backlog = model(source)

        await backlog.refresh()
        await backlog.refresh()

        XCTAssertTrue(backlog.entries.isEmpty)
        XCTAssertNil(backlog.condition)
    }

    // MARK: - The confirmation comes from the queue, not from the screen

    func testADestructiveDeleteShowsTheSentenceTheQueueReturned() async {
        let source = FakeSource()
        source.catalogs = [SessionCatalog(entries: [entry("2026-08-18_09-00-00")], root: .listed)]
        source.outcomes = [.needsConfirmation("This phone holds the only copy.")]
        let backlog = model(source)

        await backlog.refresh()
        await backlog.requestDelete(backlog.entries[0])

        XCTAssertEqual(backlog.confirming?.sessionID, "2026-08-18_09-00-00")
        XCTAssertEqual(backlog.confirming?.consequence, "This phone holds the only copy.")
        XCTAssertEqual(
            source.deleteCalls.map(\.confirmed), [false],
            "the screen confirmed on the user's behalf"
        )
    }

    func testConfirmingSendsTheDeleteBackWithTheConfirmationAndRefreshes() async {
        let source = FakeSource()
        source.catalogs = [SessionCatalog(entries: [entry("2026-08-18_09-00-00")], root: .listed)]
        source.outcomes = [
            .needsConfirmation("only copy"),
            .deleted(sessionID: "2026-08-18_09-00-00", reclaimedBytes: 5_000_000),
        ]
        let backlog = model(source)
        await backlog.refresh()
        await backlog.requestDelete(backlog.entries[0])
        let callsBefore = source.catalogCalls

        await backlog.confirmDelete()

        XCTAssertEqual(source.deleteCalls.map(\.confirmed), [false, true])
        XCTAssertNil(backlog.confirming)
        XCTAssertTrue(backlog.notice?.contains("Deleted") == true)
        XCTAssertTrue(backlog.notice?.contains("MB") == true, "freed space was not reported")
        XCTAssertGreaterThan(source.catalogCalls, callsBefore, "the list was not refreshed")
    }

    /// A delete that never went through must not leave the screen looking as if
    /// it did — the row stays and the reason is shown.
    func testARefusalIsSaidOutLoudRatherThanSwallowed() async {
        let source = FakeSource()
        source.catalogs = [
            SessionCatalog(entries: [entry("2026-08-18_09-00-00", .recording)], root: .listed)
        ]
        source.outcomes = [.refused("This session is recording right now.")]
        let backlog = model(source)
        await backlog.refresh()

        await backlog.requestDelete(backlog.entries[0])

        XCTAssertNil(backlog.confirming)
        XCTAssertEqual(backlog.notice, "This session is recording right now.")
        XCTAssertEqual(backlog.entries.count, 1)
    }

    func testCancellingSaysNothingBecauseChangingYourMindIsNotAnOutcome() async {
        let source = FakeSource()
        source.catalogs = [SessionCatalog(entries: [entry("2026-08-18_09-00-00")], root: .listed)]
        source.outcomes = [.needsConfirmation("only copy")]
        let backlog = model(source)
        await backlog.refresh()
        await backlog.requestDelete(backlog.entries[0])

        backlog.cancelDelete()

        XCTAssertNil(backlog.confirming)
        XCTAssertNil(backlog.notice, "announced that nothing happened")
    }

    func testConfirmingWithNothingPendingDoesNotDeleteAnything() async {
        let source = FakeSource()
        let backlog = model(source)

        await backlog.confirmDelete()

        XCTAssertTrue(source.deleteCalls.isEmpty)
    }

    // MARK: - What each row says

    func testEveryStandingHasItsOwnSentenceAndOnlyOneOffersNoDelete() {
        let cases: [(SessionStanding, String)] = [
            (.recording, "Recording now"),
            (.waiting(failures: 0, setAside: false), "Waiting to transfer"),
            (.waiting(failures: 2, setAside: false), "Waiting — 2 attempts failed"),
            (.delivered, "On the Mac — safe to delete"),
            (.needsDecision(reason: "unreadable"), "Cannot transfer: unreadable"),
        ]
        for (standing, expected) in cases {
            XCTAssertEqual(entry("a", standing).summaryLine, expected)
        }
        XCTAssertTrue(entry("a", .waiting(failures: 4, setAside: true)).summaryLine
            .contains("retried behind the others"))
        XCTAssertTrue(entry("a", .uploaded(residentBytes: 5_000_000)).summaryLine
            .contains("waiting for the Mac"))

        XCTAssertFalse(entry("a", .recording).isDeletable)
        for (standing, _) in cases where standing != .recording {
            XCTAssertTrue(entry("a", standing).isDeletable, "\(standing) offered no way out")
        }
    }

    // MARK: - T13.1: the orphan list reaches the screen

    private func orphanRow(_ id: String = "2026-08-18_09-00-00") -> OrphanedRow {
        OrphanedRow(
            sessionID: id, residentBytes: 94_371_840,
            lastReason: "the network went away", recourse: .waiting
        )
    }

    /// The whole point of T11, T12 and T13: the record survives, the event
    /// fires, and until this binding existed the only consumer discarded it.
    func testAnOrphanedSessionReachesTheScreen() async {
        let source = FakeSource()
        source.catalogs = [
            SessionCatalog(entries: [], root: .listed, orphaned: [orphanRow()]),
        ]
        let backlog = model(source)

        await backlog.refresh()

        XCTAssertEqual(backlog.orphaned.map(\.sessionID), ["2026-08-18_09-00-00"])
        XCTAssertTrue(
            backlog.entries.isEmpty,
            "an orphan is not a session on this phone and must not appear as one"
        )
    }

    /// Same rule as `entries`: a sweep that could not look found nothing, and
    /// writing that over the list would take the orphans off the screen while
    /// the user's iCloud is still holding their chunks.
    func testALockedPhoneKeepsTheOrphansToo() async {
        let source = FakeSource()
        source.catalogs = [
            SessionCatalog(entries: [], root: .listed, orphaned: [orphanRow()]),
            SessionCatalog(entries: [], root: .deferredUntilUnlock),
        ]
        let backlog = model(source)

        await backlog.refresh()
        await backlog.refresh()

        XCTAssertEqual(
            backlog.orphaned.count, 1,
            "a read that could not happen erased the record that somebody's storage is occupied"
        )
    }

    func testAnUnreadableRootKeepsTheOrphansToo() async {
        let source = FakeSource()
        source.catalogs = [
            SessionCatalog(entries: [], root: .listed, orphaned: [orphanRow()]),
            SessionCatalog(entries: [], root: .unreadable("permission denied")),
        ]
        let backlog = model(source)

        await backlog.refresh()
        await backlog.refresh()

        XCTAssertEqual(backlog.orphaned.count, 1)
        XCTAssertNotNil(backlog.condition)
    }

    /// A release that succeeded must take the row off, or the screen keeps
    /// reporting storage that has already come back.
    func testAReleasedOrphanLeavesTheScreen() async {
        let source = FakeSource()
        source.catalogs = [
            SessionCatalog(entries: [], root: .listed, orphaned: [orphanRow()]),
            SessionCatalog(entries: [], root: .listed, orphaned: []),
        ]
        let backlog = model(source)

        await backlog.refresh()
        await backlog.refresh()

        XCTAssertTrue(backlog.orphaned.isEmpty)
    }

    // MARK: - The relay

    /// The wiring itself, not the folding.
    ///
    /// Both `onStatus` sinks were `{ _ in }` for as long as this screen has
    /// existed, and every assertion about the snapshot passes just as well
    /// against a relay nobody is listening to.  So this one goes the whole way:
    /// register the real observer, emit through the real `record`, and wait for
    /// it to arrive on a published property.
    func testWhatTheTransferSideSaysActuallyReachesTheScreen() async {
        let source = FakeSource()
        let backlog = model(source)
        let activity = TransferActivity()
        backlog.observe(activity)

        activity.record(UploadProgress.uploadingChunk(n: 2, of: 5, sessionID: "s"))

        await eventually(backlog.transfer.line == "Sending part 3 of 5.") {
            "the screen never heard it: \(String(describing: backlog.transfer.line))"
        }
    }

    /// T11/T12's whole point is that the orphan record outlives the moment it
    /// was written, so the screen is sent back to re-read rather than told.
    func testADurableChangeSendsTheScreenBackToThePhone() async {
        let source = FakeSource()
        let backlog = model(source)
        let activity = TransferActivity()

        await backlog.refresh()
        let before = source.catalogCalls
        activity.record(BacklogNotice.orphanedInCloud(sessionID: "s"))
        await backlog.absorb(activity)

        XCTAssertEqual(source.catalogCalls, before + 1, "the new orphan was never read back")
    }

    /// Several changes while the screen was elsewhere cost one read, not one
    /// each — which is the counter earning its place over a delivered event.
    func testChangesThatPiledUpWhileTheScreenWasAwayCostOneReRead() async {
        let source = FakeSource()
        let backlog = model(source)
        let activity = TransferActivity()

        await backlog.refresh()
        let before = source.catalogCalls
        activity.record(BacklogNotice.orphanedInCloud(sessionID: "a"))
        activity.record(BacklogNotice.orphanedInCloud(sessionID: "b"))
        activity.record(BacklogNotice.setAside(sessionID: "c", failures: 3))
        await backlog.absorb(activity)

        XCTAssertEqual(source.catalogCalls, before + 1)
    }

    /// The other half of the same rule: progress is not a durable change, and a
    /// screen that re-read the phone on every chunk would spend the whole
    /// transfer listing directories.
    func testProgressAloneDoesNotSendTheScreenBackToThePhone() async {
        let source = FakeSource()
        let backlog = model(source)
        let activity = TransferActivity()

        await backlog.refresh()
        let before = source.catalogCalls
        activity.record(UploadProgress.uploadingChunk(n: 0, of: 5, sessionID: "s"))
        await backlog.absorb(activity)

        XCTAssertEqual(source.catalogCalls, before)
        XCTAssertNotNil(backlog.transfer.line, "and it still said what it was doing")
    }

    /// The badge for a session that ended without closing comes from
    /// `interrupted`, and only the screen knows that set.  A re-read triggered
    /// by an orphan notice does not carry it unless it is remembered — and a
    /// refresh that arrived without it would take every one of those badges off
    /// while doing the job of keeping the screen current.
    func testARereadNobodyAskedForStillKnowsWhichSessionsWereInterrupted() async {
        let source = FakeSource()
        let backlog = model(source)
        let activity = TransferActivity()

        await backlog.refresh(interrupted: ["2026-08-22_04-00-00"])
        activity.record(BacklogNotice.orphanedInCloud(sessionID: "s"))
        await backlog.absorb(activity)

        XCTAssertEqual(
            source.askedAbout, ["2026-08-22_04-00-00"],
            "the re-read forgot which sessions had ended without closing"
        )
    }

    private func eventually(
        _ condition: @autoclosure @MainActor () -> Bool,
        file: StaticString = #filePath, line: UInt = #line,
        _ failure: @MainActor () -> String
    ) async {
        for _ in 0..<200 {
            if condition() { return }
            try? await Task.sleep(nanoseconds: 5_000_000)
        }
        XCTFail(failure(), file: file, line: line)
    }
}

/// Folding a stream of status events into the few facts a screen shows.
///
/// Kept apart from the view model because these are decisions about meaning —
/// what replaces what, what is worth waking the screen for — and they are wrong
/// or right without a screen in the room.
final class TransferActivityTests: XCTestCase {
    /// T13.2 forbids substituting the total and forbids showing zero, so an
    /// `Int?` cannot carry this: `nil` would have to mean both "we could not
    /// price it" and "there is nothing to price", and those are opposite things
    /// to put in front of somebody on a metered connection.
    func testACostThatIsNotKnownIsNeitherSilenceNorZero() {
        let quiet = TransferActivity()
        let unknown = TransferActivity()
        let free = TransferActivity()

        unknown.record(UploadProgress.projectedRemainingBytes(nil, sessionID: "s"))
        free.record(UploadProgress.projectedRemainingBytes(0, sessionID: "s"))

        XCTAssertEqual(quiet.snapshot.quote, .nothingToQuote)
        XCTAssertEqual(unknown.snapshot.quote, .notYetKnown)
        XCTAssertEqual(free.snapshot.quote, .bytes(0))
        XCTAssertNotEqual(unknown.snapshot.quote, quiet.snapshot.quote)
        XCTAssertNotEqual(unknown.snapshot.quote, free.snapshot.quote)
    }

    /// INV-6's running total accrues underneath the transfer rather than on top
    /// of it.  A phone that replaced "sending part 3 of 40" with a byte count
    /// every time a chunk landed would show a number and never what it was for.
    func testTheMeteredTotalDoesNotEraseWhatTheTransferIsDoing() {
        let activity = TransferActivity()

        activity.record(UploadProgress.uploadingChunk(n: 2, of: 40, sessionID: "s"))
        activity.record(UploadProgress.cellularBytes(47_000_000))

        XCTAssertEqual(activity.snapshot.line, "Sending part 3 of 40.")
        XCTAssertEqual(activity.snapshot.meteredBytes, 47_000_000)
    }

    /// Nothing metered has been spent yet and nothing metered will be are the
    /// same `0` and different facts, so the total starts absent.
    func testNothingSpentYetIsNotTheSameAsSpentNothing() {
        XCTAssertNil(TransferActivity().snapshot.meteredBytes)
    }

    func testAnOrphanArrivesAsANudgeToRereadRatherThanAsALine() {
        let activity = TransferActivity()
        activity.record(UploadProgress.uploadingChunk(n: 0, of: 2, sessionID: "s"))
        let saying = activity.snapshot.line

        activity.record(BacklogNotice.orphanedInCloud(sessionID: "s"))

        XCTAssertEqual(activity.snapshot.catalogChanges, 1)
        XCTAssertEqual(activity.snapshot.line, saying, "the nudge overwrote the progress line")
    }

    /// SwiftUI runs `.task {}` again every time a view comes back, so `observe`
    /// is called more than once in the life of one screen.  Two observers would
    /// mean two reads per change; a lost one would mean a screen that stops
    /// updating and never says so.
    func testRegisteringAgainReplacesTheObserverRatherThanJoiningIt() {
        let activity = TransferActivity()
        let calls = Counter()
        activity.onChange { calls.bump() }
        activity.onChange { calls.bump() }

        activity.record(UploadProgress.uploadingManifest(sessionID: "s"))

        XCTAssertEqual(calls.value, 1)
    }

    func testAnEventThatChangedNothingDoesNotWakeTheScreen() {
        let activity = TransferActivity()
        let calls = Counter()
        activity.onChange { calls.bump() }

        activity.record(UploadProgress.uploadingChunk(n: 1, of: 3, sessionID: "s"))
        activity.record(UploadProgress.uploadingChunk(n: 1, of: 3, sessionID: "s"))

        XCTAssertEqual(calls.value, 1)
    }

    /// An estimate of what is still to come, left up after the session is on
    /// the Mac, is a number about nothing.
    func testAnAcknowledgedSessionStopsQuotingWhatCannotStillBeSpent() {
        let activity = TransferActivity()
        activity.record(UploadProgress.projectedRemainingBytes(90_000_000, sessionID: "s"))
        XCTAssertEqual(activity.snapshot.quote, .bytes(90_000_000))

        activity.record(UploadProgress.acknowledged(sessionID: "s"))

        XCTAssertEqual(activity.snapshot.quote, .nothingToQuote)
    }

    /// Six pauses, six things for the user to do about them — and one of them
    /// is nothing.  Two sharing a sentence would send somebody to iCloud
    /// settings about a locked phone.
    func testNoTwoPausesShareASentence() {
        let pauses: [UploadPause] = [
            .quotaExceeded,
            .residentCapReached(bytes: 5_000_000_000, cap: 4_000_000_000),
            .transportUnavailable("The network cannot be reached."),
            .notSignedIn,
            .acknowledgmentMismatch(theirs: "a", ours: "b"),
            .deviceLocked,
        ]
        let sentences = pauses.map(\.sentence)

        XCTAssertEqual(Set(sentences).count, pauses.count, "two pauses read the same")
        XCTAssertFalse(sentences.contains(where: \.isEmpty))
    }

    // MARK: - The last hop

    /// The view draws `sentence` through a single `if let`, so this is the
    /// property that decides whether the third case survives to the screen.
    /// Returning nil here would put the two-state collapse back at the surface
    /// after the model had been widened to prevent it.
    func testACostThatCouldNotBeWorkedOutStillPutsALineOnScreen() {
        XCTAssertNil(MeteredQuote.nothingToQuote.sentence, "silence should draw nothing")
        XCTAssertNotNil(MeteredQuote.notYetKnown.sentence, "the unknown cost drew nothing at all")
        XCTAssertNotEqual(MeteredQuote.notYetKnown.sentence, MeteredQuote.bytes(0).sentence)
    }

    /// T13.2 forbids substituting the total when the ask fails, so the sentence
    /// for the unknown case must not contain a figure the user could act on.
    func testTheUnknownCostQuotesNoNumber() throws {
        // Unwrapped rather than defaulted.  `?? ""` would make this test pass
        // for the one reason it is here to catch: a `.notYetKnown` that stopped
        // producing a sentence has no digits in it either.
        let sentence = try XCTUnwrap(MeteredQuote.notYetKnown.sentence)

        XCTAssertFalse(
            sentence.contains(where: \.isNumber),
            "a cost we could not work out was shown as a number anyway: \(sentence)"
        )
    }

    /// "Nothing has been spent on mobile data" and "this is not a mobile
    /// transfer" are one sentence to a reader, so the absent case draws nothing
    /// rather than a zero.
    func testNothingSpentOnMobileDataDrawsNoLine() {
        var snapshot = TransferSnapshot()
        XCTAssertNil(snapshot.spentLine)

        snapshot.meteredBytes = 12_000_000

        XCTAssertNotNil(snapshot.spentLine)
    }

    /// A pause is the transfer's current state, so it does replace the line —
    /// unlike the byte total, which accrues under it.
    func testAPauseSaysItselfRatherThanLeavingTheLastStepOnScreen() {
        let activity = TransferActivity()
        activity.record(UploadProgress.uploadingChunk(n: 0, of: 9, sessionID: "s"))

        activity.record(UploadProgress.paused(.deviceLocked))

        XCTAssertEqual(activity.snapshot.line, UploadPause.deviceLocked.sentence)
    }
}

/// `onChange` hands out a `@Sendable` closure, so what it counts into has to be
/// something more than a captured `var`.
private final class Counter: @unchecked Sendable {
    private let lock = NSLock()
    private var count = 0

    func bump() {
        lock.lock()
        count += 1
        lock.unlock()
    }

    var value: Int {
        lock.lock()
        defer { lock.unlock() }
        return count
    }
}

/// The phone whose container could not be opened at all.
///
/// Split out because these are the only cases where the view model has nothing
/// to ask.  The app used to paper over this by handing it a temporary directory,
/// which listed fine and reported an empty phone.
final class BacklogWithNoContainerTests: XCTestCase {
    @MainActor
    private func model() -> BacklogViewModel {
        BacklogViewModel(source: nil, protectedDataReader: { true })
    }

    /// The assertion that matters is the pairing: `BacklogView` prints
    /// "Nothing is waiting to transfer." only when `condition` is nil, so an
    /// empty list *plus* a set condition is the difference between a phone with
    /// nothing on it and a phone nobody could look at.
    @MainActor
    func testItReportsThatItCouldNotLookRatherThanThatThereIsNothingThere() async {
        let backlog = model()

        await backlog.refresh()

        XCTAssertTrue(backlog.entries.isEmpty)
        XCTAssertNotNil(backlog.condition, "an unopenable container rendered as an empty phone")
        XCTAssertTrue(backlog.condition?.contains("recordings folder") == true,
                      "the condition did not say what could not be opened: \(backlog.condition ?? "nil")")
    }

    /// A delete button that cannot reach anything has to say so.  Returning
    /// quietly is a delete that looks like it worked and reclaimed nothing.
    @MainActor
    func testDeletingSaysNothingWasDeletedRatherThanReturningQuietly() async {
        let backlog = model()
        let entry = CatalogEntry(
            sessionID: "s",
            directory: URL(fileURLWithPath: "/tmp/s"),
            standing: .delivered,
            endedWithoutClosing: false
        )

        await backlog.requestDelete(entry)

        XCTAssertNil(backlog.confirming, "a dialog was raised over a container that cannot be reached")
        XCTAssertNotNil(backlog.notice, "a delete that could do nothing reported nothing")
    }
    /// `confirming` is a public `@Published var` because the dialog binds to it,
    /// so SwiftUI can put a pending deletion there without `requestDelete` ever
    /// having run.  A mutation run caught this: the guard in `confirmDelete`
    /// read like a defence against something unreachable, and it is reachable
    /// from the one caller that is not this file.
    @MainActor
    func testConfirmingADialogRaisedByTheViewAlsoSaysNothingWasDeleted() async {
        let backlog = model()
        backlog.confirming = BacklogViewModel.PendingDeletion(
            sessionID: "s",
            consequence: "this is the only copy"
        )

        await backlog.confirmDelete()

        XCTAssertNil(backlog.confirming)
        XCTAssertNotNil(backlog.notice, "a confirmed delete that could do nothing reported nothing")
    }
}


/// The stand-in for a phone with no CloudKit entitlement yet.
final class NoTransportConfiguredTests: XCTestCase {
    func testItRefusesToUploadWithAReasonRatherThanFailing() async {
        let outcome = await NoTransportConfigured().upload(session: URL(fileURLWithPath: "/tmp/s"))

        guard case let .paused(.transportUnavailable(reason)) = outcome else {
            return XCTFail("a phone with no transport reported a transfer failure: \(outcome)")
        }
        XCTAssertFalse(reason.isEmpty)
    }

    /// `.nothingToRelease` and not `.failed`: nothing was ever uploaded, so
    /// there is nothing up there. `.failed` would record an orphan entry for
    /// chunks that do not exist and leave the phone retrying forever against an
    /// account it has never contacted.
    func testReleasingReportsNothingToReleaseRatherThanAFailure() async {
        let outcome = await NoTransportConfigured().release(sessionID: "s")

        XCTAssertEqual(outcome, .nothingToRelease)
    }

}
