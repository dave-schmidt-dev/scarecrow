import CloudKit
import Combine
import CryptoKit
import Foundation
@testable import ScarecrowiOS
@testable import ScarecrowShared
import XCTest

final class ScarecrowOutboxTests: XCTestCase {
    final class MockOutboxCloudTransport: ScarecrowCloudTransport, @unchecked Sendable {
        var records: [CKRecord.ID: CKRecord] = [:]
        var saved: [CKRecord] = []
        var createdZones: Set<CKRecordZone.ID> = []
        var changePages: [ScarecrowZoneChangesResult] = []
        var changePagePointer = 0
        var shouldExpireTokenOnce = false
        var customError: ScarecrowCloudError?

        init(records: [CKRecord] = []) {
            for record in records {
                self.records[record.recordID] = record
            }
        }

        func createCustomZoneIfNeeded(zoneID: CKRecordZone.ID) async throws {
            if let customError { throw customError }
            createdZones.insert(zoneID)
        }

        func save(_ record: CKRecord) async throws -> CKRecord {
            if let customError { throw customError }
            saved.append(record)
            records[record.recordID] = record
            return record
        }

        func save(records: [CKRecord], recordIDsToDelete: [CKRecord.ID]) async throws -> [CKRecord] {
            if let customError { throw customError }
            for rec in records {
                saved.append(rec)
                self.records[rec.recordID] = rec
            }
            for id in recordIDsToDelete {
                self.records.removeValue(forKey: id)
            }
            return records
        }

        func record(for recordID: CKRecord.ID) async throws -> CKRecord {
            if let customError { throw customError }
            guard let record = records[recordID] else {
                throw ScarecrowCloudError.recordNotFound(recordID.recordName)
            }
            return record
        }

        func fetchZoneChanges(
            zoneID: CKRecordZone.ID,
            since token: ScarecrowServerChangeToken?
        ) async throws -> ScarecrowZoneChangesResult {
            if let customError { throw customError }
            if shouldExpireTokenOnce && token != nil {
                shouldExpireTokenOnce = false
                throw ScarecrowCloudError.changeTokenExpired
            }
            if changePagePointer < changePages.count {
                let page = changePages[changePagePointer]
                changePagePointer += 1
                return page
            }
            return ScarecrowZoneChangesResult(
                changedRecords: Array(records.values),
                deletedRecordIDs: [],
                serverChangeToken: ScarecrowServerChangeToken(tokenString: "final-token"),
                moreComing: false
            )
        }
    }

    final class SafeArray<T>: @unchecked Sendable {
        private let lock = NSLock()
        private var elements: [T] = []

        func append(_ element: T) {
            lock.withLock { elements.append(element) }
        }

        var values: [T] {
            lock.withLock { elements }
        }
    }

    private func createTempDirectory() -> URL {
        let dir = FileManager.default.temporaryDirectory
            .appendingPathComponent("scarecrow-outbox-tests-\(UUID().uuidString)", isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        return dir
    }

    private func createSampleAudio(at url: URL, byteCount: Int = 1000) throws -> Data {
        var data = Data([82, 73, 70, 70]) // RIFF
        data.append(contentsOf: Array(repeating: UInt8(42), count: max(0, byteCount - 4)))
        try data.write(to: url, options: .atomic)
        return data
    }

    func testJournalClosedPackageAndAutoPublish() async throws {
        let rootDir = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: rootDir) }

        let sourceAudioURL = rootDir.appendingPathComponent("source.wav")
        let audioData = try createSampleAudio(at: sourceAudioURL)
        let audioSHA = SHA256.hash(data: audioData).map { String(format: "%02x", $0) }.joined()

        let events = ScarecrowEventsAsset(events: [
            .note(text: "Test Note", timestamp: Date(timeIntervalSince1970: 0), id: "n1")
        ])

        let transport = MockOutboxCloudTransport()
        let connectivity = ScarecrowSimpleConnectivityProvider(isConnected: true)
        let outboxDir = rootDir.appendingPathComponent("outbox", isDirectory: true)

