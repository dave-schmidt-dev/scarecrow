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
}
