import Foundation
import CryptoKit
import Darwin
import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowRecordingTrashTests: XCTestCase {
    func testTrashRecoveryIsVisibleInListAndOnlyItsOwnDetail() {
        let notice = ScarecrowRecordingTrash.Pending(
            id: "pending", address: "interrupted-move", detail: "", state: "prepared",
            finalOutcome: nil, record: nil)
        XCTAssertTrue(notice.isVisible(for: nil))
        XCTAssertTrue(notice.isVisible(for: "interrupted-move"))
        XCTAssertFalse(notice.isVisible(for: "other-recording"))
    }

    private func root() throws -> URL {
        let root = FileManager.default.temporaryDirectory.resolvingSymlinksInPath().appendingPathComponent("trash-native-\(UUID())")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        addTeardownBlock { try? FileManager.default.removeItem(at: root) }
        return root
    }

    func testNativeFreezeRejectsNewHandlesAndWaitsForHeldReaderWithoutBlockingOtherRecording() async throws {
        let root = try root()
        let cancelRequested = expectation(description: "Current handle receives fence cancellation")
        let reader = try ScarecrowRecordingArchiveOperations.beginRead(root: root, recordingID: "one") { cancelRequested.fulfill() }
        let freeze = Task { try await ScarecrowRecordingArchiveOperations.freezeAndDrain(root: root, recordingID: "one", intentID: "intent-one") }
        await fulfillment(of: [cancelRequested], timeout: 1)
        XCTAssertThrowsError(try reader.validate())
        XCTAssertThrowsError(try ScarecrowRecordingArchiveOperations.beginRead(root: root, recordingID: "one"))
        let other = try ScarecrowRecordingArchiveOperations.beginRead(root: root, recordingID: "two")
        try other.validate(); other.close()
        XCTAssertTrue(ScarecrowRecordingArchiveOperations.isFenced(root: root, recordingID: "one"))
        reader.close()
        try await freeze.value
        XCTAssertThrowsError(try ScarecrowRecordingArchiveOperations.beginRead(root: root, recordingID: "one"))
        try ScarecrowRecordingArchiveOperations.releaseFence(root: root, recordingID: "one", intentID: "intent-one")
        let restored = try ScarecrowRecordingArchiveOperations.beginRead(root: root, recordingID: "one")
        restored.close()
    }

    func testDrainTimeoutRetainsExactFenceAndRejectsForeignRelease() async throws {
        let root = try root()
        let reader = try ScarecrowRecordingArchiveOperations.beginRead(root: root, recordingID: "one")
        do {
            try await ScarecrowRecordingArchiveOperations.freezeAndDrain(root: root, recordingID: "one", intentID: "intent-one", timeout: 0)
            XCTFail("Held reader cannot grant movement")
        } catch ScarecrowRecordingArchiveOperations.AdmissionError.handlesDidNotDrain {}
        XCTAssertTrue(ScarecrowRecordingArchiveOperations.isFenced(root: root, recordingID: "one"))
        reader.close()
        XCTAssertThrowsError(try ScarecrowRecordingArchiveOperations.releaseFence(root: root, recordingID: "one", intentID: "foreign"))
        try ScarecrowRecordingArchiveOperations.releaseFence(root: root, recordingID: "one", intentID: "intent-one")
    }
}

