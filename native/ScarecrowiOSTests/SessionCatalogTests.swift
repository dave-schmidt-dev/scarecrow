import XCTest

/// The partition the backlog screen is drawn from, and the deletion consequence
/// each standing implies.  Pure: everything here is handed in, because the queue
/// does the reading and a second reader of the same ledgers would be the "two
/// records of a fact that can disagree" the queue's own comment rules out.
final class SessionCatalogTests: XCTestCase {
    private let root = URL(fileURLWithPath: "/tmp/catalog-tests")

    private func directories(_ ids: [String]) -> [URL] {
        ids.map { root.appendingPathComponent($0, isDirectory: true) }
    }

    private func ledger(
        _ id: String, chunks: [RecordProgress], acknowledged: Bool
    ) -> UploadLedger {
        let manifest = SessionManifest(
            sessionID: id,
            chunkBytes: 16,
            chunkCount: chunks.count,
            chunks: chunks.indices.map { ArchiveChunkEntry(n: $0, sha256: "d") },
            files: [ArchiveFileEntry(
                name: "audio.wav", offset: 0, bytes: 16 * chunks.count,
                sha256: "d", unreadable: nil
            )],
            terminalRecordType: "session_metrics"
        )
        var built = UploadLedger(manifest: manifest, digest: "digest")
        built.chunks = chunks
        built.acknowledged = acknowledged
        return built
    }

    private func catalog(
        ids: [String] = ["a"],
        live: Set<String> = [],
        stuck: [String: String] = [:],
        failures: [String: Int] = [:],
        setAsideAfter: Int = 3,
        ledgers: [String: UploadLedger] = [:],
        interrupted: Set<String> = [],
        root status: SweepResult.RootStatus = .listed
    ) -> SessionCatalog {
        SessionCatalog.partition(
            directories: directories(ids), live: live, stuck: stuck, failures: failures,
            setAsideAfter: setAsideAfter, ledgers: ledgers, interrupted: interrupted,
            root: status
        )
    }

    // MARK: - Standings

    func testASessionWithNoLedgerIsWaiting() {
        let entry = catalog().entries[0]
        XCTAssertEqual(entry.standing, .waiting(failures: 0, setAside: false))
    }

    func testAnAcknowledgedLedgerIsTheOnlyStandingThatCostsNothingToDelete() {
        let entry = catalog(
            ledgers: ["a": ledger("a", chunks: [.confirmed], acknowledged: true)]
        ).entries[0]

        XCTAssertEqual(entry.standing, .delivered)
        XCTAssertEqual(entry.consequence, .reclaimsSpaceOnly)
    }

    /// T5 in one assertion: every chunk is up and the Mac has not spoken, and no
    /// amount of elapsed time turns that into success.  So it is not delivered,
    /// and deleting it is still destroying the only confirmed copy.
    func testAFullyUploadedSessionTheMacHasNotAcknowledgedStillLosesTheOnlyCopy() {
        let entry = catalog(
            ledgers: ["a": ledger("a", chunks: [.confirmed], acknowledged: false)]
        ).entries[0]

        XCTAssertEqual(entry.standing, .uploaded(residentBytes: 16))
        guard case .losesTheOnlyCopy = entry.consequence else {
            return XCTFail("an unacknowledged upload was treated as a safe delete")
        }
    }

    /// A chunk that has been handed off counts as resident even though nobody
    /// has confirmed it landed — the same direction the resident cap assumes,
    /// for the same reason.
    func testAHandedOffChunkCountsAsResident() {
        let entry = catalog(
            ledgers: ["a": ledger(
                "a", chunks: [.handedOff(operationID: "op"), .notStarted], acknowledged: false
            )]
        ).entries[0]

        XCTAssertEqual(entry.standing, .uploaded(residentBytes: 16))
    }

    /// A ledger written by a seal that got no further.  Reporting this as
    /// `uploaded` would put a session the Mac has never seen a byte of behind
    /// the gentler of the two confirmations.
    func testALedgerWithNothingSentIsWaitingRatherThanUploaded() {
        let entry = catalog(
            ledgers: ["a": ledger("a", chunks: [.notStarted, .notStarted], acknowledged: false)]
        ).entries[0]

        XCTAssertEqual(entry.standing, .waiting(failures: 0, setAside: false))
    }

