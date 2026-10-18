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

    private func events(_ text: String) -> ScarecrowEventsAsset {
        .init(events: [.note(text: text, timestamp: Date(timeIntervalSince1970: 7), id: "event-\(text)")])
    }

    private func digest(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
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
        XCTAssertTrue(awaitingReceipt.enabledActions.contains(.retryToMac))
    }

    func testTerminalDeliveryFailureHasNoRetryAction() throws {
        let rejected = record(
            iPhone: true,
            mac: false,
            transfer: .needsRetry,
            quarantined: true)
        let resolved = ScarecrowRecordingResolver.resolve(rejected)
        XCTAssertFalse(resolved.enabledActions.contains(.sendToMac))
        XCTAssertFalse(resolved.enabledActions.contains(.retryToMac))
    }

    func testResolverDisablesAssetActionsForIncompleteRowsAndDeliveryForQuarantinedRows() {
        let incomplete = ScarecrowRecordingResolver.resolve(
            record(iPhone: true, mac: false, transfer: .waiting, incomplete: true)).enabledActions
        XCTAssertFalse(incomplete.contains(.shareAudio))
        XCTAssertFalse(incomplete.contains(.sendToMac))
        XCTAssertFalse(incomplete.contains(.retryToMac))

        let quarantined = ScarecrowRecordingResolver.resolve(
            record(iPhone: true, mac: false, transfer: .needsRetry, quarantined: true)).enabledActions
        XCTAssertTrue(quarantined.contains(.shareAudio), "verified local audio stays shareable")
        XCTAssertTrue(quarantined.contains(.rename))
        XCTAssertFalse(quarantined.contains(.sendToMac))
        XCTAssertFalse(quarantined.contains(.retryToMac))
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
        XCTAssertTrue(resolved.enabledActions.contains(.retryToMac))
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

    func testEventSidecarRoundTripPersistsVerifiedCanonicalBytes() async throws {
        let root = try temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let source = root.appendingPathComponent("source.wav")
        _ = try audio(at: source)
        let sessionID = "00000000-0000-4000-8000-000000000106"
        let asset = events("round trip")
        let expected = try asset.canonicalJSONLData()
        let libraryDirectory = root.appendingPathComponent("library")
        let library = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory)
        try await library.start()
        let committed = try await library.commitLocalRecording(
            sessionID: sessionID,
            createdAt: .init(timeIntervalSince1970: 7),
            audioSourceURL: source,
            eventsAsset: asset)

        XCTAssertEqual(committed.eventsFileName, "iphone_events.jsonl")
        XCTAssertEqual(committed.eventsByteCount, Int64(expected.count))
        XCTAssertEqual(committed.eventsSHA256, digest(expected))
        let relaunched = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory)
        try await relaunched.start()
        let sidecarURL = try await relaunched.validatedEventSidecarURL(for: sessionID)
        let sidecar = try XCTUnwrap(sidecarURL)
        XCTAssertEqual(try Data(contentsOf: sidecar), expected)
        let relaunchedRecord = await relaunched.record(for: sessionID)
        XCTAssertFalse(relaunchedRecord?.isEventSidecarUnavailable ?? true)
    }

    func testRestartMissingOrMismatchedSidecarFailsDeliveryButPreservesEdits() async throws {
        let root = try temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let source = root.appendingPathComponent("source.wav")
        _ = try audio(at: source)
        let sessionID = "00000000-0000-4000-8000-000000000107"
        let asset = events("expected")
        let expected = try asset.canonicalJSONLData()
        let libraryDirectory = root.appendingPathComponent("library")
        let first = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory)
        try await first.start()
        _ = try await first.commitLocalRecording(sessionID: sessionID, createdAt: .init(), audioSourceURL: source, eventsAsset: asset)
        let sidecar = libraryDirectory.appendingPathComponent("Assets/\(sessionID)/iphone_events.jsonl")
        try FileManager.default.removeItem(at: sidecar)

        let relaunched = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory)
        try await relaunched.start()
        let missingValue = await relaunched.record(for: sessionID)
        var missing = try XCTUnwrap(missingValue)
        XCTAssertTrue(missing.isEventSidecarUnavailable)
        let missingActions = ScarecrowRecordingResolver.resolve(missing).enabledActions
        XCTAssertFalse(missingActions.contains(.sendToMac))
        XCTAssertTrue(missingActions.contains(.rename))
        try await relaunched.editDetails(sessionID: sessionID, details: "still editable")

        try Data("wrong\n".utf8).write(to: sidecar, options: .atomic)
        try await relaunched.refreshUnavailableEventSidecars()
        let mismatchedValue = await relaunched.record(for: sessionID)
        missing = try XCTUnwrap(mismatchedValue)
        XCTAssertTrue(missing.isEventSidecarUnavailable)
        try expected.write(to: sidecar, options: .atomic)
        try await relaunched.refreshUnavailableEventSidecars()
        let restoredValue = await relaunched.record(for: sessionID)
        let restored = try XCTUnwrap(restoredValue)
        XCTAssertFalse(restored.isEventSidecarUnavailable)
        XCTAssertEqual(restored.details, "still editable")
        XCTAssertTrue(ScarecrowRecordingResolver.resolve(restored).enabledActions.contains(.sendToMac))
    }

    func testRefreshRestoresOnlySidecarWithoutRehashingAudio() async throws {
        let root = try temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let source = root.appendingPathComponent("source.wav")
        _ = try audio(at: source)
        let sessionID = "00000000-0000-4000-8000-000000000108"
        let asset = events("restore")
        let expected = try asset.canonicalJSONLData()
        let libraryDirectory = root.appendingPathComponent("library")
        let first = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory)
        try await first.start()
        _ = try await first.commitLocalRecording(sessionID: sessionID, createdAt: .init(), audioSourceURL: source, eventsAsset: asset)
        let sidecar = libraryDirectory.appendingPathComponent("Assets/\(sessionID)/iphone_events.jsonl")
        try FileManager.default.removeItem(at: sidecar)
        let relaunched = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory)
        try await relaunched.start()
        let audioURL = libraryDirectory.appendingPathComponent("Assets/\(sessionID)/audio.wav")
        try Data("tampered audio".utf8).write(to: audioURL, options: .atomic)
        try expected.write(to: sidecar, options: .atomic)

        try await relaunched.refreshUnavailableEventSidecars()
        let restoredValue = await relaunched.record(for: sessionID)
        let restored = try XCTUnwrap(restoredValue)
        XCTAssertFalse(restored.isEventSidecarUnavailable)
        XCTAssertTrue(restored.hasVerifiedIPhoneAsset, "targeted sidecar refresh must not rehash audio")
    }

    func testMigrationAdoptsVerifiedOutboxSidecarForMetadataFreeLibraryRow() async throws {
        let root = try temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let source = root.appendingPathComponent("source.wav")
        let audioBytes = try audio(at: source)
        let sessionID = "00000000-0000-4000-8000-000000000109"
        let libraryDirectory = root.appendingPathComponent("library")
        let initial = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory)
        try await initial.start()
        _ = try await initial.commitLocalRecording(sessionID: sessionID, createdAt: .init(), audioSourceURL: source)

        let outbox = root.appendingPathComponent("outbox")
        let package = outbox.appendingPathComponent(sessionID, isDirectory: true)
        try FileManager.default.createDirectory(at: package, withIntermediateDirectories: true)
        let rawEvents = try events("legacy raw bytes").canonicalJSONLData()
        try rawEvents.write(to: package.appendingPathComponent("iphone_events.jsonl"), options: .atomic)
        let outboxRecord = ScarecrowOutboxRecord(
            sessionID: sessionID, createdAt: .init(), audioByteCount: Int64(audioBytes.count), audioSHA256: digest(audioBytes),
            eventsFileName: "iphone_events.jsonl", eventsByteCount: Int64(rawEvents.count), eventsSHA256: digest(rawEvents), state: .queued)
        let encoder = JSONEncoder(); encoder.dateEncodingStrategy = .iso8601
        try encoder.encode([outboxRecord]).write(to: outbox.appendingPathComponent("outbox_journal.json"), options: .atomic)

        let migrated = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory, migratingOutboxDirectory: outbox)
        try await migrated.start()
        let migratedValue = await migrated.record(for: sessionID)
        let record = try XCTUnwrap(migratedValue)
        XCTAssertEqual(record.eventsSHA256, digest(rawEvents))
        let migratedSidecarURL = try await migrated.validatedEventSidecarURL(for: sessionID)
        let migratedSidecar = try XCTUnwrap(migratedSidecarURL)
        XCTAssertEqual(try Data(contentsOf: migratedSidecar), rawEvents)
        XCTAssertEqual(try Data(contentsOf: package.appendingPathComponent("iphone_events.jsonl")), rawEvents)
    }

    func testMigrationDoesNotReplaceConflictingLibrarySidecar() async throws {
        let root = try temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let source = root.appendingPathComponent("source.wav")
        let audioBytes = try audio(at: source)
        let sessionID = "00000000-0000-4000-8000-000000000110"
        let libraryDirectory = root.appendingPathComponent("library")
        let initial = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory)
        try await initial.start()
        _ = try await initial.commitLocalRecording(sessionID: sessionID, createdAt: .init(), audioSourceURL: source, eventsAsset: events("library"))
        let librarySidecar = try Data(contentsOf: libraryDirectory.appendingPathComponent("Assets/\(sessionID)/iphone_events.jsonl"))

        let outbox = root.appendingPathComponent("outbox")
        let package = outbox.appendingPathComponent(sessionID, isDirectory: true)
        try FileManager.default.createDirectory(at: package, withIntermediateDirectories: true)
        let conflicting = try events("outbox conflict").canonicalJSONLData()
        try conflicting.write(to: package.appendingPathComponent("iphone_events.jsonl"), options: .atomic)
        let outboxRecord = ScarecrowOutboxRecord(
            sessionID: sessionID, createdAt: .init(), audioByteCount: Int64(audioBytes.count), audioSHA256: digest(audioBytes),
            eventsFileName: "iphone_events.jsonl", eventsByteCount: Int64(conflicting.count), eventsSHA256: digest(conflicting), state: .queued)
        let encoder = JSONEncoder(); encoder.dateEncodingStrategy = .iso8601
        try encoder.encode([outboxRecord]).write(to: outbox.appendingPathComponent("outbox_journal.json"), options: .atomic)

        let migrated = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory, migratingOutboxDirectory: outbox)
        try await migrated.start()
        XCTAssertEqual(try Data(contentsOf: libraryDirectory.appendingPathComponent("Assets/\(sessionID)/iphone_events.jsonl")), librarySidecar)
        let migratedRecord = await migrated.record(for: sessionID)
        XCTAssertEqual(migratedRecord?.eventsSHA256, digest(librarySidecar))
        XCTAssertTrue(migratedRecord?.isQuarantined ?? false)
    }

    func testMigrationConflictStaysQuarantinedDespiteEarlierPhoneSideFault() async throws {
        let root = try temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let source = root.appendingPathComponent("source.wav")
        let audioBytes = try audio(at: source)
        let sessionID = "00000000-0000-4000-8000-000000000113"
        let libraryDirectory = root.appendingPathComponent("library")
        let initial = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory)
        try await initial.start()
        _ = try await initial.commitLocalRecording(sessionID: sessionID, createdAt: .init(), audioSourceURL: source, eventsAsset: events("library"))
        try await initial.updateTransfer(
            sessionID: sessionID, state: .needsRetry, error: ScarecrowNearbyError.integrityMismatch.localizedDescription)

        let outbox = root.appendingPathComponent("outbox")
        let package = outbox.appendingPathComponent(sessionID, isDirectory: true)
        try FileManager.default.createDirectory(at: package, withIntermediateDirectories: true)
        let conflicting = try events("outbox conflict").canonicalJSONLData()
        try conflicting.write(to: package.appendingPathComponent("iphone_events.jsonl"), options: .atomic)
        let outboxRecord = ScarecrowOutboxRecord(
            sessionID: sessionID, createdAt: .init(), audioByteCount: Int64(audioBytes.count), audioSHA256: digest(audioBytes),
            eventsFileName: "iphone_events.jsonl", eventsByteCount: Int64(conflicting.count), eventsSHA256: digest(conflicting), state: .queued)
        let encoder = JSONEncoder(); encoder.dateEncodingStrategy = .iso8601
        try encoder.encode([outboxRecord]).write(to: outbox.appendingPathComponent("outbox_journal.json"), options: .atomic)

        let migrated = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory, migratingOutboxDirectory: outbox)
        try await migrated.start()
        let migratedRecord = await migrated.record(for: sessionID)
        XCTAssertEqual(migratedRecord?.isQuarantined, true, "a sidecar conflict outranks an earlier phone-side fault")
        XCTAssertEqual(migratedRecord?.quarantineReason, .metadataConflict)

        try FileManager.default.removeItem(at: outbox)
        let relaunched = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory)
        try await relaunched.start()
        let relaunchedRecord = await relaunched.record(for: sessionID)
        XCTAssertEqual(relaunchedRecord?.isQuarantined, true, "the persisted reason keeps the quarantine")
        XCTAssertFalse(ScarecrowRecordingResolver.resolve(try XCTUnwrap(relaunchedRecord)).enabledActions.contains(.retryToMac))
    }

    func testAudioOnlyRowsRemainReadableAndPermanentQuarantineIsIndependent() async throws {
        let root = try temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let source = root.appendingPathComponent("source.wav")
        _ = try audio(at: source)
        let audioOnlyID = "00000000-0000-4000-8000-000000000111"
        let library = ScarecrowRecordingLibrary(libraryDirectory: root.appendingPathComponent("library"))
        try await library.start()
        _ = try await library.commitLocalRecording(sessionID: audioOnlyID, createdAt: .init(), audioSourceURL: source)
        let audioOnlyURL = try await library.validatedAssetURL(for: audioOnlyID)
        let audioOnlyEventsURL = try await library.validatedEventSidecarURL(for: audioOnlyID)
        let audioOnlyValue = await library.record(for: audioOnlyID)
        let audioOnlyRecord = try XCTUnwrap(audioOnlyValue)
        XCTAssertNotNil(audioOnlyURL)
        XCTAssertNil(audioOnlyEventsURL)
        XCTAssertTrue(ScarecrowRecordingResolver.resolve(audioOnlyRecord).enabledActions.contains(.sendToMac))

        let quarantinedID = "00000000-0000-4000-8000-000000000112"
        let invalid = ScarecrowRecordingLibraryRecord(
            sessionID: quarantinedID, createdAt: .init(), audioByteCount: 1, audioSHA256: String(repeating: "a", count: 64),
            eventsFileName: "unexpected.jsonl", eventsByteCount: 1, eventsSHA256: String(repeating: "b", count: 64), hasVerifiedIPhoneAsset: true)
        let journal = root.appendingPathComponent("quarantine/recording_library.json")
        try FileManager.default.createDirectory(at: journal.deletingLastPathComponent(), withIntermediateDirectories: true)
        let encoder = JSONEncoder(); encoder.dateEncodingStrategy = .iso8601
        try encoder.encode([invalid]).write(to: journal, options: .atomic)
        let quarantinedLibrary = ScarecrowRecordingLibrary(libraryDirectory: journal.deletingLastPathComponent())
        try await quarantinedLibrary.start()
        let quarantinedValue = await quarantinedLibrary.record(for: quarantinedID)
        let quarantined = try XCTUnwrap(quarantinedValue)
        XCTAssertTrue(quarantined.isQuarantined)
        XCTAssertFalse(quarantined.isEventSidecarUnavailable)
        let actions = ScarecrowRecordingResolver.resolve(quarantined).enabledActions
        XCTAssertTrue(actions.contains(.rename), "metadata edits stay available on quarantined rows")
        XCTAssertFalse(actions.contains(.sendToMac))
        XCTAssertFalse(actions.contains(.retryToMac))
        try await quarantinedLibrary.editDetails(sessionID: quarantinedID, details: "kept")
        let editedValue = await quarantinedLibrary.record(for: quarantinedID)
        let edited = try XCTUnwrap(editedValue)
        XCTAssertEqual(edited.details, "kept")
        XCTAssertTrue(edited.isQuarantined)
    }
}