extension ScarecrowRecordingTrashTests {
    func testPortableLeaseSharesBackendFlockAndQuarantinesOnlyPendingAddressMetadata() throws {
        let root = try root()
        let lease = try ScarecrowRecordingArchiveOperations.beginRead(root: root, recordingID: "one")
        let key = SHA256.hash(data: Data("one".utf8)).map { String(format: "%02x", $0) }.joined()
        let lock = open(root.appendingPathComponent(".trash-intents/\(key).lock").path, O_RDWR | O_NOFOLLOW)
        XCTAssertGreaterThanOrEqual(lock, 0)
        defer { close(lock) }
        XCTAssertNotEqual(flock(lock, LOCK_EX | LOCK_NB), 0)
        lease.close()
        XCTAssertEqual(flock(lock, LOCK_EX | LOCK_NB), 0)
        XCTAssertEqual(flock(lock, LOCK_UN), 0)
        let store = ScarecrowMacRecordingMetadataStore(recordingsDirectory: root)
        try store.update(sessionID: "one", displayTitle: "Previous title", details: nil)
        let record: [String: Any] = ["schema": 1, "address": "one", "recording_id": String(repeating: "a", count: 32),
                                     "generation": String(repeating: "b", count: 32), "state": "preparing"]
        try JSONSerialization.data(withJSONObject: record).write(to: root.appendingPathComponent(".trash-intents/\(key).json"))
        XCTAssertThrowsError(try store.update(sessionID: "one", displayTitle: "Stale title", details: nil))
        XCTAssertEqual(try store.load()["one"]?.displayTitle, "Previous title")
        try store.update(sessionID: "two", displayTitle: "Unrelated title", details: nil)
        XCTAssertEqual(try store.load()["two"]?.displayTitle, "Unrelated title")
    }

    func testConfirmedSyntheticTrashUsesOneTicketAndPersistsActualResultBeforeAcknowledgement() async throws {
        for source in [ScarecrowMacRecordingRow.Source.local, .phone] {
            let fixture = try trashFixture(source: source)
            let backend = NativeTrashFixtureBackend(root: fixture.root)
            let destination = fixture.root.appendingPathComponent(".synthetic-trash/one", isDirectory: true)
            let service = ScarecrowRecordingTrash(root: fixture.root, load: { _ in fixture.document },
                send: backend.send, move: { source in
                    try FileManager.default.createDirectory(at: destination.deletingLastPathComponent(), withIntermediateDirectories: true)
                    try FileManager.default.moveItem(at: source, to: destination)
                    return destination
                })
            await service.trash(fixture.row, confirmed: false)
            XCTAssertTrue(backend.commands.isEmpty)
            await service.trash(fixture.row, confirmed: true)
            XCTAssertNil(service.errorMessage)
            XCTAssertEqual(backend.commands.filter { $0 == "recording_trash_move" }.count, 1)
            XCTAssertEqual(backend.nativeStates, ["moving", "trashed"])
            XCTAssertFalse(FileManager.default.fileExists(atPath: fixture.session.path))
            XCTAssertEqual(try Data(contentsOf: destination.appendingPathComponent("transcript.jsonl")), fixture.bytes)
            let journal = try XCTUnwrap(ScarecrowTrashRecoveryLocator(root: fixture.root).records().first)
            XCTAssertEqual(journal.state, .trashed)
            XCTAssertEqual(journal.resultURL?.standardizedFileURL, destination.standardizedFileURL)
            XCTAssertTrue(service.recovery.isEmpty)
        }
    }