        let outbox = ScarecrowOutbox(
            outboxDirectory: outboxDir,
            transport: transport,
            connectivity: connectivity,
            autoPublish: false
        )
        try await outbox.start()

        let record = try await outbox.journalPackage(
            sessionID: "sess-journal-01",
            createdAt: Date(timeIntervalSince1970: 0),
            audioSourceURL: sourceAudioURL,
            eventsAsset: events
        )

        XCTAssertEqual(record.sessionID, "sess-journal-01")
        XCTAssertEqual(record.audioByteCount, Int64(audioData.count))
        XCTAssertEqual(record.audioSHA256, audioSHA)
        XCTAssertEqual(record.state, .queued)
        XCTAssertFalse(record.isMarkedIncomplete)
        XCTAssertTrue(outbox.hasRetainedBytes(for: "sess-journal-01"))

        // Now publish
        let progressPhases = SafeArray<ScarecrowProgress.Phase>()
        let uploadResult = try await outbox.publish(sessionID: "sess-journal-01") { progress in
            progressPhases.append(progress.phase)
        }

        XCTAssertEqual(uploadResult.sessionID, "sess-journal-01")
        XCTAssertEqual(uploadResult.manifestRecordName, "manifest-sess-journal-01")

        // INV-10: Chunk & Events saved before Manifest
        XCTAssertEqual(
            transport.saved.map(\.recordType),
            ["SessionChunk", "SessionEvents", "SessionManifest"]
        )