    func testFailuresAtTheThresholdReadAsSetAside() {
        XCTAssertEqual(
            catalog(failures: ["a": 3]).entries[0].standing,
            .waiting(failures: 3, setAside: true)
        )
        XCTAssertEqual(
            catalog(failures: ["a": 2]).entries[0].standing,
            .waiting(failures: 2, setAside: false)
        )
    }

    func testAStuckSessionCarriesItsReasonIntoTheConfirmation() {
        let entry = catalog(stuck: ["a": "transcript unreadable"]).entries[0]

        XCTAssertEqual(entry.standing, .needsDecision(reason: "transcript unreadable"))
        guard case let .losesTheOnlyCopy(text) = entry.consequence else {
            return XCTFail("expected a destructive consequence")
        }
        XCTAssertTrue(
            text.contains("transcript unreadable"),
            "the user is asked to decide without being told what about: \(text)"
        )
    }

    // MARK: - The one session that must never be deleted

    func testARecordingSessionIsRefusedRatherThanConfirmed() {
        let entry = catalog(live: ["a"]).entries[0]

        XCTAssertEqual(entry.standing, .recording)
        guard case .refused = entry.consequence else {
            return XCTFail("offered to delete the session being written to")
        }
    }

    /// Live is decided before anything else, so no later branch has to remember
    /// to re-check it.  A session can be stuck *and* being re-recorded into, and
    /// the stuck reason must not win that.
    func testRecordingOutranksEveryOtherStanding() {
        let entry = catalog(
            live: ["a"],
            stuck: ["a": "unreadable"],
            failures: ["a": 9],
            ledgers: ["a": ledger("a", chunks: [.confirmed], acknowledged: true)]
        ).entries[0]

        XCTAssertEqual(entry.standing, .recording)
    }

    // MARK: - How it ended is not where it is

    func testAnInterruptedSessionCanAlsoBeDelivered() {
        let entry = catalog(
            ledgers: ["a": ledger("a", chunks: [.confirmed], acknowledged: true)],
            interrupted: ["a"]
        ).entries[0]

        XCTAssertEqual(entry.standing, .delivered)
        XCTAssertTrue(
            entry.endedWithoutClosing,
            "how the session ended was lost because of where it is in the queue"
        )
    }

    // MARK: - Could not look

    /// The same reason `SweepResult` carries one: `entries: []` means both
    /// "nothing is waiting" and "nothing could be read", and a screen that
    /// renders the second as the first says the phone is clear at the moment it
    /// cannot know that.
    func testAnUnreadableRootIsNotSpelledTheSameAsAClearPhone() {
        let unreadable = catalog(ids: [], root: .unreadable("permission denied"))
        let clear = catalog(ids: [])

        XCTAssertEqual(unreadable.entries, [])
        XCTAssertEqual(clear.entries, [])
        XCTAssertNotEqual(unreadable.root, clear.root)
        XCTAssertEqual(clear.root, .listed)
    }

    func testDeliveredIsTheSubsetThatCanBeClearedWithoutAsking() {
        let catalogued = catalog(
            ids: ["a", "b", "c"],
            ledgers: [
                "a": ledger("a", chunks: [.confirmed], acknowledged: true),
                "b": ledger("b", chunks: [.confirmed], acknowledged: false),
            ]
        )

        XCTAssertEqual(catalogued.deliverable.map(\.sessionID), ["a"])
        XCTAssertTrue(catalogued.deliverable.allSatisfy { $0.consequence == .reclaimsSpaceOnly })
    }

    // MARK: - T13.1: the row for a session iCloud may still be holding

    private func orphan(
        residentBytes: Int = 94_371_840,
        attempts: Int = 4,
        lastReason: String = "the network went away",
        recourse: Recourse? = .waiting,
        unreadable: Bool = false
    ) -> UploadQueue.OrphanedUpload {
        var record = UploadQueue.OrphanedUpload(
            sessionID: "2026-08-18_09-00-00",
            manifestDigest: "abc123",
            residentBytes: residentBytes,
            attempts: attempts,
            lastReason: lastReason,
            recourse: recourse
        )
        record.unreadable = unreadable
        return record
    }

    func test_the_row_says_the_session_is_gone_and_the_data_may_not_be() {
        let row = OrphanedRow(orphan())

        XCTAssertEqual(row.sessionID, "2026-08-18_09-00-00", "the row must name what it is about")
        XCTAssertTrue(row.headline.lowercased().contains("icloud"))
        XCTAssertTrue(
            row.headline.lowercased().contains("no longer on this phone"),
            "the row must say the session is gone from here: \(row.headline)"
        )
    }

