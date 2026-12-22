import Foundation
import XCTest
@testable import ScarecrowMac

/// Scanner answers must not depend on where the layout keeps a recording's
/// state files, and a mid-migration recording is refused or marked unavailable
/// everywhere rather than treated as empty, complete or missing.
final class ScarecrowSessionLayoutScannerTests: XCTestCase {
    private var root: URL!

    override func setUpWithError() throws {
        root = try temporaryDirectory(for: self)
    }

    // MARK: Fixtures

    private func le32(_ value: Int) -> [UInt8] {
        (0..<4).map { UInt8(truncatingIfNeeded: value >> (8 * $0)) }
    }

    /// Mono 16-bit 48 kHz WAV whose header matches its payload exactly.
    private func closedWAV(seconds: Double) -> Data {
        let payload = Int(seconds * 48_000) * 2
        var bytes = Array("RIFF".utf8) + le32(36 + payload) + Array("WAVE".utf8)
        bytes += Array("fmt ".utf8) + le32(16) + [1, 0, 1, 0] + le32(48_000) + le32(96_000) + [2, 0, 16, 0]
        bytes += Array("data".utf8) + le32(payload)
        bytes += (0..<payload).map { UInt8(truncatingIfNeeded: $0 % 251) }
        return Data(bytes)
    }

