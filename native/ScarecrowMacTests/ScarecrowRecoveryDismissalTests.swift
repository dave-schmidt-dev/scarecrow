import Foundation
import XCTest
@testable import ScarecrowMac

/// The Capture banner's dismissal, and a dead capture with no audio at all.
@MainActor
final class ScarecrowRecoveryDismissalTests: XCTestCase {
    private var root: URL!
    private var suite: String!
    private var defaults: UserDefaults!

    override func setUpWithError() throws {
        root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        suite = "ScarecrowRecoveryDismissalTests.\(UUID().uuidString)"
        defaults = UserDefaults(suiteName: suite)
    }

    override func tearDown() {
        if let root { try? FileManager.default.removeItem(at: root) }
        if let suite, let defaults { ScarecrowTestSuite.remove(defaults, suite: suite) }
    }

    private func row(_ name: String, _ state: ScarecrowMacRecordingRow.ProcessingState = .interruptedRecordingManual,
                     _ disposition: ScarecrowMacRecordingRow.RecoveryDisposition = .nativeResume) -> ScarecrowMacRecordingRow {
        .init(id: name, canonicalDirectoryName: name, recordedAt: Date(timeIntervalSince1970: 0),
              source: .local, byteCount: nil, location: .mac, transferBadge: nil, enabledActions: [],
              audioURL: URL(fileURLWithPath: "/synthetic/\(name)/audio.wav"),
              processingState: state, recoveryDisposition: disposition)
    }

    // MARK: Dismissal

    func testDismissalHidesTheSameSetAndAnySubsetOfIt() {
        var dismissal = ScarecrowRecoveryNoticeDismissal()
        XCTAssertFalse(dismissal.hides(["a", "b"]))
        dismissal.dismiss(["a", "b", "c"])
        XCTAssertTrue(dismissal.hides(["a", "b", "c"]))
        XCTAssertTrue(dismissal.hides(["b"]), "Trashing or recovering one never brings the banner back")
        XCTAssertFalse(dismissal.hides(["a", "d"]), "A new interrupted recording does")
        XCTAssertFalse(dismissal.hides([]), "Nothing to hide")
    }

    func testDismissalKeepsTheNewestIdsWhenItGrowsPastItsLimit() {
        var dismissal = ScarecrowRecoveryNoticeDismissal()
        let names = (0..<(ScarecrowRecoveryNoticeDismissal.limit + 20)).map { String(format: "2026-10-01_%06d", $0) }
        dismissal.dismiss(Set(names))
        XCTAssertEqual(dismissal.dismissedIDs.count, ScarecrowRecoveryNoticeDismissal.limit)
        XCTAssertTrue(dismissal.dismissedIDs.contains(names.last!))
        XCTAssertFalse(dismissal.dismissedIDs.contains(names.first!))
    }

    func testStorePersistsPerLibraryFolder() {
        let other = root.appendingPathComponent("other")
        let store = ScarecrowRecoveryNoticeDismissalStore(defaults: defaults, root: root)
        XCTAssertEqual(store.load(), .init())
        store.save(.init(dismissedIDs: ["x"]))
        XCTAssertEqual(ScarecrowRecoveryNoticeDismissalStore(defaults: defaults, root: root).load().dismissedIDs, ["x"])
        XCTAssertEqual(ScarecrowRecoveryNoticeDismissalStore(defaults: defaults, root: other).load(), .init())
    }

