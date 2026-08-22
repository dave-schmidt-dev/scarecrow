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
        // Several tests here chmod the root to 0 to make a listing fail. The
        // restore is deferred inside each, but a failure that skips the defer
        // would otherwise leak a temp directory nothing can remove.
        try? FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: root.path)
        try? FileManager.default.removeItem(at: root)
    }

    @discardableResult
    private func makeSession(
        _ name: String,
        phase: String? = "recording",
        incomplete: Bool = true,
        terminal: Bool = false,
        transcript: Bool = true,
        audioBytes: Int? = nil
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
        if let audioBytes {
            try Data(repeating: 0, count: audioBytes)
                .write(to: directory.appendingPathComponent("audio.wav"))
        }
        guard transcript else { return directory }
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

    private func transcriptLines(in directory: URL) throws -> [String] {
        try String(contentsOf: directory.appendingPathComponent("transcript.jsonl"), encoding: .utf8)
            .split(separator: "\n", omittingEmptySubsequences: true)
            .map(String.init)
    }

    private func terminalRecord(in directory: URL) throws -> [String: Any] {
        let last = try XCTUnwrap(transcriptLines(in: directory).last)
        return try XCTUnwrap(JSONSerialization.jsonObject(with: Data(last.utf8)) as? [String: Any])
    }

    func testAMarkerFromAPreviousRunIsReclaimedRegardlessOfItsDeviceID() throws {
        // The marker names "a-previous-install", not this run's id. On a Mac that
        // is R4's not-evaluable case; on iOS the app's own container cannot hold
        // another device's live session, so it is simply dead.
        let directory = try makeSession("2026-08-21_10-00-00")

        let reclaimed = SessionRecovery.sweep(recordingsRoot: root, protectedDataAvailable: { true }).sessions

        XCTAssertEqual(reclaimed.map(\.sessionID), ["2026-08-21_10-00-00"])
        XCTAssertEqual(reclaimed.first?.lastPhase, .stamped("recording"))
        XCTAssertFalse(
            FileManager.default.fileExists(atPath: directory.appendingPathComponent(".active").path),
            "a session whose owner is gone must not keep reading as live"
        )
    }

    func testTheSweepRecordsWhatItFoundAndRepairsNothing() throws {
        let directory = try makeSession("2026-08-21_11-00-00", audioBytes: 1_024)

        let reclaimed = SessionRecovery.sweep(recordingsRoot: root, protectedDataAvailable: { true }).sessions

        XCTAssertEqual(reclaimed.first?.hasIncompleteFiles, true)
        XCTAssertEqual(reclaimed.first?.disposition, .abandonmentRecorded)
        XCTAssertTrue(
            FileManager.default.fileExists(atPath: directory.appendingPathComponent("audio.wav.incomplete").path),
            "an incomplete file stays incomplete; losing that fact is worse than the truncation"
        )
        XCTAssertEqual(
            try Data(contentsOf: directory.appendingPathComponent("audio.wav")).count,
            1_024,
            "the audio is evidence: no re-headering, no truncation, no rewrite"
        )

        // The one thing it does write says only what it saw.
        let record = try terminalRecord(in: directory)
        XCTAssertEqual(record["type"] as? String, "session_abandoned")
        XCTAssertEqual(record["terminal"] as? Bool, true)
        XCTAssertEqual(record["last_phase"] as? String, "recording")
        XCTAssertEqual(record["swept_by"] as? String, "ios.launch.sweep")
        XCTAssertEqual(record["observed_bytes"] as? [String: Int], ["audio.wav": 1_024])
        XCTAssertEqual(record["incomplete_files"] as? [String], ["audio.wav"])
        // A softened `session_metrics` would still assert that a close happened.
        // Nothing here closed, so the record makes no durability claim at all.
        XCTAssertNil(record["clean_close"])
        XCTAssertNil(record["audio_closed"])
        XCTAssertNil(record["near_samples"])
        XCTAssertNil(record["elapsed"])
    }

    /// Without this the sessions the sweep exists to rescue are stranded: R5
    /// only lets a session transfer once it ends terminally, and a process
    /// killed mid-recording never appends anything.
    func testAnAbandonedSessionBecomesEligibleToTransfer() throws {
        let directory = try makeSession("2026-08-21_11-30-00")

        SessionRecovery.sweep(recordingsRoot: root, protectedDataAvailable: { true }).sessions

        let lines = try transcriptLines(in: directory)
        XCTAssertEqual(lines.count, 2, "session_start, then exactly one terminal record")
        XCTAssertFalse(
            FileManager.default.fileExists(atPath: directory.appendingPathComponent(".active").path)
        )
    }

    /// The crash-after-append case: the record landed, the marker removal did
    /// not. A second sweep must not write a second terminal record.
    func testASweepThatAlreadyRecordedDoesNotRecordTwice() throws {
        let directory = try makeSession("2026-08-21_11-45-00")
        SessionRecovery.sweep(recordingsRoot: root, protectedDataAvailable: { true }).sessions
        // Put the marker back: this is exactly the state a crash between the
        // append and the removal leaves behind.
        try Data("{\"phase\":\"recording\"}".utf8)
            .write(to: directory.appendingPathComponent(".active"))

        let second = SessionRecovery.sweep(recordingsRoot: root, protectedDataAvailable: { true }).sessions

        XCTAssertEqual(second.first?.disposition, .alreadyTerminal("session_abandoned"))
        XCTAssertEqual(try transcriptLines(in: directory).count, 2)
        // And it is still not called complete: the record it found is its own
        // give-up note, not a close.
        XCTAssertEqual(
            second.first?.summary,
            "Ended without closing; already recorded as abandoned. Last phase: recording."
        )
    }

    /// A crash mid-write leaves a line with no terminator. Appending onto it
    /// would merge the record into the fragment and destroy both.
    func testATruncatedFinalLineIsNotMergedIntoTheRecord() throws {
        let directory = try makeSession("2026-08-21_11-50-00")
        let transcript = directory.appendingPathComponent("transcript.jsonl")
        try #"{"type":"session_start"}\#n{"type":"transcript","tex"#
            .write(to: transcript, atomically: true, encoding: .utf8)

        SessionRecovery.sweep(recordingsRoot: root, protectedDataAvailable: { true }).sessions

        let lines = try transcriptLines(in: directory)
        XCTAssertEqual(lines.count, 3)
        // The fragment stays a fragment — visible damage beats invisible damage.
        XCTAssertEqual(lines[1], #"{"type":"transcript","tex"#)
        XCTAssertEqual(
            try XCTUnwrap(JSONSerialization.jsonObject(with: Data(lines[2].utf8)) as? [String: Any])["type"] as? String,
            "session_abandoned"
        )
    }

    /// The guard R5.1 states is "no terminal record is already present", not
    /// "the last line is terminal".  A torn append after a clean close makes
    /// the two disagree, and reading only the last line disagrees the damaging
    /// way: a second terminal record, and a completed session reported as
    /// abandoned.
    func testATornAppendAfterACleanCloseDoesNotProduceASecondTerminalRecord() throws {
        let directory = try makeSession("2026-08-21_12-05-00")
        let transcript = directory.appendingPathComponent("transcript.jsonl")
        try #"""
        {"type":"session_start","schema_version":1}
        {"type":"session_metrics","schema_version":1,"terminal":true}
        {"type":"transcript","tex
        """#.write(to: transcript, atomically: true, encoding: .utf8)

        let reclaimed = SessionRecovery.sweep(recordingsRoot: root, protectedDataAvailable: { true }).sessions

        XCTAssertEqual(reclaimed.first?.disposition, .alreadyTerminal("session_metrics"))
        let lines = try transcriptLines(in: directory)
        XCTAssertEqual(lines.count, 3, "the sweep appended to a session that had already ended")
        XCTAssertFalse(lines.contains { $0.contains("session_abandoned") })
        // Already terminal, so the marker still goes: that is the
        // died-between-metrics-and-marker case, and it is what the sweep is for.
        XCTAssertFalse(
            FileManager.default.fileExists(atPath: directory.appendingPathComponent(".active").path)
        )
    }

    /// A start that never wrote a transcript is a failed start, not a session.
    /// Inventing one whose only event is terminal would produce a shape no
    /// reader should have to accept.
    func testAFailedStartIsNotGivenATranscriptToMakeItLookLikeASession() throws {
        let directory = try makeSession("2026-08-21_11-55-00", transcript: false)

        let reclaimed = SessionRecovery.sweep(recordingsRoot: root, protectedDataAvailable: { true }).sessions

        XCTAssertEqual(reclaimed.first?.disposition, .noTranscript)
        XCTAssertFalse(
            FileManager.default.fileExists(atPath: directory.appendingPathComponent("transcript.jsonl").path)
        )
        // The marker still goes: its owner is dead either way, and leaving it
        // protects a directory nobody will ever come back to.
        XCTAssertFalse(
            FileManager.default.fileExists(atPath: directory.appendingPathComponent(".active").path)
        )
    }

    /// If the record cannot be written, the marker stays. A session that is
    /// both unprotected and has no terminal record is the one state a receiver
    /// cannot tell apart from a truncated transfer.
    /// The guard is "a terminal record is present", not "a terminal record of a
    /// type I recognise is present".  The sweep is not entitled to adjudicate a
    /// type it does not know, and the only thing it could do about one — append
    /// a second terminal record — is strictly worse than leaving it alone.
    func testAnUnrecognisedTerminalTypeStillCountsAsATerminalRecord() throws {
        let directory = try makeSession("2026-08-21_12-10-00")
        let transcript = directory.appendingPathComponent("transcript.jsonl")
        try #"""
        {"type":"session_start","schema_version":1}
        {"type":"session_finalized","schema_version":2,"terminal":true}
        """#.write(to: transcript, atomically: true, encoding: .utf8)

        let reclaimed = SessionRecovery.sweep(recordingsRoot: root, protectedDataAvailable: { true }).sessions

        // Terminal, but not *metrics* — the caller is told what was found, not
        // that it was understood, and the sentence it gets the user says so
        // rather than guessing which of the two known endings it resembles.
        XCTAssertEqual(reclaimed.first?.disposition, .alreadyTerminal("session_finalized"))
        XCTAssertEqual(
            reclaimed.first?.summary,
            "Already ended, in a form this build does not recognise (session_finalized)."
        )
        XCTAssertEqual(try transcriptLines(in: directory).count, 2)
    }

    /// A torn append inside a multi-byte character makes the file invalid
    /// UTF-8.  Decoded as one string it reads as empty, empty reads as "no
    /// terminal record", and that is the one wrong answer with a write attached
    /// to it: a second terminal record on a session that closed cleanly.
    func testATornMultibyteAppendDoesNotBlindTheSweepToTheWholeTranscript() throws {
        let directory = try makeSession("2026-08-21_12-15-00")
        let transcript = directory.appendingPathComponent("transcript.jsonl")
        var bytes = Data(#"""
        {"type":"session_start","schema_version":1}
        {"type":"session_metrics","schema_version":1,"terminal":true}
        {"type":"transcript","text":"caf
        """#.utf8)
        // The leading byte of "é", written; its continuation byte, not.
        bytes.append(contentsOf: [0xC3])
        try bytes.write(to: transcript)
        XCTAssertNil(
            try? String(contentsOf: transcript, encoding: .utf8),
            "the fixture has to be undecodable as a whole, or it proves nothing"
        )

        let reclaimed = SessionRecovery.sweep(recordingsRoot: root, protectedDataAvailable: { true }).sessions

        XCTAssertEqual(reclaimed.first?.disposition, .alreadyTerminal("session_metrics"))
        // Byte-identical: the sweep had nothing to add, and "nothing" is
        // checkable without decoding a file the test deliberately made
        // undecodable.
        XCTAssertEqual(try Data(contentsOf: transcript), bytes)
    }

    /// "Could not read it" is not "has none".  A transcript that cannot be read
    /// but can be written is the exact shape where collapsing the two appends a
    /// terminal record to a session nothing looked at.
    func testAnUnreadableTranscriptIsHeldRatherThanAppendedTo() throws {
        let directory = try makeSession("2026-08-21_12-20-00")
        let transcript = directory.appendingPathComponent("transcript.jsonl")
        // Write-only: the read fails, the append would have succeeded.
        try FileManager.default.setAttributes([.posixPermissions: 0o222], ofItemAtPath: transcript.path)
        defer {
            try? FileManager.default.setAttributes([.posixPermissions: 0o644], ofItemAtPath: transcript.path)
        }

        let reclaimed = SessionRecovery.sweep(recordingsRoot: root, protectedDataAvailable: { true }).sessions

        XCTAssertEqual(reclaimed.first?.disposition, .transcriptUnreadable("transcript_read_failed"))
        XCTAssertTrue(
            FileManager.default.fileExists(atPath: directory.appendingPathComponent(".active").path),
            "a session nothing could read keeps its protection"
        )
    }

    func testAFailedRecordLeavesTheMarkerStanding() throws {
        let directory = try makeSession("2026-08-21_11-58-00")
        let transcript = directory.appendingPathComponent("transcript.jsonl")
        try FileManager.default.setAttributes([.posixPermissions: 0o444], ofItemAtPath: transcript.path)
        defer {
            try? FileManager.default.setAttributes([.posixPermissions: 0o644], ofItemAtPath: transcript.path)
        }

        let reclaimed = SessionRecovery.sweep(recordingsRoot: root, protectedDataAvailable: { true }).sessions

        XCTAssertEqual(reclaimed.first?.disposition, .recordFailed("abandon_record_open_failed"))
        XCTAssertTrue(
            FileManager.default.fileExists(atPath: directory.appendingPathComponent(".active").path),
            "an unrecorded session keeps its protection"
        )
    }

    func testASessionThatDiedAfterItsTerminalEventIsReportedAsSuch() throws {
        // Died between "append metrics" and "remove marker": complete in fact,
        // and distinguishable from a truncated one only by looking.
        try makeSession("2026-08-21_12-00-00", phase: "complete", incomplete: false, terminal: true)

        let reclaimed = SessionRecovery.sweep(recordingsRoot: root, protectedDataAvailable: { true }).sessions

        XCTAssertEqual(reclaimed.first?.hasIncompleteFiles, false)
        // Removing the marker is what *completes* this one. Nothing to add.
        XCTAssertEqual(reclaimed.first?.disposition, .alreadyTerminal("session_metrics"))
        XCTAssertEqual(
            reclaimed.first?.summary,
            "Complete — closed before the app stopped."
        )
    }

    func testSessionsWithoutAMarkerAreLeftAlone() throws {
        try makeSession("2026-08-21_13-00-00", phase: nil, incomplete: false, terminal: true)

        XCTAssertTrue(SessionRecovery.sweep(recordingsRoot: root, protectedDataAvailable: { true }).sessions.isEmpty)
    }

    func testSweepIsIdempotent() throws {
        try makeSession("2026-08-21_14-00-00")

        XCTAssertEqual(SessionRecovery.sweep(recordingsRoot: root, protectedDataAvailable: { true }).sessions.count, 1)
        XCTAssertEqual(SessionRecovery.sweep(recordingsRoot: root, protectedDataAvailable: { true }).sessions.count, 0)
    }

    func testAMissingRecordingsRootIsNotAnError() {
        let absent = root.appendingPathComponent("never-created")
        XCTAssertTrue(SessionRecovery.sweep(recordingsRoot: absent, protectedDataAvailable: { true }).sessions.isEmpty)
    }

    func testEverySessionIsSweptNotJustTheFirst() throws {
        try makeSession("2026-08-21_15-00-00")
        try makeSession("2026-08-21_16-00-00")
        try makeSession("2026-08-21_17-00-00")

        let reclaimed = SessionRecovery.sweep(recordingsRoot: root, protectedDataAvailable: { true }).sessions

        XCTAssertEqual(reclaimed.map(\.sessionID), [
            "2026-08-21_17-00-00", "2026-08-21_16-00-00", "2026-08-21_15-00-00",
        ], "newest first, so the surface can lead with the session the user just lost")
    }

    /// A marker that yields no phase is not a session that recorded none: this
    /// app always stamps one.  The distinction has to survive into
    /// `session_abandoned`, because that record is what another machine reads
    /// and it is the only account of why the sweep knew nothing.
    func testAnUnparsableMarkerIsNotReportedAsAnAbsentPhase() throws {
        let directory = try makeSession("2026-08-21_12-20-00")
        try Data("not json at all".utf8)
            .write(to: directory.appendingPathComponent(".active"))

        let reclaimed = SessionRecovery.sweep(recordingsRoot: root, protectedDataAvailable: { true }).sessions

        XCTAssertEqual(reclaimed.first?.lastPhase, .unavailable("marker_unparsable"))
        XCTAssertEqual(reclaimed.first?.disposition, .abandonmentRecorded)
        XCTAssertEqual(
            reclaimed.first?.summary,
            "Ended without closing; incomplete audio kept as-is. Last phase: unreadable marker."
        )

        let record = try XCTUnwrap(try transcriptLines(in: directory).last)
        let event = try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(record.utf8)) as? [String: Any]
        )
        // Null for a reader that predates the distinction — conservative, and
        // unchanged. The reason in its own key for one that does not.
        XCTAssertTrue(event["last_phase"] is NSNull)
        XCTAssertEqual(event["last_phase_unavailable"] as? String, "marker_unparsable")
    }


    // MARK: - A phone that has not been unlocked (T10)

    func testALockedPhoneDefersRatherThanCallingTheTranscriptDamaged() throws {
        // One failed `read()`, two readings. `transcriptUnreadable` says this
        // session is damaged and holds it with an alarm attached; deferring
        // says the phone cannot serve it yet and resolves on unlock. Before
        // this, an always-on recorder relaunching in the background after an
        // overnight reboot raised the alarm for every healthy session it had.
        let directory = try makeSession("2026-08-21_10-00-00")
        try FileManager.default.setAttributes(
            [.posixPermissions: 0],
            ofItemAtPath: directory.appendingPathComponent("transcript.jsonl").path
        )

        let reclaimed = SessionRecovery.sweep(recordingsRoot: root, protectedDataAvailable: { false }).sessions

        XCTAssertEqual(reclaimed.first?.disposition, .deferredUntilUnlock)
    }

    func testTheSameFailureOnAnUnlockedPhoneIsStillReportedAsDamage() throws {
        // The other half, and the one that stops the fix laundering real
        // damage into an indefinite retry: the predicate is consulted *after*
        // the read failed, so an unlocked phone gets the honest verdict.
        let directory = try makeSession("2026-08-21_10-00-00")
        try FileManager.default.setAttributes(
            [.posixPermissions: 0],
            ofItemAtPath: directory.appendingPathComponent("transcript.jsonl").path
        )

        let reclaimed = SessionRecovery.sweep(recordingsRoot: root, protectedDataAvailable: { true }).sessions

        XCTAssertEqual(
            reclaimed.first?.disposition,
            .transcriptUnreadable("transcript_read_failed"),
            "damage found while the phone happened to be locked must still reach the user"
        )
    }

    func testADeferredSessionKeepsItsMarker() throws {
        // The sharpest edge in the change. Removing the marker makes the
        // session eligible, and `SessionArchive.eligibility` would then accept
        // a transcript nothing could read — the coupling both files document
        // and neither enforces on its own.
        let directory = try makeSession("2026-08-21_10-00-00")
        try FileManager.default.setAttributes(
            [.posixPermissions: 0],
            ofItemAtPath: directory.appendingPathComponent("transcript.jsonl").path
        )

        SessionRecovery.sweep(recordingsRoot: root, protectedDataAvailable: { false }).sessions

        XCTAssertTrue(
            FileManager.default.fileExists(atPath: directory.appendingPathComponent(".active").path),
            "a session nothing could read must stay protected"
        )
    }

    func testADeferredSessionAppendsNothing() throws {
        let directory = try makeSession("2026-08-21_10-00-00")
        let before = try Data(contentsOf: directory.appendingPathComponent("transcript.jsonl"))
        try FileManager.default.setAttributes(
            [.posixPermissions: 0],
            ofItemAtPath: directory.appendingPathComponent("transcript.jsonl").path
        )

        SessionRecovery.sweep(recordingsRoot: root, protectedDataAvailable: { false }).sessions

        try FileManager.default.setAttributes(
            [.posixPermissions: 0o600],
            ofItemAtPath: directory.appendingPathComponent("transcript.jsonl").path
        )
        XCTAssertEqual(
            try Data(contentsOf: directory.appendingPathComponent("transcript.jsonl")),
            before,
            "appending to a transcript you could not read is the one move that destroys evidence"
        )
    }

    func testADeferredSessionIsNotAnAlarmAndClaimsNoPhase() throws {
        // The marker is unreadable for the same reason the transcript is, so a
        // "Last phase:" clause here would invent a second symptom out of one
        // cause — and say it in the voice the UI keeps for damage.
        let directory = try makeSession("2026-08-21_10-00-00")
        try FileManager.default.setAttributes(
            [.posixPermissions: 0],
            ofItemAtPath: directory.appendingPathComponent("transcript.jsonl").path
        )

        let reclaimed = SessionRecovery.sweep(recordingsRoot: root, protectedDataAvailable: { false }).sessions

        let summary = try XCTUnwrap(reclaimed.first?.summary)
        XCTAssertEqual(summary, "Not readable until this phone is unlocked. Kept as-is.")
        XCTAssertFalse(summary.contains("Last phase"))
        XCTAssertFalse(summary.contains("still held"))
    }

    func testADirectoryWithNoTranscriptIsNotStrippedWhileLocked() throws {
        // `noTranscript` takes the marker off, which makes it the only branch
        // in the sweep whose wrong answer destroys something. Existence is
        // metadata and ought to survive a lock; "ought to" is not a thing to
        // stake a session's protection on.
        let directory = try makeSession("2026-08-21_10-00-00", transcript: false)

        let reclaimed = SessionRecovery.sweep(recordingsRoot: root, protectedDataAvailable: { false }).sessions

        XCTAssertEqual(reclaimed.first?.disposition, .deferredUntilUnlock)
        XCTAssertTrue(
            FileManager.default.fileExists(atPath: directory.appendingPathComponent(".active").path)
        )
    }

    func testAnUnlockedSweepOfTheSameDirectoryStillCallsItAFailedStart() throws {
        let directory = try makeSession("2026-08-21_10-00-00", transcript: false)

        let reclaimed = SessionRecovery.sweep(recordingsRoot: root, protectedDataAvailable: { true }).sessions

        XCTAssertEqual(reclaimed.first?.disposition, .noTranscript)
        XCTAssertFalse(
            FileManager.default.fileExists(atPath: directory.appendingPathComponent(".active").path),
            "a failed start is not a session and does not stay protected"
        )
    }

    func testASweepAfterUnlockFinishesWhatTheLockedOneDeferred() throws {
        // The deferral has to have something that comes back for it. Without a
        // second sweep it is resolved by the next cold launch, which is
        // recovery by process lifetime rather than by a stated trigger.
        let directory = try makeSession("2026-08-21_10-00-00")
        let transcript = directory.appendingPathComponent("transcript.jsonl")
        try FileManager.default.setAttributes([.posixPermissions: 0], ofItemAtPath: transcript.path)
        SessionRecovery.sweep(recordingsRoot: root, protectedDataAvailable: { false }).sessions
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: transcript.path)

        let reclaimed = SessionRecovery.sweep(recordingsRoot: root, protectedDataAvailable: { true }).sessions

        XCTAssertEqual(reclaimed.first?.disposition, .abandonmentRecorded)
        XCTAssertFalse(
            FileManager.default.fileExists(atPath: directory.appendingPathComponent(".active").path)
        )
    }


    // MARK: - What the sweep's findings become on screen

    private func found(_ id: String, _ disposition: SweepDisposition) -> InterruptedSession {
        InterruptedSession(
            directory: root.appendingPathComponent(id),
            sessionID: id,
            lastPhase: .stamped("recording"),
            hasIncompleteFiles: false,
            disposition: disposition
        )
    }

    func testASecondSweepKeepsWhatTheFirstOneFound() {
        // The second sweep finds only what was deferred — everything else lost
        // its marker the first time and is no longer discoverable. Replacing
        // would erase the earlier findings the moment the phone unlocked.
        let first = SweepPresentation.merge(
            existing: [],
            reclaimed: [found("2026-08-20_09-00-00", .abandonmentRecorded),
                        found("2026-08-21_09-00-00", .deferredUntilUnlock)]
        )

        let second = SweepPresentation.merge(
            existing: first.sessions,
            reclaimed: [found("2026-08-21_09-00-00", .abandonmentRecorded)]
        )

        XCTAssertEqual(second.sessions.map(\.sessionID),
                       ["2026-08-21_09-00-00", "2026-08-20_09-00-00"])
        XCTAssertEqual(
            second.sessions.filter { $0.disposition == .deferredUntilUnlock }.count, 0,
            "a session that has since resolved must not also still be listed as deferred"
        )
    }

    func testADeferralThatStaysDeferredIsListedOnceNotTwice() {
        let first = SweepPresentation.merge(
            existing: [], reclaimed: [found("2026-08-21_09-00-00", .deferredUntilUnlock)])

        let second = SweepPresentation.merge(
            existing: first.sessions,
            reclaimed: [found("2026-08-21_09-00-00", .deferredUntilUnlock)])

        XCTAssertEqual(second.sessions.count, 1)
    }

    func testASweepThatOnlyDeferredIsNotAWarning() {
        // The status line is the only channel this app has for a condition the
        // user must act on. Spending it on a phone that has not been unlocked
        // teaches people to read past it.
        let result = SweepPresentation.merge(
            existing: [], reclaimed: [found("2026-08-21_09-00-00", .deferredUntilUnlock)])

        XCTAssertEqual(result.severity, .neutral)
        XCTAssertEqual(
            result.status,
            "1 earlier session cannot be read until this phone is unlocked. Nothing was changed."
        )
    }

    func testASweepThatFoundBothCountsThemApart() {
        let result = SweepPresentation.merge(
            existing: [],
            reclaimed: [found("2026-08-20_09-00-00", .abandonmentRecorded),
                        found("2026-08-21_09-00-00", .deferredUntilUnlock)]
        )

        XCTAssertEqual(result.severity, .warning)
        XCTAssertEqual(
            result.status,
            "1 earlier session ended without closing and is kept as incomplete."
                + " 1 more cannot be read until this phone is unlocked."
        )
    }

    // MARK: - A root nothing could read is not a phone with nothing to recover

    /// The last of the collapse defects in this file, and the widest: `[]`
    /// answered both "nothing to recover" and "could not look", and every
    /// caller downstream read it as the first.
    func testARootThatCannotBeListedIsNotAnEmptyPhone() throws {
        try makeSession("2026-08-21_10-00-00")
        try FileManager.default.setAttributes([.posixPermissions: 0], ofItemAtPath: root.path)
        defer { try? FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: root.path) }

        let swept = SessionRecovery.sweep(recordingsRoot: root, protectedDataAvailable: { true })

        XCTAssertEqual(swept.root, .unreadable("root_list_failed"))
        XCTAssertTrue(swept.sessions.isEmpty, "the listing failed, so there is nothing to have found")
    }

    func testARootThatCannotBeListedOnALockedPhoneDefersLikeEverythingElseOnIt() throws {
        try makeSession("2026-08-21_10-00-00")
        try FileManager.default.setAttributes([.posixPermissions: 0], ofItemAtPath: root.path)
        defer { try? FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: root.path) }

        let swept = SessionRecovery.sweep(recordingsRoot: root, protectedDataAvailable: { false })

        XCTAssertEqual(swept.root, .deferredUntilUnlock)
    }

    /// The false alarm this would otherwise raise on every first launch: an app
    /// that has never recorded has no root, and `contentsOfDirectory` against a
    /// path that is not there fails exactly as an unreadable one does.
    func testARootThatWasNeverCreatedIsAnOrdinaryEmptyPhone() throws {
        let fresh = root.appendingPathComponent("never-recorded")

        let swept = SessionRecovery.sweep(recordingsRoot: fresh, protectedDataAvailable: { true })

        XCTAssertEqual(swept.root, .listed)
        XCTAssertTrue(swept.sessions.isEmpty)
        XCTAssertNil(
            SweepPresentation.merge(existing: [], reclaimed: swept.sessions, root: swept.root).status,
            "a first launch put a notice on screen, which is how a real one stops being read"
        )
    }

    /// A locked phone cannot corroborate the existence check either, so the
    /// missing-root arm is reached only once the predicate has said the phone
    /// could have served the listing. Same ordering as `noTranscript`.
    func testAMissingRootOnALockedPhoneDefersRatherThanClaimingTheAppIsNew() {
        let fresh = root.appendingPathComponent("never-recorded")

        XCTAssertEqual(
            SessionRecovery.sweep(recordingsRoot: fresh, protectedDataAvailable: { false }).root,
            .deferredUntilUnlock
        )
    }

    func testARootThatListsIsSaidToHaveListed() throws {
        try makeSession("2026-08-21_10-00-00")

        let swept = SessionRecovery.sweep(recordingsRoot: root, protectedDataAvailable: { true })

        XCTAssertEqual(swept.root, .listed)
        XCTAssertEqual(swept.sessions.count, 1)
    }

    // MARK: - ...and what that becomes on screen

    func testAnUnreadableRootIsSaidOutLoudEvenThoughItFoundNothing() {
        let result = SweepPresentation.merge(existing: [], reclaimed: [], root: .unreadable("root_list_failed"))

        XCTAssertEqual(result.severity, .warning)
        XCTAssertEqual(result.status, "Could not check this phone for other earlier sessions. Nothing was changed.")
    }

    func testARootDeferredUntilUnlockIsNotAWarning() {
        let result = SweepPresentation.merge(existing: [], reclaimed: [], root: .deferredUntilUnlock)

        XCTAssertEqual(result.severity, .neutral, "a phone that has simply not been unlocked is not a problem")
        XCTAssertEqual(
            result.status,
            "This phone has not been unlocked, so it could not be checked for others. Nothing was changed."
        )
    }

    /// Composed, not substituted. A root that could not be listed still leaves
    /// whatever an earlier sweep carried in, and those findings are real —
    /// replacing them with the listing failure trades one silence for another.
    func testAFailedListingDoesNotEraseWhatAnEarlierSweepAlreadyFound() {
        let result = SweepPresentation.merge(
            existing: [found("2026-08-20_09-00-00", .abandonmentRecorded)],
            reclaimed: [],
            root: .unreadable("root_list_failed")
        )

        XCTAssertEqual(result.severity, .warning)
        XCTAssertEqual(
            result.status,
            "1 earlier session ended without closing and is kept as incomplete."
                + " Could not check this phone for other earlier sessions. Nothing was changed."
        )
        XCTAssertEqual(result.sessions.count, 1)
    }

    /// The convergence bug the `RootStatus` field very nearly introduced by
    /// itself.  `merge` drops carried deferrals on the assumption that the new
    /// sweep re-found everything still deferred — true when `[]` meant "listed
    /// and empty", false the moment a sweep can fail to list at all.  Without
    /// this, the unlock notification firing while the root is unreadable takes
    /// every deferred session off the screen and puts a one-line root condition
    /// in its place.
    func testAFailedListingDoesNotDropTheDeferralsAnEarlierSweepIsStillHolding() {
        let result = SweepPresentation.merge(
            existing: [found("2026-08-20_09-00-00", .deferredUntilUnlock)],
            reclaimed: [],
            root: .unreadable("root_list_failed")
        )

        XCTAssertEqual(
            result.sessions.map(\.sessionID),
            ["2026-08-20_09-00-00"],
            "a deferred session vanished from the screen because the sweep that should have re-found it could not look"
        )
        XCTAssertEqual(
            result.status,
            "1 earlier session cannot be read until this phone is unlocked. Nothing was changed."
                + " Could not check this phone for other earlier sessions. Nothing was changed."
        )
    }

    func testALockedRootAlsoKeepsTheDeferralsRatherThanForgettingThem() {
        let result = SweepPresentation.merge(
            existing: [found("2026-08-20_09-00-00", .deferredUntilUnlock)],
            reclaimed: [],
            root: .deferredUntilUnlock
        )

        XCTAssertEqual(result.sessions.count, 1)
        XCTAssertEqual(result.severity, .neutral)
    }

    /// The other half: when the root *did* list, a carried deferral that the new
    /// sweep did not re-find has genuinely resolved and must not be kept, or the
    /// list grows forever and never converges.
    func testAListedRootStillDropsADeferralThatHasSinceResolved() {
        let result = SweepPresentation.merge(
            existing: [found("2026-08-20_09-00-00", .deferredUntilUnlock)],
            reclaimed: [],
            root: .listed
        )

        XCTAssertTrue(result.sessions.isEmpty, "a resolved deferral stayed on screen forever")
        XCTAssertNil(result.status)
    }

    /// A neutral root condition must not downgrade a warning about sessions
    /// that genuinely need attention.
    func testANeutralRootConditionDoesNotSoftenAWarningAboutRealSessions() {
        let result = SweepPresentation.merge(
            existing: [found("2026-08-20_09-00-00", .abandonmentRecorded)],
            reclaimed: [],
            root: .deferredUntilUnlock
        )

        XCTAssertEqual(result.severity, .warning)
    }

    func testAnEmptySweepSaysNothingRatherThanSayingNothingLoudly() {
        let result = SweepPresentation.merge(existing: [], reclaimed: [])

        XCTAssertNil(result.status, "a status of \"\" would still overwrite whatever was on screen")
        XCTAssertTrue(result.sessions.isEmpty)
    }

}

/// The overload that exists because the call site used to answer "the app
/// cannot open its own container" with a bare `return`.
final class SweepRootResolutionTests: XCTestCase {
    private struct Unopenable: Error {}

    func testARootThatCannotBeOpenedIsAConditionAndNotAnEmptyPhone() {
        let result = SessionRecovery.sweep(
            resolveRoot: { throw Unopenable() },
            protectedDataAvailable: { true }
        )

        XCTAssertEqual(result.root, .unreadable("root_unavailable"))
        XCTAssertTrue(result.sessions.isEmpty)
    }

    func testTheConditionReachesTheUserRatherThanStoppingAtTheResult() {
        let result = SweepPresentation.merge(
            existing: [],
            reclaimed: [],
            root: SessionRecovery.sweep(
                resolveRoot: { throw Unopenable() },
                protectedDataAvailable: { true }
            ).root
        )

        XCTAssertEqual(
            result.status,
            "Could not check this phone for other earlier sessions. Nothing was changed."
        )
        XCTAssertEqual(result.severity, .warning)
    }

    func testAResolvableRootStillSweepsIt() throws {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent("sweep-resolve-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }

        let result = SessionRecovery.sweep(
            resolveRoot: { root },
            protectedDataAvailable: { true }
        )

        XCTAssertEqual(result.root, .listed)
    }
}
