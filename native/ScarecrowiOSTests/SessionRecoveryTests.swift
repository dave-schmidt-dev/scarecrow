import XCTest

/// The launch sweep is the iOS answer to "what does `.active` mean when the
/// owner is gone?". These tests pin the two things it must never do: leave a
/// dead session looking live, and repair an interrupted one.
final class SessionRecoveryTests: XCTestCase {
    private var root: URL!

    override func setUpWithError() throws {
        root = URL(fileURLWithPath: NSTemporaryDirectory())
            .appendingPathComponent("scarecrow-ios-recovery-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
    }

    override func tearDownWithError() throws {
        try? FileManager.default.removeItem(at: root)
    }

    @discardableResult
    private func makeSession(
        _ name: String,
        phase: String? = "recording",
        incomplete: Bool = true,
        terminal: Bool = false
    ) throws -> URL {
        let directory = root.appendingPathComponent(name)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        if let phase {
            let marker: [String: Any] = [
                "pid": 4_231,
                "session_id": name,
                "phase": phase,
                "owner_device": ["kind": "ios", "id": "a-previous-install"],
            ]
            try JSONSerialization.data(withJSONObject: marker)
                .write(to: directory.appendingPathComponent(".active"))
        }
        if incomplete {
            try Data().write(to: directory.appendingPathComponent("audio.wav.incomplete"))
        }
        var lines = ["{\"type\":\"session_start\",\"schema_version\":1}"]
        if terminal {
            lines.append("{\"type\":\"session_metrics\",\"schema_version\":1,\"terminal\":true}")
        }
        try lines.joined(separator: "\n").write(
            to: directory.appendingPathComponent("transcript.jsonl"),
            atomically: true,
            encoding: .utf8
        )
        return directory
    }

    func testAMarkerFromAPreviousRunIsReclaimedRegardlessOfItsDeviceID() throws {
        // The marker names "a-previous-install", not this run's id. On a Mac that
        // is R4's not-evaluable case; on iOS the app's own container cannot hold
        // another device's live session, so it is simply dead.
        let directory = try makeSession("2026-08-21_10-00-00")

        let reclaimed = SessionRecovery.sweep(recordingsRoot: root)

        XCTAssertEqual(reclaimed.map(\.sessionID), ["2026-08-21_10-00-00"])
        XCTAssertEqual(reclaimed.first?.lastPhase, "recording")
        XCTAssertFalse(
            FileManager.default.fileExists(atPath: directory.appendingPathComponent(".active").path),
            "a session whose owner is gone must not keep reading as live"
        )
    }

    func testTheSweepRepairsNothing() throws {
        let directory = try makeSession("2026-08-21_11-00-00")
        let transcriptBefore = try String(contentsOf: directory.appendingPathComponent("transcript.jsonl"), encoding: .utf8)

        let reclaimed = SessionRecovery.sweep(recordingsRoot: root)

        XCTAssertEqual(reclaimed.first?.hasIncompleteFiles, true)
        XCTAssertTrue(
            FileManager.default.fileExists(atPath: directory.appendingPathComponent("audio.wav.incomplete").path),
            "an incomplete file stays incomplete; losing that fact is worse than the truncation"
        )
        XCTAssertEqual(
            try String(contentsOf: directory.appendingPathComponent("transcript.jsonl"), encoding: .utf8),
            transcriptBefore,
            "the sweep never appends a terminal event it cannot honestly claim"
        )
    }

    func testASessionThatDiedAfterItsTerminalEventIsReportedAsSuch() throws {
        // Died between "append metrics" and "remove marker": complete in fact,
        // and distinguishable from a truncated one only by looking.
        try makeSession("2026-08-21_12-00-00", phase: "complete", incomplete: false, terminal: true)

        let reclaimed = SessionRecovery.sweep(recordingsRoot: root)

        XCTAssertEqual(reclaimed.first?.hasTerminalMetrics, true)
        XCTAssertEqual(reclaimed.first?.hasIncompleteFiles, false)
    }

    func testSessionsWithoutAMarkerAreLeftAlone() throws {
        try makeSession("2026-08-21_13-00-00", phase: nil, incomplete: false, terminal: true)

        XCTAssertTrue(SessionRecovery.sweep(recordingsRoot: root).isEmpty)
    }

    func testSweepIsIdempotent() throws {
        try makeSession("2026-08-21_14-00-00")

        XCTAssertEqual(SessionRecovery.sweep(recordingsRoot: root).count, 1)
        XCTAssertEqual(SessionRecovery.sweep(recordingsRoot: root).count, 0)
    }

    func testAMissingRecordingsRootIsNotAnError() {
        let absent = root.appendingPathComponent("never-created")
        XCTAssertTrue(SessionRecovery.sweep(recordingsRoot: absent).isEmpty)
    }

    func testEverySessionIsSweptNotJustTheFirst() throws {
        try makeSession("2026-08-21_15-00-00")
        try makeSession("2026-08-21_16-00-00")
        try makeSession("2026-08-21_17-00-00")

        let reclaimed = SessionRecovery.sweep(recordingsRoot: root)

        XCTAssertEqual(reclaimed.map(\.sessionID), [
            "2026-08-21_17-00-00", "2026-08-21_16-00-00", "2026-08-21_15-00-00",
        ], "newest first, so the surface can lead with the session the user just lost")
    }
}