    func testAudiolessInterruptedRecordingMovesToTrashButOtherInterruptedOnesAreRefused() async throws {
        let fixture = try trashFixture()
        let readOnly = ScarecrowRecordingDocument(
            sessionID: "one", sourceSHA256: fixture.document.sourceSHA256, revision: 0, entries: [], isReadOnly: true)
        func interrupted(_ disposition: ScarecrowMacRecordingRow.RecoveryDisposition) -> ScarecrowMacRecordingRow {
            .init(id: "one", canonicalDirectoryName: "one", recordedAt: Date(), source: .local, byteCount: nil,
                  location: .mac, transferBadge: nil,
                  enabledActions: disposition == .nativeResume ? [.recover, .reprocess] : [.trash],
                  audioURL: fixture.row.audioURL,
                  processingState: .interruptedRecordingManual, recoveryDisposition: disposition)
        }
        let backend = NativeTrashFixtureBackend(root: fixture.root)
        let destination = fixture.root.appendingPathComponent(".synthetic-trash/one", isDirectory: true)
        let service = ScarecrowRecordingTrash(root: fixture.root, load: { _ in readOnly },
            send: backend.send, move: { source in
                try FileManager.default.createDirectory(at: destination.deletingLastPathComponent(), withIntermediateDirectories: true)
                try FileManager.default.moveItem(at: source, to: destination)
                return destination
            })

        await service.trash(interrupted(.nativeResume), confirmed: true)
        XCTAssertTrue(backend.commands.isEmpty, "Without the catalog's Trash grant, a recoverable interrupted recording is never moved")
        XCTAssertTrue(FileManager.default.fileExists(atPath: fixture.session.path))

        await service.trash(interrupted(.noRecoverableAudio(reason: "none")), confirmed: true)
        XCTAssertNil(service.errorMessage)
        XCTAssertEqual(backend.commands.filter { $0 == "recording_trash_move" }.count, 1)
        XCTAssertFalse(FileManager.default.fileExists(atPath: fixture.session.path))
        XCTAssertTrue(FileManager.default.fileExists(atPath: destination.appendingPathComponent("transcript.jsonl").path),
                      "Moved, not deleted")
    }

    func testInterruptedRecordingWithAudioMovesWithTheExplicitSignalAndOthersStayRefused() async throws {
        let fixture = try trashFixture()
        let readOnly = ScarecrowRecordingDocument(
            sessionID: "one", sourceSHA256: fixture.document.sourceSHA256, revision: 0, entries: [], isReadOnly: true)
        func interrupted(_ actions: Set<ScarecrowMacRecordingRow.Action>, _ state: ScarecrowMacRecordingRow.ProcessingState,
                         phase: String? = nil) -> ScarecrowMacRecordingRow {
            .init(id: "one", canonicalDirectoryName: "one", recordedAt: Date(), source: .local, byteCount: nil,
                  location: .mac, transferBadge: nil, enabledActions: actions, audioURL: fixture.row.audioURL,
                  processingState: state, processingPhase: phase, recoveryDisposition: .nativeResume)
        }
        let backend = NativeTrashFixtureBackend(root: fixture.root)
        let destination = fixture.root.appendingPathComponent(".synthetic-trash/one", isDirectory: true)
        let service = ScarecrowRecordingTrash(root: fixture.root, load: { _ in readOnly },
            send: backend.send, move: { source in
                try FileManager.default.createDirectory(at: destination.deletingLastPathComponent(), withIntermediateDirectories: true)
                try FileManager.default.moveItem(at: source, to: destination)
                return destination
            })

        for refused in [interrupted([.recover, .reprocess], .interruptedRecordingManual),
                        interrupted([.recover, .reprocess, .trash], .interrupted),
                        interrupted([.recover, .reprocess, .trash], .processing),
                        interrupted([.recover, .reprocess, .trash], .interruptedRecording, phase: "recorded")] {
            await service.trash(refused, confirmed: true)
            XCTAssertTrue(backend.commands.isEmpty, "Only a dead, phaseless, trash-granted capture may move")
        }
        await service.trash(interrupted([.recover, .reprocess, .trash], .interruptedRecordingManual), confirmed: false)
        XCTAssertTrue(backend.commands.isEmpty, "Needs the owner's confirmation")
        XCTAssertTrue(FileManager.default.fileExists(atPath: fixture.session.path))

        await service.trash(interrupted([.recover, .reprocess, .trash], .interruptedRecordingManual), confirmed: true)
        XCTAssertNil(service.errorMessage)
        XCTAssertEqual(backend.preparePayloads.count, 1)
        XCTAssertEqual(backend.preparePayloads.first?["interrupted_unrecovered"] as? Bool, true)
        XCTAssertEqual(backend.commands.filter { $0 == "recording_trash_move" }.count, 1)
        XCTAssertEqual(backend.nativeStates, ["moving", "trashed"], "Same journal proof as a complete recording")
        XCTAssertFalse(FileManager.default.fileExists(atPath: fixture.session.path))
        XCTAssertTrue(FileManager.default.fileExists(atPath: destination.appendingPathComponent("audio.wav").path),
                      "Moved with its audio, not deleted")
    }