    /// One recognized speech line, the minimum transcript projection.
    private func transcript() -> Data {
        Data(#"{"type": "transcript", "text": "hello there"}"#.utf8 + [0x0A])
    }

    /// Creates a recording directory, with the hidden state directory when `hidden`.
    private func makeRecording(_ name: String, hidden: Bool) throws -> URL {
        let recording = root.appendingPathComponent(name, isDirectory: true)
        try FileManager.default.createDirectory(at: recording, withIntermediateDirectories: true)
        if hidden {
            try FileManager.default.createDirectory(
                at: recording.appendingPathComponent(ScarecrowSessionLayout.stateDirectoryName, isDirectory: true),
                withIntermediateDirectories: false)
        }
        return recording
    }

    /// Where a recording's state files live under the layout under test.
    private func stateTarget(for recording: URL, hidden: Bool) -> URL {
        hidden
            ? recording.appendingPathComponent(ScarecrowSessionLayout.stateDirectoryName, isDirectory: true)
            : recording
    }

    /// A finished recording holding state files, a dot-prefixed staging file and
    /// orphan support audio, arranged flat or inside the state directory.
    private func makeStagingFixture(_ name: String, hidden: Bool) throws -> URL {
        let recording = try makeRecording(name, hidden: hidden)
        let state = stateTarget(for: recording, hidden: hidden)
        try transcript().write(to: recording.appendingPathComponent("transcript.jsonl"))
        try closedWAV(seconds: 2).write(to: recording.appendingPathComponent("audio.wav"))
        try Data("{}".utf8).write(
            to: state.appendingPathComponent(ScarecrowSessionLayout.StateFile.speakers.rawValue))
        try Data("lock".utf8).write(
            to: state.appendingPathComponent(ScarecrowSessionLayout.StateFile.recordingDocumentLock.rawValue))
        try Data("{}".utf8).write(to: state.appendingPathComponent(
            ScarecrowSessionLayout.StateFile.nativePipeline.rawValue + ".partial"))
        try closedWAV(seconds: 1).write(to: state.appendingPathComponent("aec_near_input.wav"))
        try Data("{}".utf8).write(to: state.appendingPathComponent("aec_near_input.provenance.jsonl"))
        return recording
    }

    /// A finished recording with nothing staged: transcript, capture audio, one state file.
    private func makeCleanFixture(_ name: String, hidden: Bool) throws -> URL {
        let recording = try makeRecording(name, hidden: hidden)
        try transcript().write(to: recording.appendingPathComponent("transcript.jsonl"))
        try closedWAV(seconds: 2).write(to: recording.appendingPathComponent("audio.wav"))
        try Data("{}".utf8).write(
            to: stateTarget(for: recording, hidden: hidden)
                .appendingPathComponent(ScarecrowSessionLayout.StateFile.speakers.rawValue))
        return recording
    }

    /// Marks a recording's state directory as mid-migration.
    private func makeTransition(_ recording: URL) throws {
        try Data("moving".utf8).write(
            to: recording.appendingPathComponent(ScarecrowSessionLayout.transitionMarkerName))
    }

    // MARK: Catalog

    func testCatalogRowsMatchBetweenFlatAndHiddenLayouts() throws {
        let flat = try makeStagingFixture("2026-11-11_10-00-00", hidden: false)
        let hidden = try makeStagingFixture("2026-11-11_10-00-01", hidden: true)
        let rows = try ScarecrowMacRecordingCatalog(recordingsDirectory: root).load()
        let flatRow = try XCTUnwrap(rows.first { $0.id == flat.lastPathComponent })
        let hiddenRow = try XCTUnwrap(rows.first { $0.id == hidden.lastPathComponent })
        XCTAssertEqual(flatRow.processingState, .complete)
        XCTAssertEqual(hiddenRow.processingState, .complete)
        XCTAssertEqual(flatRow.recoveryDisposition, .none)
        XCTAssertEqual(hiddenRow.recoveryDisposition, .none)
        XCTAssertEqual(flatRow.enabledActions, hiddenRow.enabledActions)
        XCTAssertNotNil(hiddenRow.byteCount)
        XCTAssertEqual(flatRow.byteCount, hiddenRow.byteCount,
                       "State files count toward the recording's size in either layout")
        XCTAssertEqual(flatRow.audioInventory.unavailableReason,
                       hiddenRow.audioInventory.unavailableReason)
    }

    /// A recovered recording keeps the turn journal's marker, which says nothing about its audio.
    func testRecoveredRecordingWithAnUnfinalizedTurnJournalIsListedAndPlayable() throws {
        for (name, hidden) in [("2026-11-11_15-00-00", false), ("2026-11-11_15-00-01", true)] {
            let recording = try makeCleanFixture(name, hidden: hidden)
            try Data("writer active\n".utf8).write(to: stateTarget(for: recording, hidden: hidden)
                .appendingPathComponent(
                    ScarecrowSessionLayout.StateFile.archiveTurnSpansIncomplete.rawValue))
            let rows = try ScarecrowMacRecordingCatalog(recordingsDirectory: root).load()
            let row = try XCTUnwrap(rows.first { $0.id == name })
            XCTAssertEqual(row.processingState, .complete)
            XCTAssertNil(row.audioInventory.unavailableReason)
            let read = try ScarecrowRecordingArchiveOperations.AudioRead(
                root: root, session: recording, inventory: row.audioInventory)
            read.lease.close()
        }
    }

    func testCatalogHidesARecordingWithAnUnfinishedAudioMarkerInEitherLayout() throws {
        for (name, hidden) in [("2026-11-11_15-30-00", false), ("2026-11-11_15-30-01", true)] {
            let recording = try makeCleanFixture(name, hidden: hidden)
            try Data().write(to: stateTarget(for: recording, hidden: hidden)
                .appendingPathComponent("audio.wav.incomplete"))
            let rows = try ScarecrowMacRecordingCatalog(recordingsDirectory: root).load()
            XCTAssertFalse(rows.contains { $0.id == name })
        }
    }

    func testTransitionRecordingIsUnavailableInTheCatalog() throws {
        let recording = try makeCleanFixture("2026-11-11_16-00-00", hidden: false)
        try makeTransition(recording)
        let row = try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: root).load().first)
        XCTAssertEqual(row.processingState, .interruptedRecordingManual)
        guard case .unavailable = row.recoveryDisposition else {
            return XCTFail("Expected an unavailable disposition, got \(row.recoveryDisposition)")
        }
        XCTAssertTrue(row.enabledActions.isEmpty)
        XCTAssertNil(row.byteCount)
        XCTAssertFalse(row.needsRecovery)
    }

    // MARK: Audio inventory

    func testAudioInventoryMatchesBetweenLayouts() throws {
        let flat = try makeStagingFixture("2026-11-11_10-30-00", hidden: false)
        let hidden = try makeStagingFixture("2026-11-11_10-30-01", hidden: true)
        let flatInventory = ScarecrowMacRecordingAudioInventory.scan(session: flat, libraryRoot: root)
        let hiddenInventory = ScarecrowMacRecordingAudioInventory.scan(session: hidden, libraryRoot: root)
        // The orphan support audio is seen in the state directory too, so both
        // layouts fail the registry check rather than the staging-name check.
        XCTAssertEqual(flatInventory.unavailableReason, "Recording audio inventory is unavailable.")
        XCTAssertEqual(flatInventory, hiddenInventory)
    }

    func testCleanRecordingInventoryIsAvailableInEitherLayout() throws {
        let flat = try makeCleanFixture("2026-11-11_11-00-00", hidden: false)
        let hidden = try makeCleanFixture("2026-11-11_11-00-01", hidden: true)
        for recording in [flat, hidden] {
            let inventory = ScarecrowMacRecordingAudioInventory.scan(session: recording, libraryRoot: root)
            XCTAssertNil(inventory.unavailableReason)
            XCTAssertEqual(inventory.channels.map(\.name), ["mic"])
            let segments = inventory.channels.flatMap(\.segments)
            XCTAssertEqual(segments.map(\.number), [1])
            XCTAssertEqual(try XCTUnwrap(segments.first).duration ?? 0, 2, accuracy: 0.01)
        }
    }

    // MARK: Empty capture

    func testEmptyCaptureCheckCountsStateDirectoryEntries() throws {
        let emptyFlat = try makeRecording("2026-11-11_12-00-00", hidden: false)
        try transcript().write(to: emptyFlat.appendingPathComponent("transcript.jsonl"))
        XCTAssertTrue(ScarecrowMacRecordingCatalog.hasNoAudioFiles(in: emptyFlat))

        let emptyHidden = try makeRecording("2026-11-11_12-00-01", hidden: true)
        try transcript().write(to: emptyHidden.appendingPathComponent("transcript.jsonl"))
        XCTAssertTrue(ScarecrowMacRecordingCatalog.hasNoAudioFiles(in: emptyHidden))

        // Support audio is state content: it must keep a hidden recording off
        // the empty-capture path exactly as it does a flat one.
        let flat = try makeRecording("2026-11-11_12-02-00", hidden: false)
        try transcript().write(to: flat.appendingPathComponent("transcript.jsonl"))
        try closedWAV(seconds: 1).write(to: flat.appendingPathComponent("aec_near_input.wav"))
        XCTAssertFalse(ScarecrowMacRecordingCatalog.hasNoAudioFiles(in: flat))

        let hidden = try makeRecording("2026-11-11_12-02-01", hidden: true)
        try transcript().write(to: hidden.appendingPathComponent("transcript.jsonl"))
        try closedWAV(seconds: 1).write(
            to: stateTarget(for: hidden, hidden: true).appendingPathComponent("aec_near_input.wav"))
        XCTAssertFalse(ScarecrowMacRecordingCatalog.hasNoAudioFiles(in: hidden),
                       "State-directory audio keeps a hidden recording deletable-never")
    }

    // MARK: Recovery evidence

    func testRecoveryEvidenceMatchesBetweenLayouts() throws {
        let flat = try makeStagingFixture("2026-11-11_13-30-00", hidden: false)
        let hidden = try makeStagingFixture("2026-11-11_13-30-01", hidden: true)
        let flatEvidence = ScarecrowRecoveryEvidence.read(session: flat)
        let hiddenEvidence = ScarecrowRecoveryEvidence.read(session: hidden)
        XCTAssertNil(flatEvidence.unavailableReason)
        XCTAssertNil(hiddenEvidence.unavailableReason)
        XCTAssertEqual(flatEvidence.sources.map(\.channel), ["mic"])
        XCTAssertEqual(hiddenEvidence.sources.map(\.channel), ["mic"])
        XCTAssertEqual(flatEvidence.sources.flatMap { $0.segments.map { $0.info.duration } },
                       hiddenEvidence.sources.flatMap { $0.segments.map { $0.info.duration } })
        XCTAssertEqual(flatEvidence.sources.flatMap { $0.segments.map(\.unfinalized) },
                       hiddenEvidence.sources.flatMap { $0.segments.map(\.unfinalized) })
        XCTAssertEqual(flatEvidence.unreadableAudioFiles, hiddenEvidence.unreadableAudioFiles)
        XCTAssertEqual(flatEvidence.transcript?.speechLines, hiddenEvidence.transcript?.speechLines)
    }

    func testDurableWAVLayoutMatchesBetweenLayouts() throws {
        let flat = try makeStagingFixture("2026-11-11_13-45-00", hidden: false)
        let hidden = try makeStagingFixture("2026-11-11_13-45-01", hidden: true)
        XCTAssertEqual(ScarecrowMacRecoveryCaptureEvidence.durableWAVLayout(in: flat),
                       ScarecrowMacRecoveryCaptureEvidence.durableWAVLayout(in: hidden))
    }

    // MARK: Archive admission

    func testArchiveAdmissionIsRefusedForStagingFilesInEitherLayout() throws {
        let flat = try makeStagingFixture("2026-11-11_13-00-00", hidden: false)
        let hidden = try makeStagingFixture("2026-11-11_13-00-01", hidden: true)
        for recording in [flat, hidden] {
            XCTAssertThrowsError(try ScarecrowRecordingArchiveOperations.AudioRead(
                root: root, session: recording, inventory: .init())) { error in
                guard case ScarecrowMacShareExporterError.invalidSource = error else {
                    return XCTFail("Expected invalidSource, got \(error)")
                }
            }
        }
    }

    func testArchiveAdmissionAcceptsCleanRecordingsInEitherLayout() throws {
        let flat = try makeCleanFixture("2026-11-11_14-00-00", hidden: false)
        let hidden = try makeCleanFixture("2026-11-11_14-00-01", hidden: true)
        for recording in [flat, hidden] {
            let read = try ScarecrowRecordingArchiveOperations.AudioRead(
                root: root, session: recording,
                inventory: ScarecrowMacRecordingAudioInventory.scan(session: recording, libraryRoot: root))
            read.lease.close()
        }
    }

    // MARK: Mid-migration recordings

    func testTransitionRecordingIsRefusedInEveryScanner() throws {
        let recording = try makeCleanFixture("2026-11-11_17-00-00", hidden: false)
        try makeTransition(recording)

        let inventory = ScarecrowMacRecordingAudioInventory.scan(session: recording, libraryRoot: root)
        XCTAssertNotNil(inventory.unavailableReason)

        XCTAssertFalse(ScarecrowMacRecordingCatalog.hasNoAudioFiles(in: recording),
                       "A mid-migration recording is never empty-capture deletable")

        let evidence = ScarecrowRecoveryEvidence.read(session: recording)
        XCTAssertNotNil(evidence.unavailableReason)
        XCTAssertTrue(evidence.sources.isEmpty)

        XCTAssertNil(ScarecrowMacRecoveryCaptureEvidence.durableWAVLayout(in: recording))

        XCTAssertThrowsError(try ScarecrowRecordingArchiveOperations.AudioRead(
            root: root, session: recording, inventory: .init()))

        XCTAssertThrowsError(try ScarecrowTrashRecoveryLocator.sourceIdentity(recording))
    }

    // MARK: Trash recovery locator

    func testTrashLocatorExcludesTheDocumentLockInEitherLayout() throws {
        // The manifest records paths relative to the recording, so the digest
        // legitimately differs between layouts; the matching answer is that the
        // scan succeeds and the lock never changes it.
        for hidden in [false, true] {
            let recording = try makeCleanFixture(
                hidden ? "2026-11-11_19-00-01" : "2026-11-11_19-00-00", hidden: hidden)
            let lock = stateTarget(for: recording, hidden: hidden)
                .appendingPathComponent(ScarecrowSessionLayout.StateFile.recordingDocumentLock.rawValue)
            try Data("lock-one".utf8).write(to: lock)
            let first = try ScarecrowTrashRecoveryLocator.sourceIdentity(recording)
            try Data("lock-two".utf8).write(to: lock)
            let second = try ScarecrowTrashRecoveryLocator.sourceIdentity(recording)
            XCTAssertEqual(first.digest, second.digest,
                           "The document lock is excluded in both its flat and hidden forms")
        }
    }

    // MARK: Import marker guard

    /// One owned completed-import marker, as the import supervisor writes it.
    private func makeMarker() throws -> (Data, String) {
        let token = UUID().uuidString.lowercased()
        let data = try JSONSerialization.data(withJSONObject: [
            "owner": "native-import-supervisor", "phase": "native-import-processing", "token": token,
        ])
        return (data, token)
    }

    private func markerExists(in recording: URL) -> Bool {
        FileManager.default.fileExists(atPath: recording.appendingPathComponent(".active").path)
    }

    func testImportMarkerGuardReadsThroughTheLayout() throws {
        let recovery = ScarecrowImportMarkerRecovery(recordingsDirectory: root)

        // Control: nothing protected, so the completed marker is removed.
        let plain = try makeRecording("2026-11-11_18-00-00", hidden: false)
        let (plainData, plainToken) = try makeMarker()
        try plainData.write(to: plain.appendingPathComponent(".active"))
        recovery.clearCompletedMarker(in: plain, ownedToken: plainToken)
        XCTAssertFalse(markerExists(in: plain))

        // Flat protected evidence retains the marker.
        let flat = try makeRecording("2026-11-11_18-01-00", hidden: false)
        let (flatData, flatToken) = try makeMarker()
        try flatData.write(to: flat.appendingPathComponent(".active"))
        try Data("{}".utf8).write(to: flat.appendingPathComponent(
            ScarecrowSessionLayout.StateFile.nativePipeline.rawValue))
        recovery.clearCompletedMarker(in: flat, ownedToken: flatToken)
        XCTAssertTrue(markerExists(in: flat))

        // Hidden protected evidence retains the marker the same way.
        let hidden = try makeRecording("2026-11-11_18-02-00", hidden: true)
        let (hiddenData, hiddenToken) = try makeMarker()
        try hiddenData.write(to: hidden.appendingPathComponent(".active"))
        try Data("{}".utf8).write(to: stateTarget(for: hidden, hidden: true).appendingPathComponent(
            ScarecrowSessionLayout.StateFile.nativePipeline.rawValue))
        recovery.clearCompletedMarker(in: hidden, ownedToken: hiddenToken)
        XCTAssertTrue(markerExists(in: hidden))

        // A mid-migration recording keeps its marker.
        let moving = try makeRecording("2026-11-11_18-03-00", hidden: false)
        let (movingData, movingToken) = try makeMarker()
        try movingData.write(to: moving.appendingPathComponent(".active"))
        try makeTransition(moving)
        recovery.clearCompletedMarker(in: moving, ownedToken: movingToken)
        XCTAssertTrue(markerExists(in: moving))
    }
}