    func testLibraryDismissalSurvivesRelaunchAndReturnsOnlyForANewRecording() {
        let first = row("2026-10-16_11-03-44"), second = row("2026-10-17_16-30-19")
        let complete = row("2026-10-18_09-00-00", .complete, .none)
        let library = ScarecrowMacRecordingsViewModel(
            recordingsDirectory: root, initialRows: [first, second, complete], defaults: defaults)
        XCTAssertEqual(library.recoveryNoticeIDs, [first.id, second.id])
        XCTAssertFalse(library.isRecoveryNoticeDismissed)

        library.dismissRecoveryNotice()
        XCTAssertTrue(library.isRecoveryNoticeDismissed)

        let relaunched = ScarecrowMacRecordingsViewModel(
            recordingsDirectory: root, initialRows: [first, second, complete], defaults: defaults)
        XCTAssertTrue(relaunched.isRecoveryNoticeDismissed, "Persisted across launches")
        let afterRecovery = ScarecrowMacRecordingsViewModel(
            recordingsDirectory: root, initialRows: [first, complete], defaults: defaults)
        XCTAssertTrue(afterRecovery.isRecoveryNoticeDismissed, "Fewer interrupted recordings stays hidden")
        let afterNewInterruption = ScarecrowMacRecordingsViewModel(
            recordingsDirectory: root, initialRows: [first, second, row("2026-10-21_09-00-00")], defaults: defaults)
        XCTAssertFalse(afterNewInterruption.isRecoveryNoticeDismissed, "A new interrupted recording shows it again")
        XCTAssertFalse(ScarecrowMacRecordingsViewModel(
            recordingsDirectory: root.appendingPathComponent("elsewhere"), initialRows: [first], defaults: defaults)
            .isRecoveryNoticeDismissed, "Dismissal belongs to its library folder")
    }

    func testReconfigureLoadsTheOtherFoldersDismissal() {
        let other = root.appendingPathComponent("other")
        ScarecrowRecoveryNoticeDismissalStore(defaults: defaults, root: other).save(.init(dismissedIDs: ["a"]))
        let library = ScarecrowMacRecordingsViewModel(recordingsDirectory: root, defaults: defaults)
        XCTAssertEqual(library.recoveryNoticeDismissal, .init())
        library.reconfigure(recordingsDirectory: other)
        XCTAssertEqual(library.recoveryNoticeDismissal.dismissedIDs, ["a"])
    }

    // MARK: No audio at all

    private func session(_ name: String, files: [String: Data], marker: String? = #"{"owner":"local-capture","start":"2026-10-19T11:38:41"}"#) throws -> URL {
        let url = root.appendingPathComponent(name)
        try FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        for (file, data) in files { try data.write(to: url.appendingPathComponent(file)) }
        if let marker { try Data(marker.utf8).write(to: url.appendingPathComponent(".active")) }
        return url
    }