    func testCompleteRecordingNeverSendsTheInterruptedSignal() async throws {
        let fixture = try trashFixture()
        let backend = NativeTrashFixtureBackend(root: fixture.root)
        let destination = fixture.root.appendingPathComponent(".synthetic-trash/one", isDirectory: true)
        let service = ScarecrowRecordingTrash(root: fixture.root, load: { _ in fixture.document },
            send: backend.send, move: { source in
                try FileManager.default.createDirectory(at: destination.deletingLastPathComponent(), withIntermediateDirectories: true)
                try FileManager.default.moveItem(at: source, to: destination)
                return destination
            })
        await service.trash(fixture.row, confirmed: true)
        XCTAssertEqual(backend.preparePayloads.count, 1)
        XCTAssertNil(backend.preparePayloads.first?["interrupted_unrecovered"])
    }

    func testInterruptedPhoneImportUsesReceiptIdentityWhenTranscriptIsMissing() async throws {
        let fixture = try trashFixture(source: .phone)
        try FileManager.default.removeItem(at: fixture.session.appendingPathComponent("transcript.jsonl"))
        let receiptBytes = Data("{\"status\":\"imported\"}".utf8)
        try receiptBytes.write(to: fixture.session.appendingPathComponent("phone_import.json"))
        let receiptDigest = SHA256.hash(data: receiptBytes).map { String(format: "%02x", $0) }.joined()
        let document = ScarecrowRecordingDocument(
            sessionID: "one", sourceSHA256: receiptDigest, revision: 0, entries: [], isReadOnly: true)
        let row = ScarecrowMacRecordingRow(
            id: "one", canonicalDirectoryName: "one", recordedAt: Date(), source: .phone,
            byteCount: nil, location: .mac, transferBadge: .received,
            phoneImportReceiptSHA256: receiptDigest, enabledActions: [.recover, .trash],
            audioURL: fixture.session.appendingPathComponent("audio.wav"),
            processingState: .interrupted,
            recoveryDisposition: .phoneImportResume(
                directory: "one", pairID: "11111111-1111-4111-8111-111111111111",
                intentID: "22222222-2222-4222-8222-222222222222", intentDigest: String(repeating: "a", count: 64)))
        let backend = NativeTrashFixtureBackend(root: fixture.root)
        let destination = fixture.root.appendingPathComponent(".synthetic-trash/one", isDirectory: true)
        let service = ScarecrowRecordingTrash(root: fixture.root, load: { _ in document },
            send: backend.send, move: { source in
                try FileManager.default.createDirectory(at: destination.deletingLastPathComponent(), withIntermediateDirectories: true)
                try FileManager.default.moveItem(at: source, to: destination)
                return destination
            })

        XCTAssertTrue(row.isTrashableInterruptedPhoneImport)
        await service.trash(row, confirmed: true)
        XCTAssertNil(service.errorMessage)
        XCTAssertEqual(backend.preparePayloads.count, 1)
        XCTAssertEqual(backend.preparePayloads.first?["expected_source_sha256"] as? String, receiptDigest)
        XCTAssertEqual(backend.preparePayloads.first?["phone_import_receipt_sha256"] as? String, receiptDigest)
        XCTAssertNil(backend.preparePayloads.first?["interrupted_unrecovered"])
        XCTAssertTrue(FileManager.default.fileExists(atPath: destination.appendingPathComponent("phone_import.json").path))
    }

