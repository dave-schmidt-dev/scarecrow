import CryptoKit
import Foundation
@testable import ScarecrowiOS
@testable import ScarecrowShared
import XCTest

final class ScarecrowRecordingLibraryTests: XCTestCase {
    private func temporaryDirectory() throws -> URL {
        let url = FileManager.default.temporaryDirectory
            .appendingPathComponent("scarecrow-recording-library-tests-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        return url
    }

    private func audio(at url: URL, byte: UInt8 = 42) throws -> Data {
        var data = Data("RIFF".utf8)
        data.append(Data(repeating: byte, count: 128))
        try data.write(to: url, options: .atomic)
        return data
    }

    private func record(
        iPhone: Bool,
        mac: Bool,
        transfer: ScarecrowRecordingTransferState,
        incomplete: Bool = false,
        quarantined: Bool = false
    ) -> ScarecrowRecordingLibraryRecord {
        .init(
            sessionID: "00000000-0000-4000-8000-000000000100",
            createdAt: Date(timeIntervalSince1970: 1),
            audioByteCount: 132,
            audioSHA256: String(repeating: "a", count: 64),
            hasVerifiedIPhoneAsset: iPhone,
            hasVerifiedMacAsset: mac,
            transferState: transfer,
            isIncomplete: incomplete,
            isQuarantined: quarantined)
    }

    func testResolverKeepsLocationAndTransferIndependent() {
        for (iPhone, mac, expected) in [
            (true, false, ScarecrowRecordingLocation.iPhone),
            (false, true, .mac),
            (true, true, .both),
        ] {
            XCTAssertEqual(
                ScarecrowRecordingResolver.resolve(record(iPhone: iPhone, mac: mac, transfer: .needsRetry)).location,
                expected)
        }
        for (transfer, expected) in [
            (ScarecrowRecordingTransferState.waiting, ScarecrowRecordingTransferBadge.readyToSend),
            (.sending, .sending),
            (.awaitingReceipt, .waitingForMac),
            (.sent, .onMac),
            (.needsRetry, .needsRetry),
        ] {
            XCTAssertEqual(
                ScarecrowRecordingResolver.resolve(record(iPhone: true, mac: transfer == .sent, transfer: transfer)).transferBadge,
                expected)
        }
        let unverifiedSent = ScarecrowRecordingResolver.resolve(
            record(iPhone: true, mac: false, transfer: .sent))
        XCTAssertEqual(unverifiedSent.location, .iPhone)
        XCTAssertEqual(unverifiedSent.transferBadge, .waitingForMac)
        let awaitingReceipt = ScarecrowRecordingResolver.resolve(record(iPhone: true, mac: false, transfer: .awaitingReceipt))
        XCTAssertFalse(awaitingReceipt.enabledActions.contains(.sendToMac))
        XCTAssertFalse(awaitingReceipt.enabledActions.contains(.retryToMac))
    }

    func testResolverDisablesAssetActionsForIncompleteAndQuarantinedRows() {
        for unsafe in [
            record(iPhone: true, mac: false, transfer: .waiting, incomplete: true),
            record(iPhone: true, mac: false, transfer: .needsRetry, quarantined: true),
        ] {
            let actions = ScarecrowRecordingResolver.resolve(unsafe).enabledActions
            XCTAssertFalse(actions.contains(.shareAudio))
            XCTAssertFalse(actions.contains(.sendToMac))
            XCTAssertFalse(actions.contains(.retryToMac))
        }
    }

    func testCommitMetadataAndRelaunchPreserveImmutableIdentity() async throws {
        let root = try temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let source = root.appendingPathComponent("source.wav")
        let bytes = try audio(at: source)
        let libraryDirectory = root.appendingPathComponent("library")
        let sessionID = "00000000-0000-4000-8000-000000000101"
        let library = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory)
        try await library.start()
        let committed = try await library.commitLocalRecording(
            sessionID: sessionID,
            createdAt: Date(timeIntervalSince1970: 2),
            audioSourceURL: source,
            displayTitle: "Original",
            details: "Initial details")

        try await library.rename(sessionID: sessionID, to: "Renamed")
        try await library.editDetails(sessionID: sessionID, details: "Updated details")
        let editedValue = await library.record(for: sessionID)
        let edited = try XCTUnwrap(editedValue)
        XCTAssertEqual(edited.sessionID, committed.sessionID)
        XCTAssertEqual(edited.audioSHA256, committed.audioSHA256)
        XCTAssertEqual(edited.audioByteCount, Int64(bytes.count))
        XCTAssertEqual(edited.displayTitle, "Renamed")
        XCTAssertEqual(edited.details, "Updated details")

        let relaunched = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory)
        try await relaunched.start()
        let relaunchedRecord = await relaunched.record(for: sessionID)
        let relaunchedAsset = try await relaunched.validatedAssetURL(for: sessionID)
        XCTAssertEqual(relaunchedRecord?.sessionID, edited.sessionID)
        XCTAssertEqual(relaunchedRecord?.audioSHA256, edited.audioSHA256)
        XCTAssertEqual(relaunchedRecord?.displayTitle, edited.displayTitle)
        XCTAssertEqual(relaunchedRecord?.details, edited.details)
        XCTAssertEqual(relaunchedRecord?.transferState, edited.transferState)
        XCTAssertNoThrow(try Data(contentsOf: relaunchedAsset))
    }

    func testMigratesQueuedOutboxBytesWithoutChangingStaging() async throws {
        let root = try temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let outbox = root.appendingPathComponent("outbox")
        let sessionID = "00000000-0000-4000-8000-000000000102"
        let package = outbox.appendingPathComponent(sessionID, isDirectory: true)
        try FileManager.default.createDirectory(at: package, withIntermediateDirectories: true)
        let stagingAudio = package.appendingPathComponent("audio.wav")
        let bytes = try audio(at: stagingAudio, byte: 7)
        let digest = SHA256.hash(data: bytes).map { String(format: "%02x", $0) }.joined()
        let outboxRecord = ScarecrowOutboxRecord(
            sessionID: sessionID,
            createdAt: Date(timeIntervalSince1970: 3),
            audioByteCount: Int64(bytes.count),
            audioSHA256: digest,
            state: .failed,
            lastError: "Offline")
        let encoder = JSONEncoder()
        encoder.dateEncodingStrategy = .iso8601
        try encoder.encode([outboxRecord]).write(to: outbox.appendingPathComponent("outbox_journal.json"), options: .atomic)

        let library = ScarecrowRecordingLibrary(
            libraryDirectory: root.appendingPathComponent("library"),
            migratingOutboxDirectory: outbox)
        try await library.start()

        let migratedValue = await library.record(for: sessionID)
        let migrated = try XCTUnwrap(migratedValue)
        XCTAssertTrue(migrated.hasVerifiedIPhoneAsset)
        XCTAssertEqual(migrated.transferState, .needsRetry)
        let migratedAsset = try await library.validatedAssetURL(for: sessionID)
        XCTAssertEqual(try Data(contentsOf: migratedAsset), bytes)
        XCTAssertEqual(try Data(contentsOf: stagingAudio), bytes, "migration must not consume outbox staging")
    }

    func testMigratesPublishedOutboxAsWaitingForExactMacReceipt() async throws {
        let root = try temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let outbox = root.appendingPathComponent("outbox")
        let sessionID = "00000000-0000-4000-8000-000000000104"
        let package = outbox.appendingPathComponent(sessionID, isDirectory: true)
        try FileManager.default.createDirectory(at: package, withIntermediateDirectories: true)
        let stagingAudio = package.appendingPathComponent("audio.wav")
        let bytes = try audio(at: stagingAudio)
        let digest = SHA256.hash(data: bytes).map { String(format: "%02x", $0) }.joined()
        let outboxRecord = ScarecrowOutboxRecord(
            sessionID: sessionID,
            createdAt: Date(timeIntervalSince1970: 5),
            audioByteCount: Int64(bytes.count),
            audioSHA256: digest,
            state: .published)
        let encoder = JSONEncoder()
        encoder.dateEncodingStrategy = .iso8601
        try encoder.encode([outboxRecord]).write(
            to: outbox.appendingPathComponent("outbox_journal.json"),
            options: .atomic)

        let library = ScarecrowRecordingLibrary(
            libraryDirectory: root.appendingPathComponent("library"),
            migratingOutboxDirectory: outbox)
        try await library.start()
        let migrated = await library.record(for: sessionID)

        XCTAssertEqual(migrated?.transferState, .awaitingReceipt)
        XCTAssertFalse(migrated?.hasVerifiedMacAsset ?? true)
        let resolved = ScarecrowRecordingResolver.resolve(try XCTUnwrap(migrated))
        XCTAssertEqual(resolved.transferBadge, .waitingForMac)
        XCTAssertFalse(resolved.enabledActions.contains(.sendToMac))
        XCTAssertFalse(resolved.enabledActions.contains(.retryToMac))
    }

    func testPersistedTraversalAssetNameIsQuarantinedAndCannotBeReadOrShared() async throws {
        let root = try temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let libraryDirectory = root.appendingPathComponent("library")
        try FileManager.default.createDirectory(at: libraryDirectory, withIntermediateDirectories: true)
        let sessionID = "00000000-0000-4000-8000-000000000105"
        let unsafe = ScarecrowRecordingLibraryRecord(
            sessionID: sessionID,
            createdAt: Date(timeIntervalSince1970: 6),
            audioFileName: "../../secret.wav",
            audioByteCount: 6,
            audioSHA256: String(repeating: "a", count: 64),
            hasVerifiedIPhoneAsset: true)
        let encoder = JSONEncoder()
        encoder.dateEncodingStrategy = .iso8601
        try encoder.encode([unsafe]).write(
            to: libraryDirectory.appendingPathComponent("recording_library.json"),
            options: .atomic)
        let library = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory)
        try await library.start()

        let persistedRecords = await library.allRecords()
        let loaded = try XCTUnwrap(persistedRecords.first)
        XCTAssertTrue(loaded.isQuarantined)
        XCTAssertFalse(loaded.hasVerifiedIPhoneAsset)
        XCTAssertFalse(ScarecrowRecordingResolver.resolve(loaded).enabledActions.contains(.shareAudio))
        do {
            _ = try await library.validatedAssetURL(for: sessionID)
            XCTFail("noncanonical asset names must never resolve")
        } catch let error as ScarecrowRecordingLibraryError {
            XCTAssertEqual(error, .assetUnavailable(sessionID))
        }
        let exporter = ScarecrowShareExporter(exportDirectory: root.appendingPathComponent("share"))
        do {
            _ = try await exporter.export(record: loaded, sourceURL: root.appendingPathComponent("secret.wav"))
            XCTFail("quarantined rows must never export")
        } catch let error as ScarecrowRecordingLibraryError {
            XCTAssertEqual(error, .assetUnavailable(sessionID))
        }
    }

    func testShareExportsSanitizedCopyWithoutChangingLibraryState() async throws {
        let root = try temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let source = root.appendingPathComponent("source.wav")
        let bytes = try audio(at: source)
        let sessionID = "00000000-0000-4000-8000-000000000103"
        let library = ScarecrowRecordingLibrary(libraryDirectory: root.appendingPathComponent("library"))
        try await library.start()
        _ = try await library.commitLocalRecording(
            sessionID: sessionID,
            createdAt: Date(timeIntervalSince1970: 4),
            audioSourceURL: source,
            displayTitle: "Client / private: call")
        let beforeValue = await library.record(for: sessionID)
        let before = try XCTUnwrap(beforeValue)
        let asset = try await library.validatedAssetURL(for: sessionID)
        let exporter = ScarecrowShareExporter(exportDirectory: root.appendingPathComponent("share"))
        let exported = try await exporter.export(record: before, sourceURL: asset)

        XCTAssertEqual(try Data(contentsOf: exported), bytes)
        XCTAssertFalse(exported.lastPathComponent.contains("/"))
        XCTAssertFalse(exported.lastPathComponent.contains(":"))
        XCTAssertNotEqual(exported, asset)
        let after = await library.record(for: sessionID)
        XCTAssertEqual(after, before)
    }
}