    private let header = Data(#"{"type": "session_start", "schema_version": 1}"#.utf8 + [10])

    private func load(_ name: String) throws -> ScarecrowMacRecordingRow {
        try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: root).load().first { $0.id == name })
    }

    func testDeadCaptureWithNoAudioIsUnrecoverableButCanMoveToTrash() throws {
        let name = "2026-10-19_11-38-41"
        _ = try session(name, files: ["transcript.jsonl": header, ".recording_document.lock": Data()])
        let row = try load(name)

        guard case .noRecoverableAudio(let reason) = row.recoveryDisposition else {
            return XCTFail("Expected no recoverable audio, got \(row.recoveryDisposition)")
        }
        XCTAssertTrue(reason.contains("nothing to recover"))
        XCTAssertTrue(row.needsRecovery, "Still listed under Needs recovery")
        XCTAssertEqual(row.enabledActions, [.trash], "No Recover; only the recoverable Move to Trash")
        XCTAssertNil(ScarecrowMacRecordingsViewModel.trashUnavailableReason(row))
    }

    func testAnyAudioOrProtectedEvidenceKeepsTheRecordingRecoverableOrProtected() throws {
        let cases: [(String, [String: Data])] = [
            ("2026-10-19_11-00-01", ["audio.wav": Data("x".utf8)]),
            ("2026-10-19_11-00-02", ["audio.wav.incomplete": Data()]),
            ("2026-10-19_11-00-03", [".audio_sys.wav.0123.tmp": Data("x".utf8)]),
            ("2026-10-19_11-00-04", ["aec_near_input.wav": Data("x".utf8)]),
            ("2026-10-19_11-00-05", [".native-pipeline.json": Data("{}".utf8)]),
        ]
        for (name, extra) in cases {
            _ = try session(name, files: ["transcript.jsonl": header].merging(extra) { $1 })
            XCTAssertFalse(try load(name).recoveryDisposition.isNoRecoverableAudio, name)
        }
    }

    func testMarkersThatAreNotAnEmptyLocalCaptureAreNeverOfferedTrash() throws {
        let cases: [(String, String?)] = [
            ("2026-10-20_09-00-01", #"{"owner":"local-capture","phase":"recorded"}"#),
            ("2026-10-20_09-00-02", #"{"owner":"native-import-supervisor"}"#),
            ("2026-10-20_09-00-03", "{not json"),
            ("2026-10-20_09-00-04", #"{"owner":"local-capture","pid":\#(ProcessInfo.processInfo.processIdentifier)}"#),
        ]
        for (name, marker) in cases {
            _ = try session(name, files: ["transcript.jsonl": header], marker: marker)
            let row = try load(name)
            XCTAssertFalse(row.recoveryDisposition.isNoRecoverableAudio, name)
            XCTAssertFalse(row.enabledActions.contains(.trash), name)
        }
    }

    func testBannerSaysNothingToRecoverForAudiolessRowsWithoutPromisingRecover() {
        let empty = row("2026-10-19_11-38-41", .interruptedRecordingManual, .noRecoverableAudio(reason: "none"))
        let resumable = row("2026-10-17_16-30-19", .interruptedRecording, .nativeResume)
        let alone = ScarecrowLegacyRecoveryNotice.catalogNotice(for: [empty])
        XCTAssertEqual(alone?.count, 1)
        XCTAssertEqual(alone?.message, "1 interrupted recording has no audio to recover. Open Recordings to move it to Trash.")
        XCTAssertFalse(alone?.message.contains("Recover") == true)
        let mixed = ScarecrowLegacyRecoveryNotice.catalogNotice(for: [empty, resumable, row("2026-10-16_11-03-44")])
        XCTAssertEqual(mixed?.count, 3)
        XCTAssertEqual(mixed?.message,
                       "2 recordings were interrupted before they finished. Open Recordings and choose Recover to process them. "
                       + "1 interrupted recording has no audio to recover. Open Recordings to move it to Trash.")
    }

    func testTrashIsOfferedOnlyToCompleteRowsAndAudiolessInterruptedOnes() {
        let interrupted = row("2026-10-16_11-03-44")
        XCTAssertNotNil(ScarecrowMacRecordingsViewModel.trashUnavailableReason(interrupted))
        var empty = row("2026-10-19_11-38-41", .interruptedRecordingManual, .noRecoverableAudio(reason: "none"))
        XCTAssertNotNil(ScarecrowMacRecordingsViewModel.trashUnavailableReason(empty), "The catalog grants .trash")
        empty = .init(id: empty.id, canonicalDirectoryName: empty.canonicalDirectoryName, recordedAt: empty.recordedAt,
                      source: .local, byteCount: nil, location: .mac, transferBadge: nil, enabledActions: [.trash],
                      audioURL: empty.audioURL, processingState: .interruptedRecordingManual,
                      recoveryDisposition: .noRecoverableAudio(reason: "none"))
        XCTAssertNil(ScarecrowMacRecordingsViewModel.trashUnavailableReason(empty))
    }

    // MARK: Interrupted with audio

    func testDeadCaptureWithAudioIsTrashableWithoutLosingRecovery() throws {
        let name = "2026-10-22_08-00-00"
        _ = try session(name, files: ["transcript.jsonl": header, "audio_mic.wav.incomplete": Data("x".utf8),
                                      "audio_sys.wav.incomplete": Data("y".utf8)])
        let row = try load(name)

        XCTAssertEqual(row.processingState, .interruptedRecordingManual)
        XCTAssertEqual(row.recoveryDisposition, .nativeResume)
        XCTAssertEqual(row.enabledActions, [.recover, .reprocess, .trash], "Recover stays; Trash is added")
        XCTAssertTrue(row.isInterruptedUnrecoveredCapture)
        XCTAssertNil(ScarecrowMacRecordingsViewModel.trashUnavailableReason(row))
    }

    func testTrashIsNotOfferedWhenTheProofIsMissingOrTheOwnerIsLive() throws {
        let live = #"{"owner":"local-capture","pid":\#(ProcessInfo.processInfo.processIdentifier)}"#
        let cases: [(String, [String: Data], String?)] = [
            ("2026-10-22_08-01-00", ["transcript.jsonl": header, "audio.wav": Data("x".utf8),
                                     ".native-pipeline.json": Data("{}".utf8)],
             #"{"owner":"local-capture"}"#),
            ("2026-10-22_08-02-00", ["audio.wav": Data("x".utf8)], #"{"owner":"local-capture"}"#),
            ("2026-10-22_08-03-00", ["transcript.jsonl": header, "audio.wav": Data("x".utf8)], live),
            ("2026-10-22_08-04-00", ["transcript.jsonl": header, "audio.wav": Data("x".utf8)],
             #"{"owner":"local-capture","phase":"recorded"}"#),
            ("2026-10-22_08-05-00", ["transcript.jsonl": header, "audio.wav": Data("x".utf8)], "{not json"),
        ]
        for (name, files, marker) in cases {
            _ = try session(name, files: files, marker: marker)
            let row = try load(name)
            XCTAssertFalse(row.isInterruptedUnrecoveredCapture, name)
            XCTAssertFalse(row.enabledActions.contains(.trash), name)
            XCTAssertNotNil(ScarecrowMacRecordingsViewModel.trashUnavailableReason(row), name)
        }
    }

    func testActiveAndProcessingRowsKeepTheirTrashRefusal() {
        for state in [ScarecrowMacRecordingRow.ProcessingState.active, .processing, .awaitingDecision] {
            let granted = ScarecrowMacRecordingRow(
                id: "x", canonicalDirectoryName: "x", recordedAt: Date(timeIntervalSince1970: 0), source: .local,
                byteCount: nil, location: .mac, transferBadge: nil, enabledActions: [.trash],
                audioURL: URL(fileURLWithPath: "/synthetic/x/audio.wav"), processingState: state,
                recoveryDisposition: .nativeResume)
            XCTAssertFalse(granted.isInterruptedUnrecoveredCapture, "\(state)")
            XCTAssertNotNil(ScarecrowMacRecordingsViewModel.trashUnavailableReason(granted), "\(state)")
        }
    }

    func testConfirmationNamesAnUnrecoveredInterruptedRecordingAndRestoreFromTrash() {
        let interrupted = ScarecrowMacRecordingRow(
            id: "x", canonicalDirectoryName: "x", recordedAt: Date(timeIntervalSince1970: 0), source: .local,
            byteCount: nil, location: .mac, transferBadge: nil, enabledActions: [.recover, .reprocess, .trash],
            audioURL: URL(fileURLWithPath: "/synthetic/x/audio.wav"), processingState: .interruptedRecordingManual,
            recoveryDisposition: .nativeResume)
        let message = ScarecrowMacRecordingsViewModel.trashConfirmationMessage(for: interrupted)
        XCTAssertTrue(message.contains("interrupted recording that was never recovered"), message)
        XCTAssertTrue(message.contains("restore it from Trash"), message)
        let complete = row("2026-10-18_09-00-00", .complete, .none)
        XCTAssertEqual(ScarecrowMacRecordingsViewModel.trashConfirmationMessage(for: complete),
                       "The recording can be recovered from Trash. Recordings still being captured cannot be moved.")
        XCTAssertEqual(ScarecrowMacRecordingsViewModel.trashConfirmationMessage(for: nil),
                       ScarecrowMacRecordingsViewModel.trashConfirmationMessage(for: complete))
        let phone = ScarecrowMacRecordingRow(
            id: "phone", canonicalDirectoryName: "phone", recordedAt: Date(), source: .phone,
            byteCount: nil, location: .mac, transferBadge: .received,
            phoneImportReceiptSHA256: String(repeating: "a", count: 64), enabledActions: [.trash],
            audioURL: URL(fileURLWithPath: "/synthetic/phone/audio.wav"),
            processingState: .interrupted,
            recoveryDisposition: .phoneImportResume(
                directory: "phone", pairID: "pair", intentID: "intent", intentDigest: String(repeating: "b", count: 64)))
        XCTAssertTrue(phone.isTrashableInterruptedPhoneImport)
        XCTAssertNil(ScarecrowMacRecordingsViewModel.trashUnavailableReason(phone))
        XCTAssertEqual(ScarecrowMacRecordingsViewModel.trashConfirmationMessage(for: phone),
                       "Move this received iPhone recording to Trash? You can restore it from Finder.")
    }
}