    func testFailedSyntheticMoverPreservesSourceAndReleasesOnlyVerifiedFence() async throws {
        let fixture = try trashFixture()
        let backend = NativeTrashFixtureBackend(root: fixture.root)
        let service = ScarecrowRecordingTrash(root: fixture.root, load: { _ in fixture.document }, send: backend.send,
            move: { _ in throw CocoaError(.userCancelled) })
        await service.trash(fixture.row, confirmed: true)
        XCTAssertNotNil(service.errorMessage)
        XCTAssertEqual(try Data(contentsOf: fixture.session.appendingPathComponent("transcript.jsonl")), fixture.bytes)
        XCTAssertEqual(backend.nativeStates, ["moving", "failed"])
        let lease = try ScarecrowRecordingArchiveOperations.beginRead(root: fixture.root, recordingID: "one")
        lease.close()
    }

    func testRestartAfterMoveBeforeAcknowledgementLocatesByTokenAndDoesNotReplayMover() async throws {
        let fixture = try trashFixture()
        let backend = NativeTrashFixtureBackend(root: fixture.root); backend.dropResult = true
        let destination = fixture.root.appendingPathComponent(".synthetic-trash/one", isDirectory: true)
        let service = ScarecrowRecordingTrash(root: fixture.root, load: { _ in fixture.document }, send: backend.send,
            move: { source in
                try FileManager.default.createDirectory(at: destination.deletingLastPathComponent(), withIntermediateDirectories: true)
                try FileManager.default.moveItem(at: source, to: destination); return destination
            })
        await service.trash(fixture.row, confirmed: true)
        XCTAssertNotNil(service.errorMessage)
        let restarted = ScarecrowRecordingTrash(root: fixture.root, load: { _ in fixture.document }, send: backend.send,
            move: { _ in XCTFail("Unknown move must never replay"); throw CocoaError(.fileWriteUnknown) })
        await restarted.refreshRecovery()
        let pending = try XCTUnwrap(restarted.recovery.first)
        let record = try XCTUnwrap(pending.record)
        XCTAssertEqual(try ScarecrowTrashRecoveryLocator(root: fixture.root).candidate(for: record), destination)
        XCTAssertEqual(backend.commands.filter { $0 == "recording_trash_move" }.count, 1)
        XCTAssertThrowsError(try ScarecrowRecordingArchiveOperations.beginRead(root: fixture.root, recordingID: "one"))
    }

    func testRestoreAcknowledgementLossPreservesRestoredJournalAndExplicitFinishNeverMovesAgain() async throws {
        let fixture = try trashFixture()
        let backend = NativeTrashFixtureBackend(root: fixture.root)
        let destination = fixture.root.appendingPathComponent(".synthetic-trash/one", isDirectory: true)
        let service = ScarecrowRecordingTrash(root: fixture.root, load: { _ in fixture.document }, send: backend.send,
            move: { source in
                try FileManager.default.createDirectory(at: destination.deletingLastPathComponent(), withIntermediateDirectories: true)
                try FileManager.default.moveItem(at: source, to: destination); return destination
            })
        await service.trash(fixture.row, confirmed: true)
        backend.current["state"] = "recovery"
        await service.refreshRecovery()
        backend.dropRestoreAck = true
        await service.restore(try XCTUnwrap(service.recovery.first), confirmed: true)
        XCTAssertNotNil(service.errorMessage)
        let locator = ScarecrowTrashRecoveryLocator(root: fixture.root)
        XCTAssertEqual(try locator.records().first?.state, .restored)
        XCTAssertEqual(try Data(contentsOf: fixture.session.appendingPathComponent("transcript.jsonl")), fixture.bytes)
        XCTAssertFalse(FileManager.default.fileExists(atPath: fixture.session.appendingPathComponent(".scarecrow-trash-action.json").path))
        let restart = ScarecrowRecordingTrash(root: fixture.root, load: { _ in fixture.document }, send: backend.send,
            move: { _ in XCTFail("Finish release must not repeat Trash"); throw CocoaError(.fileWriteUnknown) },
            restoreMove: { _, _ in XCTFail("Finish release must not repeat restore") })
        await restart.refreshRecovery()
        let pending = try XCTUnwrap(restart.recovery.first)
        XCTAssertEqual(pending.finalOutcome, "restored")
        await restart.finishRelease(pending)
        XCTAssertTrue(restart.recovery.isEmpty)
        XCTAssertEqual(try locator.records().first?.state, .restored)
        XCTAssertEqual(backend.commands.filter { $0 == "recording_trash_move" }.count, 1)
        let readable = try ScarecrowRecordingArchiveOperations.beginRead(root: fixture.root, recordingID: "one"); readable.close()
    }