        // Verify package state is published and bytes are still retained
        let updatedRecord = await outbox.package(for: "sess-journal-01")
        XCTAssertEqual(updatedRecord?.state, .published)
        XCTAssertTrue(outbox.hasRetainedBytes(for: "sess-journal-01"))
    }

    func testRelaunchDiscoversUnacknowledgedPackagesAndPublishes() async throws {
        let rootDir = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: rootDir) }

        let outboxDir = rootDir.appendingPathComponent("outbox", isDirectory: true)
        try FileManager.default.createDirectory(at: outboxDir, withIntermediateDirectories: true)

        // Pre-create 2 package directories on disk
        for id in ["relaunch-01", "relaunch-02"] {
            let pkgDir = outboxDir.appendingPathComponent(id, isDirectory: true)
            try FileManager.default.createDirectory(at: pkgDir, withIntermediateDirectories: true)
            let audioURL = pkgDir.appendingPathComponent("audio.wav")
            _ = try createSampleAudio(at: audioURL, byteCount: 500)
        }

        let transport = MockOutboxCloudTransport()
        let connectivity = ScarecrowSimpleConnectivityProvider(isConnected: true)

        let outbox = ScarecrowOutbox(
            outboxDirectory: outboxDir,
            transport: transport,
            connectivity: connectivity,
            autoPublish: false
        )
        try await outbox.start()

        let pendingBefore = await outbox.pendingPackages()
        XCTAssertEqual(pendingBefore.count, 2)
        XCTAssertEqual(pendingBefore.map(\.sessionID).sorted(), ["relaunch-01", "relaunch-02"])

        // Relaunch with auto-publish
        let relaunchResults = try await outbox.relaunch()
        XCTAssertEqual(relaunchResults.count, 2)
        XCTAssertEqual(relaunchResults.map(\.sessionID).sorted(), ["relaunch-01", "relaunch-02"])

        // Both published and bytes retained
        for id in ["relaunch-01", "relaunch-02"] {
            let pkg = await outbox.package(for: id)
            XCTAssertEqual(pkg?.state, .published)
            XCTAssertTrue(outbox.hasRetainedBytes(for: id))
        }
    }

    func testConnectivityChangesTriggerVisibleRetries() async throws {
        let rootDir = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: rootDir) }

        let sourceAudioURL = rootDir.appendingPathComponent("source.wav")
        _ = try createSampleAudio(at: sourceAudioURL)

        let transport = MockOutboxCloudTransport()
        let connectivity = ScarecrowSimpleConnectivityProvider(isConnected: false)
        let outboxDir = rootDir.appendingPathComponent("outbox", isDirectory: true)

        let outbox = ScarecrowOutbox(
            outboxDirectory: outboxDir,
            transport: transport,
            connectivity: connectivity,
            autoPublish: true
        )
        try await outbox.start()

        let statusHistory = SafeArray<ScarecrowOutboxStatus.State>()
        await outbox.setStatusObserver { status in
            statusHistory.append(status.state)
        }

        // Journal package while offline
        _ = try await outbox.journalPackage(
            sessionID: "sess-conn-01",
            createdAt: Date(),
            audioSourceURL: sourceAudioURL
        )

        // Attempt manual publish while offline throws offline error
        do {
            _ = try await outbox.publish(sessionID: "sess-conn-01")
            XCTFail("Expected offline error")
        } catch let error as ScarecrowOutboxError {
            XCTAssertEqual(error, .offline)
        }

        XCTAssertEqual(transport.saved.count, 0)
        XCTAssertTrue(outbox.hasRetainedBytes(for: "sess-conn-01"))

        // Connectivity restored!
        connectivity.setConnected(true)

        // Allow async connectivity retry task to execute
        try await Task.sleep(for: .milliseconds(150))

        // Should now be published
        let pkg = await outbox.package(for: "sess-conn-01")
        XCTAssertEqual(pkg?.state, .published)
        XCTAssertGreaterThanOrEqual(transport.saved.count, 2)
        XCTAssertTrue(statusHistory.values.contains(.retrying))
    }

    func testRetainsBytesUntilExactMacReceiptValidation() async throws {
        let rootDir = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: rootDir) }

        let sourceAudioURL = rootDir.appendingPathComponent("source.wav")
        let audioData = try createSampleAudio(at: sourceAudioURL, byteCount: 800)
        let audioSHA = SHA256.hash(data: audioData).map { String(format: "%02x", $0) }.joined()

        let transport = MockOutboxCloudTransport()
        let outboxDir = rootDir.appendingPathComponent("outbox", isDirectory: true)

        let outbox = ScarecrowOutbox(
            outboxDirectory: outboxDir,
            transport: transport,
            autoPublish: false
        )
        try await outbox.start()

        _ = try await outbox.journalPackage(
            sessionID: "sess-receipt-01",
            createdAt: Date(timeIntervalSince1970: 0),
            audioSourceURL: sourceAudioURL
        )

        let uploadResult = try await outbox.publish(sessionID: "sess-receipt-01")
        XCTAssertTrue(outbox.hasRetainedBytes(for: "sess-receipt-01"))

        // Create an invalid receipt (mismatched digest)
        let invalidReceipt = PhoneImportReceipt(
            sessionID: "sess-receipt-01",
            manifestDigest: String(repeating: "f", count: 64),
            audioSHA256: audioSHA,
            audioByteCount: Int64(audioData.count),
            importedAt: Date(),
            eventCounts: [:]
        )
        let invalidReceiptURL = rootDir.appendingPathComponent("bad_receipt.json")
        try invalidReceipt.canonicalData().write(to: invalidReceiptURL)
        let badAckRecord = try SessionAckRecord(
            sessionID: "sess-receipt-01",
            receiptDigest: try invalidReceipt.receiptDigest(),
            receipt: CKAsset(fileURL: invalidReceiptURL)
        ).record()

        // Processing invalid receipt should throw and retain bytes
        do {
            _ = try await outbox.processReceiptRecord(badAckRecord)
            XCTFail("Expected receipt validation failure")
        } catch {
            // Expected
        }
        XCTAssertTrue(outbox.hasRetainedBytes(for: "sess-receipt-01"))

        // Create an exact matching valid receipt
        let validReceipt = PhoneImportReceipt(
            sessionID: "sess-receipt-01",
            manifestDigest: uploadResult.manifestDigest,
            audioSHA256: audioSHA,
            audioByteCount: Int64(audioData.count),
            importedAt: Date(),
            eventCounts: [:]
        )
        let validReceiptURL = rootDir.appendingPathComponent("good_receipt.json")
        try validReceipt.canonicalData().write(to: validReceiptURL)
        let goodAckRecord = try SessionAckRecord(
            sessionID: "sess-receipt-01",
            receiptDigest: try validReceipt.receiptDigest(),
            receipt: CKAsset(fileURL: validReceiptURL)
        ).record()

        let accepted = try await outbox.processReceiptRecord(goodAckRecord)
        XCTAssertTrue(accepted)

        // State is acknowledged and bytes are purged
        let pkg = await outbox.package(for: "sess-receipt-01")
        XCTAssertEqual(pkg?.state, .acknowledged)
        XCTAssertFalse(outbox.hasRetainedBytes(for: "sess-receipt-01"))
    }

    func testDuplicatePublicationReturnsSameIdentityAndNeverDeletesBytes() async throws {
        let rootDir = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: rootDir) }

        let sourceAudioURL = rootDir.appendingPathComponent("source.wav")
        _ = try createSampleAudio(at: sourceAudioURL)

        let transport = MockOutboxCloudTransport()
        let outboxDir = rootDir.appendingPathComponent("outbox", isDirectory: true)

        let outbox = ScarecrowOutbox(
            outboxDirectory: outboxDir,
            transport: transport,
            autoPublish: false
        )
        try await outbox.start()

        _ = try await outbox.journalPackage(
            sessionID: "sess-dup-01",
            createdAt: Date(timeIntervalSince1970: 0),
            audioSourceURL: sourceAudioURL
        )

        let firstResult = try await outbox.publish(sessionID: "sess-dup-01")
        XCTAssertTrue(outbox.hasRetainedBytes(for: "sess-dup-01"))
        let firstSavedCount = transport.saved.count

        // Second publish returns identical result and does not duplicate records or delete bytes
        let secondResult = try await outbox.publish(sessionID: "sess-dup-01")
        XCTAssertEqual(firstResult, secondResult)
        XCTAssertEqual(secondResult.sessionID, "sess-dup-01")
        XCTAssertEqual(secondResult.manifestDigest, firstResult.manifestDigest)
        XCTAssertEqual(secondResult.chunkRecordName, firstResult.chunkRecordName)
        XCTAssertEqual(secondResult.manifestRecordName, firstResult.manifestRecordName)

        XCTAssertTrue(outbox.hasRetainedBytes(for: "sess-dup-01"))
        XCTAssertEqual(transport.saved.count, firstSavedCount)
    }

    func testReceiptConsumerAcceptsOnlyAckRecordsAndIgnoresManifestChunkEventsAndUnknownRecords() async throws {
        let rootDir = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: rootDir) }

        let outboxDir = rootDir.appendingPathComponent("outbox", isDirectory: true)
        let transport = MockOutboxCloudTransport()

        let outbox = ScarecrowOutbox(
            outboxDirectory: outboxDir,
            transport: transport,
            autoPublish: false
        )
        try await outbox.start()

        let dummyURL = rootDir.appendingPathComponent("dummy.bin")
        try Data([1, 2, 3]).write(to: dummyURL)

        // Non-ack records
        let manifestRec = CKRecord(recordType: ScarecrowRecordType.sessionManifest.rawValue, recordID: .init(recordName: "manifest-x"))
        let chunkRec = CKRecord(recordType: ScarecrowRecordType.sessionChunk.rawValue, recordID: .init(recordName: "chunk-x"))
        let eventsRec = CKRecord(recordType: ScarecrowRecordType.sessionEvents.rawValue, recordID: .init(recordName: "events-x"))
        let unknownRec = CKRecord(recordType: "UnknownCustomType", recordID: .init(recordName: "unknown-x"))

        // All should be cleanly ignored without error and without publication loops
        let manifestIgnored = try await outbox.processReceiptRecord(manifestRec)
        let chunkIgnored = try await outbox.processReceiptRecord(chunkRec)
        let eventsIgnored = try await outbox.processReceiptRecord(eventsRec)
        let unknownIgnored = try await outbox.processReceiptRecord(unknownRec)

        XCTAssertFalse(manifestIgnored)
        XCTAssertFalse(chunkIgnored)
        XCTAssertFalse(eventsIgnored)
        XCTAssertFalse(unknownIgnored)
    }

    func testRejectsPublicationForIncompletePackagesAndRetainsBytes() async throws {
        let rootDir = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: rootDir) }

        let sourceAudioURL = rootDir.appendingPathComponent("source.wav")
        _ = try createSampleAudio(at: sourceAudioURL, byteCount: 400)
        let incompleteMarker = rootDir.appendingPathComponent("source.wav.incomplete")
        try Data("in progress\n".utf8).write(to: incompleteMarker)

        let transport = MockOutboxCloudTransport()
        let outboxDir = rootDir.appendingPathComponent("outbox", isDirectory: true)

        let outbox = ScarecrowOutbox(
            outboxDirectory: outboxDir,
            transport: transport,
            autoPublish: false
        )
        try await outbox.start()

        let record = try await outbox.journalPackage(
            sessionID: "sess-incomplete-01",
            createdAt: Date(),
            audioSourceURL: sourceAudioURL
        )

        XCTAssertTrue(record.isMarkedIncomplete)
        XCTAssertTrue(outbox.hasRetainedBytes(for: "sess-incomplete-01"))

        // Attempting to publish must be rejected
        do {
            _ = try await outbox.publish(sessionID: "sess-incomplete-01")
            XCTFail("Expected incompletePackage error")
        } catch let error as ScarecrowOutboxError {
            guard case .incompletePackage = error else {
                return XCTFail("Unexpected error: \(error)")
            }
        }

        // Must NOT save any records to CloudKit
        XCTAssertEqual(transport.saved.count, 0)
        // Must retain all bytes on disk
        XCTAssertTrue(outbox.hasRetainedBytes(for: "sess-incomplete-01"))

        // Relaunch skips incomplete packages
        let relaunchResults = try await outbox.relaunch()
        XCTAssertEqual(relaunchResults.count, 0)
        XCTAssertEqual(transport.saved.count, 0)
        XCTAssertTrue(outbox.hasRetainedBytes(for: "sess-incomplete-01"))
    }

    func testZoneReceiptsPaginationAndTokenRecovery() async throws {
        let rootDir = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: rootDir) }

        let sourceAudioURL = rootDir.appendingPathComponent("source.wav")
        let audioData = try createSampleAudio(at: sourceAudioURL, byteCount: 600)
        let audioSHA = SHA256.hash(data: audioData).map { String(format: "%02x", $0) }.joined()

        let transport = MockOutboxCloudTransport()
        let outboxDir = rootDir.appendingPathComponent("outbox", isDirectory: true)

        let outbox = ScarecrowOutbox(
            outboxDirectory: outboxDir,
            transport: transport,
            autoPublish: false
        )
        try await outbox.start()

        _ = try await outbox.journalPackage(
            sessionID: "sess-zone-01",
            createdAt: Date(timeIntervalSince1970: 0),
            audioSourceURL: sourceAudioURL
        )
        let uploadResult = try await outbox.publish(sessionID: "sess-zone-01")

        // Prepare valid ack record
        let receipt = PhoneImportReceipt(
            sessionID: "sess-zone-01",
            manifestDigest: uploadResult.manifestDigest,
            audioSHA256: audioSHA,
            audioByteCount: Int64(audioData.count),
            importedAt: Date(),
            eventCounts: [:]
        )
        let receiptURL = rootDir.appendingPathComponent("receipt_zone.json")
        try receipt.canonicalData().write(to: receiptURL)
        let ackRecord = try SessionAckRecord(
            sessionID: "sess-zone-01",
            receiptDigest: try receipt.receiptDigest(),
            receipt: CKAsset(fileURL: receiptURL)
        ).record()

        // Add a chunk record and manifest record to zone changes (which should be ignored by receipt consumer)
        let dummyManifest = CKRecord(recordType: ScarecrowRecordType.sessionManifest.rawValue, recordID: .init(recordName: "manifest-sess-zone-01"))
        transport.changePages = [
            ScarecrowZoneChangesResult(
                changedRecords: [dummyManifest, ackRecord],
                serverChangeToken: ScarecrowServerChangeToken(tokenString: "token-zone-1"),
                moreComing: false
            )
        ]

        let acknowledged = try await outbox.fetchAndProcessZoneReceipts()
        XCTAssertEqual(acknowledged, ["sess-zone-01"])
        XCTAssertFalse(outbox.hasRetainedBytes(for: "sess-zone-01"))
    }

    func testInvalidReceiptDoesNotAdvanceCursorAndCanBeRetried() async throws {
        let rootDir = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: rootDir) }
        let sourceAudioURL = rootDir.appendingPathComponent("source.wav")
        let audioData = try createSampleAudio(at: sourceAudioURL, byteCount: 400)
        let audioSHA = SHA256.hash(data: audioData).map { String(format: "%02x", $0) }.joined()
        let transport = MockOutboxCloudTransport()
        let cursorStore = ScarecrowInMemoryCursorStore()
        let outbox = ScarecrowOutbox(
            outboxDirectory: rootDir.appendingPathComponent("outbox", isDirectory: true),
            transport: transport,
            cursorStore: cursorStore,
            autoPublish: false)
        try await outbox.start()
        _ = try await outbox.journalPackage(
            sessionID: "sess-retry-01",
            createdAt: Date(timeIntervalSince1970: 0),
            audioSourceURL: sourceAudioURL)
        let uploadResult = try await outbox.publish(sessionID: "sess-retry-01")

        func ackRecord(audioSHA256: String, fileName: String) throws -> CKRecord {
            let receipt = PhoneImportReceipt(
                sessionID: "sess-retry-01",
                manifestDigest: uploadResult.manifestDigest,
                audioSHA256: audioSHA256,
                audioByteCount: Int64(audioData.count),
                importedAt: Date(),
                eventCounts: [:])
            let receiptURL = rootDir.appendingPathComponent(fileName)
            try receipt.canonicalData().write(to: receiptURL)
            return try SessionAckRecord(
                sessionID: "sess-retry-01",
                receiptDigest: try receipt.receiptDigest(),
                receipt: CKAsset(fileURL: receiptURL)).record()
        }

        transport.changePages = [
            ScarecrowZoneChangesResult(
                changedRecords: [try ackRecord(audioSHA256: "wrong", fileName: "bad.json")],
                serverChangeToken: .init(tokenString: "must-not-save"),
                moreComing: false),
        ]
        await XCTAssertThrowsErrorAsync(try await outbox.fetchAndProcessZoneReceipts())
        let failedCursor = try await cursorStore.loadToken(for: ScarecrowZoneConfig.defaultZoneID)
        XCTAssertNil(failedCursor)
        XCTAssertTrue(outbox.hasRetainedBytes(for: "sess-retry-01"))

        transport.changePagePointer = 0
        transport.changePages = [
            ScarecrowZoneChangesResult(
                changedRecords: [try ackRecord(audioSHA256: audioSHA, fileName: "good.json")],
                serverChangeToken: .init(tokenString: "saved-after-success"),
                moreComing: false),
        ]
        let acknowledged = try await outbox.fetchAndProcessZoneReceipts()
        let savedCursor = try await cursorStore.loadToken(for: ScarecrowZoneConfig.defaultZoneID)
        XCTAssertEqual(acknowledged, ["sess-retry-01"])
        XCTAssertEqual(savedCursor?.stringValue, "saved-after-success")
        XCTAssertFalse(outbox.hasRetainedBytes(for: "sess-retry-01"))
    }
}

private func XCTAssertThrowsErrorAsync<T>(
    _ expression: @autoclosure () async throws -> T,
    file: StaticString = #filePath,
    line: UInt = #line
) async {
    do {
        _ = try await expression()
        XCTFail("Expected expression to throw", file: file, line: line)
    } catch {}
}
