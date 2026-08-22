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

        func catalog(protectedDataAvailable: Bool, interrupted: Set<String>) async -> SessionCatalog {
            catalogCalls += 1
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