    func testMissingBookmarkIsNotDeletionAndForeignTokenOrSourceChangesRejectLocation() throws {
        let fixture = try trashFixture()
        let identity = try ScarecrowTrashRecoveryLocator.sourceIdentity(fixture.session)
        let id = UUID().uuidString.lowercased()
        let record = ScarecrowTrashRecoveryRecord(id: id, recordingID: String(repeating: "a", count: 32), address: "one",
            sourceDigest: identity.digest, phoneImportReceiptSHA256: nil,
            actionToken: String(repeating: "b", count: 32), movementTicket: String(repeating: "c", count: 32),
            resourceIdentity: identity.resourceIdentity, bookmark: Data([0]), originalURL: fixture.session, state: .unknown)
        let token: [String: Any] = ["schema": 1, "intent_id": id, "recording_id": record.recordingID,
                                   "source_digest": record.sourceDigest, "action_token": record.actionToken]
        let url = fixture.session.appendingPathComponent(".scarecrow-trash-action.json")
        try JSONSerialization.data(withJSONObject: token).write(to: url)
        let locator = ScarecrowTrashRecoveryLocator(root: fixture.root)
        try locator.persist(record)
        var terminal = record; terminal.state = .failed
        try locator.persist(terminal)
        XCTAssertEqual(try locator.records().first, terminal) // Directory enumeration may canonicalize /var to /private/var.
        XCTAssertEqual(try locator.candidate(for: record), fixture.session)
        try Data("changed".utf8).write(to: fixture.session.appendingPathComponent("transcript.jsonl"))
        XCTAssertNotEqual(try ScarecrowTrashRecoveryLocator.sourceIdentity(fixture.session).digest, record.sourceDigest)
        try Data("foreign token".utf8).write(to: url)
        XCTAssertNil(try locator.candidate(for: record))
    }

    func testTransactionContentionWaitsThenRevalidatesDurableFence() async throws {
        for state in ["current", "preparing"] {
            let root = try root()
            let lease = try ScarecrowRecordingArchiveOperations.beginRead(root: root, recordingID: "one")
            defer { lease.close() }
            let transaction = open(root.appendingPathComponent(".trash-intents/transaction.lock").path,
                                   O_CREAT | O_RDWR | O_NOFOLLOW, S_IRUSR | S_IWUSR)
            XCTAssertGreaterThanOrEqual(transaction, 0)
            defer { close(transaction) }
            XCTAssertEqual(flock(transaction, LOCK_EX | LOCK_NB), 0)
            let started = expectation(description: "Writer attempts held transaction")
            let published = DispatchSemaphore(value: 0)
            let writer = Task.detached {
                started.fulfill()
                return try lease.withCurrent { published.signal(); return true }
            }
            await fulfillment(of: [started], timeout: 1)
            XCTAssertEqual(published.wait(timeout: .now() + 0.03), .timedOut)
            let key = SHA256.hash(data: Data("one".utf8)).map { String(format: "%02x", $0) }.joined()
            let ledger: [String: Any] = ["schema": 1, "address": "one", "recording_id": "identity",
                                         "generation": "generation", "state": state]
            try JSONSerialization.data(withJSONObject: ledger).write(
                to: root.appendingPathComponent(".trash-intents/\(key).json"), options: .atomic)
            XCTAssertEqual(flock(transaction, LOCK_UN), 0)
            if state == "current" {
                let result = try await writer.value
                XCTAssertTrue(result)
                XCTAssertEqual(published.wait(timeout: .now() + 1), .success)
            } else {
                do { _ = try await writer.value; XCTFail("Pending ledger must refuse publication") }
                catch ScarecrowRecordingArchiveOperations.AdmissionError.fenced { }
                catch { XCTFail("Unexpected contention result: \(error)") }
                XCTAssertEqual(published.wait(timeout: .now()), .timedOut)
            }
        }
    }