    /// T11's placeholder carries `residentBytes: 0`, so a row printing that
    /// number states as measured fact the one thing the record could not tell
    /// us -- at the last step before the user, with nothing after it to catch.
    func test_an_amount_that_is_not_known_is_never_rendered_as_zero() {
        for record in [orphan(unreadable: true), orphan(residentBytes: 0)] {
            let row = OrphanedRow(record)
            XCTAssertNil(row.residentBytes)
            XCTAssertFalse(
                row.amountLine.contains("0 bytes") || row.amountLine.contains("Zero"),
                "an unknown amount was rendered as a measured zero: \(row.amountLine)"
            )
            XCTAssertTrue(row.amountLine.lowercased().contains("not known"), row.amountLine)
        }
    }

    func test_a_known_amount_is_shown() {
        XCTAssertEqual(OrphanedRow(orphan()).residentBytes, 94_371_840)
        XCTAssertTrue(OrphanedRow(orphan()).amountLine.contains("MB"))
    }

    /// The strongest form of "MUST NOT be shown as a count" is a row that
    /// cannot show it. This test exists to fail if someone adds the field back.
    func test_the_row_cannot_show_an_attempt_count_because_it_does_not_carry_one() {
        // A count no legitimate figure on the row can produce. `4` was the
        // first attempt at this and it matched the "94.4 MB" in `amountLine`,
        // which would have been a red test about a correct row.
        let row = OrphanedRow(orphan(attempts: 7777))
        let everything = [row.headline, row.amountLine, row.summaryLine].joined(separator: " ")

        XCTAssertFalse(
            everything.contains("7777"),
            "the attempt count reached the user: \(everything)"
        )
        XCTAssertTrue(
            row.summaryLine.contains("the network went away"),
            "the last reason is what belongs there instead: \(row.summaryLine)"
        )
    }

    /// The rule, as a rule: ask when only they can act, never when the app will
    /// act by itself. Both halves are the same defect from opposite sides.
    func test_only_the_row_the_user_can_act_on_asks_them_to() {
        let cases: [(Recourse?, Bool, String)] = [
            (.user, true, "signed out or full: staying silent hides the one fixable thing"),
            (.waiting, false, "asking for help the app is already giving"),
            (.neither, false, "sends somebody to re-enter a password that was never the problem"),
            (nil, false, "nothing classified this, so nothing justifies a request"),
        ]

        for (recourse, asks, why) in cases {
            XCTAssertEqual(OrphanedRow(orphan(recourse: recourse)).asksTheUser, asks, why)
        }
    }

    /// The third recourse must say the transfer is not working rather than
    /// going quiet, which is the other half of not inventing an action.
    func test_a_row_nobody_can_fix_says_so_instead_of_saying_nothing() {
        let line = OrphanedRow(orphan(recourse: .neither)).summaryLine

        XCTAssertTrue(line.contains("the network went away"), line)
        XCTAssertTrue(line.lowercased().contains("cannot"), line)
    }

    /// An unclassified record must not read like a retrying one. Three states,
    /// and the third renders like the first unless the row separates them.
    func test_an_unclassified_row_promises_nothing() {
        let unclassified = OrphanedRow(orphan(recourse: nil)).summaryLine
        let retrying = OrphanedRow(orphan(recourse: .waiting)).summaryLine

        XCTAssertNotEqual(unclassified, retrying)
        XCTAssertFalse(
            unclassified.lowercased().contains("still trying"),
            "a record nothing ever classified claimed the app was working on it"
        )
    }

    func test_a_record_with_no_reason_at_all_still_says_something() {
        let line = OrphanedRow(orphan(lastReason: "", recourse: nil)).summaryLine

        XCTAssertFalse(line.isEmpty, "an empty row is a session the user cannot ask about")
    }

    func test_orphans_reach_the_catalog_in_a_stable_order() {
        var second = orphan()
        second.sessionID = "2026-08-19_09-00-00"
        let catalogued = SessionCatalog.partition(
            directories: [], live: [], stuck: [:], failures: [:], setAsideAfter: 3,
            ledgers: [:],
            orphans: [second.sessionID: second, "2026-08-18_09-00-00": orphan()]
        )

        XCTAssertEqual(
            catalogued.orphaned.map(\.sessionID),
            ["2026-08-18_09-00-00", "2026-08-19_09-00-00"],
            "a dictionary's order is not an order, and a list that reshuffles is unreadable"
        )
    }
}