    private struct TrashFixture: Sendable {
        let root: URL
        let session: URL
        let row: ScarecrowMacRecordingRow
        let document: ScarecrowRecordingDocument
        let bytes: Data
    }
    private func trashFixture(source: ScarecrowMacRecordingRow.Source = .local) throws -> TrashFixture {
        let root = try root(); let session = root.appendingPathComponent("one", isDirectory: true)
        try FileManager.default.createDirectory(at: session, withIntermediateDirectories: false)
        let bytes = Data("{\"text\":\"synthetic original\"}\n".utf8)
        try bytes.write(to: session.appendingPathComponent("transcript.jsonl"))
        try Data([0, 1, 2, 3]).write(to: session.appendingPathComponent("audio.wav"))
        if source == .phone { try Data("{}".utf8).write(to: session.appendingPathComponent("phone_import.json")) }
        let hash = SHA256.hash(data: bytes).map { String(format: "%02x", $0) }.joined()
        let row = ScarecrowMacRecordingRow(id: "one", canonicalDirectoryName: "one", recordedAt: Date(), source: source,
            byteCount: nil, location: .mac, transferBadge: nil, enabledActions: [.trash], audioURL: session.appendingPathComponent("audio.wav"))
        return .init(root: root, session: session, row: row,
            document: .init(sessionID: "one", sourceSHA256: hash, revision: 0, entries: []), bytes: bytes)
    }
}

@MainActor
private final class NativeTrashFixtureBackend {
    let root: URL
    var current: [String: Any] = [:]
    var commands: [String] = []
    var preparePayloads: [[String: Any]] = []
    var nativeStates: [String] = []
    var dropResult = false
    var dropRestoreAck = false
    init(root: URL) { self.root = root }
    private func journal() throws -> [String: Any] {
        let id = try XCTUnwrap(current["intent_id"] as? String)
        let data = try Data(contentsOf: root.appendingPathComponent(".native-trash-local/\(id).json"))
        return try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
    }
    private func persistLedger() throws {
        let address = try XCTUnwrap(current["address"] as? String)
        let key = SHA256.hash(data: Data(address.utf8)).map { String(format: "%02x", $0) }.joined()
        let directory = root.appendingPathComponent(".trash-intents")
        guard mkdir(directory.path, S_IRWXU) == 0 || errno == EEXIST else { throw CocoaError(.fileWriteNoPermission) }
        guard ScarecrowMacRecordingAudioInventory.directory(directory) else { throw CocoaError(.fileWriteInvalidFileName) }
        try JSONSerialization.data(withJSONObject: current).write(to: directory.appendingPathComponent("\(key).json"), options: .atomic)
    }
    func send(_ name: String, _ payload: [String: Any], _ requestID: String) async throws -> ScarecrowRecordingDocumentResponse {
        commands.append(name)
        var reply: [String: Any]
        switch name {
        case "recording_trash_prepare":
            preparePayloads.append(payload)
            let address = try XCTUnwrap(payload["address"] as? String)
            let identity = try ScarecrowTrashRecoveryLocator.sourceIdentity(
                root.appendingPathComponent(address),
                phoneImportReceiptSHA256: payload["phone_import_receipt_sha256"] as? String)
            current = payload
            current["schema"] = 1; current["state"] = "prepared"
            current["recording_id"] = String(repeating: "a", count: 32); current["generation"] = String(repeating: "b", count: 32)
            current["source_digest"] = identity.digest; current["action_token"] = String(repeating: "c", count: 32)
            current["movement_ticket"] = String(repeating: "d", count: 32)
            let keys = ["schema", "intent_id", "recording_id", "source_digest", "action_token"]
            let token = current.filter { keys.contains($0.key) }
            try JSONSerialization.data(withJSONObject: token).write(to: root.appendingPathComponent("\(address)/.scarecrow-trash-action.json"))
            try persistLedger(); reply = current
        case "recording_trash_move":
            let local = try journal(); nativeStates.append(local["state"] as? String ?? "missing")
            XCTAssertEqual(local["state"] as? String, "moving")
            XCTAssertEqual(local["movement_ticket"] as? String, payload["movement_ticket"] as? String)
            XCTAssertEqual(local["bookmark"] as? String, current["bookmark"] as? String)
            XCTAssertEqual(local["original_url"] as? String, root.appendingPathComponent(current["address"] as! String, isDirectory: true).absoluteString)
            current["state"] = "moving"; try persistLedger(); reply = current
        case "recording_trash_result":
            if dropResult { throw ScarecrowBridgeClientError.unavailable("Synthetic acknowledgement lost") }
            let local = try journal(); let outcome = try XCTUnwrap(payload["outcome"] as? String)
            nativeStates.append(local["state"] as? String ?? "missing")
            XCTAssertEqual(local["state"] as? String, outcome)
            XCTAssertEqual(local["intent_id"] as? String, payload["intent_id"] as? String)
            if outcome == "trashed" {
                XCTAssertEqual(local["result_url"] as? String, payload["trash_url"] as? String)
                current["trash_url"] = payload["trash_url"]
            } else if outcome == "failed" {
                try FileManager.default.removeItem(at: root.appendingPathComponent("\(current["address"] as! String)/.scarecrow-trash-action.json"))
            }
            current["state"] = outcome == "unknown" ? "recovery" : outcome
            try persistLedger(); reply = current
        case "recording_trash_reconcile":
            switch payload["action"] as? String {
            case "prepare_restore":
                current["state"] = "restoring"; current["restore_ticket"] = String(repeating: "f", count: 32)
            case "restore_result":
                let local = try journal()
                XCTAssertEqual(local["state"] as? String, "restored")
                XCTAssertEqual(local["restore_ticket"] as? String, payload["restore_ticket"] as? String)
                XCTAssertEqual(local["result_url"] as? String, root.appendingPathComponent("one", isDirectory: true).absoluteString)
                try FileManager.default.removeItem(at: root.appendingPathComponent("one/.scarecrow-trash-action.json"))
                if dropRestoreAck {
                    current["state"] = "recovery"; current["final_outcome"] = "restored"
                    try persistLedger()
                    throw ScarecrowBridgeClientError.unavailable("Synthetic failure after token retirement")
                }
                current["state"] = "restored"
            case "finish_release":
                XCTAssertEqual(try journal()["state"] as? String, "restored")
                let digest = try ScarecrowTrashRecoveryLocator.sourceIdentity(root.appendingPathComponent("one", isDirectory: true))
                XCTAssertEqual(digest.digest, current["source_digest"] as? String)
                XCTAssertEqual(digest.resourceIdentity, current["resource_identity"] as? String)
                current["state"] = "restored"
            default: throw ScarecrowBridgeClientError.invalidFrame
            }
            try persistLedger(); reply = current
        case "recording_trash_status":
            reply = ["schema": 1, "intents": current.isEmpty ? [] : [current], "unreadable_intents": [], "has_more": false]
        default: throw ScarecrowBridgeClientError.invalidFrame
        }
        return .init(requestID: requestID, command: name, ok: true, state: "idle", payload: reply)
    }
}
