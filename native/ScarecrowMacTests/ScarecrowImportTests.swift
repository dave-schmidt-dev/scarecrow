import CloudKit
import CryptoKit
import Foundation
import XCTest
import ScarecrowMac
import ScarecrowShared

final class ScarecrowImportTests: XCTestCase {
    func testZoneClassificationDoesNotLoopMacAcknowledgement() throws {
        let zone = ScarecrowZoneConfig.defaultZoneID
        let manifest = CKRecord(
            recordType: ScarecrowRecordType.sessionManifest.rawValue,
            recordID: .init(recordName: "manifest-a", zoneID: zone)
        )
        let ack = CKRecord(
            recordType: ScarecrowRecordType.sessionAck.rawValue,
            recordID: .init(recordName: "ack-a", zoneID: zone)
        )
        let future = CKRecord(
            recordType: "FutureRecord",
            recordID: .init(recordName: "future-a", zoneID: zone)
        )
        let deleted = CKRecord.ID(recordName: "deleted-a", zoneID: zone)

        if case .package = ScarecrowMacZoneChange.classify(record: manifest) {} else {
            XCTFail("manifest must be a package")
        }
        if case .acknowledgement = ScarecrowMacZoneChange.classify(record: ack) {} else {
            XCTFail("Mac receipt must be ignored, never imported")
        }
        if case .unknown = ScarecrowMacZoneChange.classify(record: future) {} else {
            XCTFail("future record must be classified unknown")
        }
        XCTAssertEqual(ScarecrowMacZoneChange.deletion(deleted).recordName, "deleted-a")
    }

    func testCursorAdvancesOnlyAfterEveryTerminalDisposition() async throws {
        let fixture = try ImportFixture()
        let token = ScarecrowServerChangeToken(tokenString: "token-1")
        let transport = ImportTransport(
            results: [.init(
                changedRecords: fixture.packageRecords + [fixture.ackRecord, fixture.unknownRecord],
                deletedRecordIDs: [fixture.deletedID],
                serverChangeToken: token
            )]
        )
        let cursor = ImportCursor()
        let receiver = ImportReceiver(outcomes: fixture.packageRecords.reduce(into: [:]) {
            $0[$1.recordID.recordName] = .imported
        })
        let dispositions = ImportDispositions()
        let sync = ScarecrowMacZoneSync(
            transport: transport,
            cursorStore: cursor,
            receiver: receiver,
            dispositions: dispositions
        )

        let result = try await sync.consumeUnseenChanges(onProgress: { _ in })

        let savedTokens = await cursor.savedTokens
        let receivedNames = await receiver.receivedNames.sorted()
        XCTAssertEqual(savedTokens, [token])
        XCTAssertEqual(receivedNames, fixture.packageRecords.map(\.recordID.recordName).sorted())
        XCTAssertEqual(result[fixture.ackRecord.recordID.recordName], .ignoredAcknowledgement)
        XCTAssertEqual(result[fixture.unknownRecord.recordID.recordName], .ignoredUnknown)
        XCTAssertEqual(result[fixture.deletedID.recordName], .notedDeletion)
    }

    func testReceiverFailureLeavesCursorUnchanged() async throws {
        let fixture = try ImportFixture()
        let token = ScarecrowServerChangeToken(tokenString: "token-fail")
        let transport = ImportTransport(results: [.init(
            changedRecords: fixture.packageRecords,
            serverChangeToken: token
        )])
        let cursor = ImportCursor()
        let receiver = ImportReceiver(outcomes: [:])
        let sync = ScarecrowMacZoneSync(
            transport: transport,
            cursorStore: cursor,
            receiver: receiver,
            dispositions: ImportDispositions()
        )

        do {
            _ = try await sync.consumeUnseenChanges(onProgress: { _ in })
            XCTFail("missing terminal disposition must fail closed")
        } catch {}
        let savedTokens = await cursor.savedTokens
        XCTAssertTrue(savedTokens.isEmpty)
    }

    func testProductionReceiverCommitsReceiptIndexMarkerThenAckAndReplays() async throws {
        let fixture = try ImportFixture()
        let destination = try temporaryImportDirectory()
        let transport = ImportTransport(results: [])
        let receiver = ScarecrowMacCanonicalPackageReceiver(
            transport: transport,
            recordingsDirectory: destination
        )

        let first = try await receiver.receive(
            packageRecords: fixture.packageRecords,
            onProgress: { _ in }
        )
        XCTAssertTrue(first.values.allSatisfy { $0 == .imported })
        let visible = try FileManager.default.contentsOfDirectory(
            at: destination,
            includingPropertiesForKeys: nil
        ).first { $0.lastPathComponent.hasSuffix("_phone") }
        let session = try XCTUnwrap(visible)
        XCTAssertTrue(FileManager.default.fileExists(atPath: session.appendingPathComponent("audio.wav").path))
        XCTAssertTrue(FileManager.default.fileExists(atPath: session.appendingPathComponent("transcript.jsonl").path))
        XCTAssertTrue(FileManager.default.fileExists(atPath: session.appendingPathComponent("phone_import.json").path))
        XCTAssertTrue(FileManager.default.fileExists(atPath: session.appendingPathComponent(".active").path))
        let markerData = try Data(contentsOf: session.appendingPathComponent(".active"))
        let marker = try XCTUnwrap(
            JSONSerialization.jsonObject(with: markerData) as? [String: Any]
        )
        XCTAssertEqual(marker["pid"] as? Int, Int(ProcessInfo.processInfo.processIdentifier))
        XCTAssertGreaterThan(try XCTUnwrap(marker["create_time"] as? Double), 0)
        let index = try Data(contentsOf: destination.appendingPathComponent(".native-import-index.json"))
        XCTAssertTrue(String(decoding: index, as: UTF8.self).contains(fixture.sessionID))
        let firstSavedTypes = await transport.savedTypes
        XCTAssertEqual(firstSavedTypes, [ScarecrowRecordType.sessionAck.rawValue])

        let replay = try await receiver.receive(
            packageRecords: fixture.packageRecords,
            onProgress: { _ in }
        )
        XCTAssertTrue(replay.values.allSatisfy { $0 == .duplicate })
        let savedTypeCount = await transport.savedTypes.count
        XCTAssertEqual(savedTypeCount, 2)

        try Data("corrupt".utf8).write(to: session.appendingPathComponent("audio.wav"))
        let corruptReplay = try await receiver.receive(
            packageRecords: fixture.packageRecords,
            onProgress: { _ in }
        )
        XCTAssertTrue(corruptReplay.values.allSatisfy { $0 == .quarantined })
        let finalSavedTypeCount = await transport.savedTypes.count
        XCTAssertEqual(finalSavedTypeCount, 2, "corrupt canonical bytes must not be acked")
    }

    func testDestinationIndexRepairRejectsCorruptOptionalEvents() async throws {
        let fixture = try ImportFixture()
        let destination = try temporaryImportDirectory()
        let transport = ImportTransport(results: [])
        let receiver = ScarecrowMacCanonicalPackageReceiver(
            transport: transport,
            recordingsDirectory: destination
        )
        _ = try await receiver.receive(packageRecords: fixture.packageRecords, onProgress: { _ in })
        let session = try XCTUnwrap(
            try FileManager.default.contentsOfDirectory(
                at: destination,
                includingPropertiesForKeys: nil
            ).first { $0.lastPathComponent.hasSuffix("_phone") }
        )
        try FileManager.default.removeItem(
            at: destination.appendingPathComponent(".native-import-index.json")
        )
        try Data("torn-events".utf8).write(
            to: session.appendingPathComponent("transcript.jsonl")
        )

        let replay = try await receiver.receive(
            packageRecords: fixture.packageRecords,
            onProgress: { _ in }
        )

        XCTAssertTrue(replay.values.allSatisfy { $0 == .quarantined })
        let savedCount = await transport.savedTypes.count
        XCTAssertEqual(savedCount, 1, "torn events must not be acknowledged")
        XCTAssertFalse(
            FileManager.default.fileExists(
                atPath: destination.appendingPathComponent(".native-import-index.json").path
            )
        )
    }

    func testDurabilityFailureBeforeIndexCommitNeverAcknowledges() async throws {
        let fixture = try ImportFixture()
        let destination = try temporaryImportDirectory()
        let transport = ImportTransport(results: [])
        let durability = FailingImportDurability(failingFile: ".native-import-index.json")
        let receiver = ScarecrowMacCanonicalPackageReceiver(
            transport: transport,
            recordingsDirectory: destination,
            durability: durability
        )

        do {
            _ = try await receiver.receive(
                packageRecords: fixture.packageRecords,
                onProgress: { _ in }
            )
            XCTFail("failed durable index flush must abort before acknowledgement")
        } catch {}

        XCTAssertTrue(durability.synchronizedFiles.contains(".native-import-index.json"))
        let savedTypes = await transport.savedTypes
        XCTAssertTrue(savedTypes.isEmpty, "ACK must follow a fully durable commit")
    }

    func testLaunchNotificationAndBoundedForegroundRefreshNeedNoSessionID() async throws {
        let transport = ImportTransport(results: Array(repeating: .init(
            changedRecords: [],
            serverChangeToken: ScarecrowServerChangeToken(tokenString: "next")
        ), count: 3))
        let sync = ScarecrowMacZoneSync(
            transport: transport,
            cursorStore: ImportCursor(),
            receiver: ImportReceiver(outcomes: [:]),
            dispositions: ImportDispositions()
        )
        final class Clock: @unchecked Sendable {
            var date = Date(timeIntervalSince1970: 0)
        }
        let clock = Clock()
        let scheduler = ScarecrowMacImportScheduler(
            sync: sync,
            foregroundInterval: 30,
            now: { clock.date }
        )

        try await scheduler.launch(onProgress: { _ in })
        try await scheduler.cloudKitNotification(onProgress: { _ in })
        try await scheduler.foregroundRefresh(onProgress: { _ in })
        try await scheduler.foregroundRefresh(onProgress: { _ in })
        clock.date = clock.date.addingTimeInterval(31)
        try await scheduler.foregroundRefresh(onProgress: { _ in })

        let fetchCount = await transport.fetchCount
        XCTAssertEqual(fetchCount, 4)
    }
}

private actor ImportCursor: ScarecrowCursorStore {
    var token: ScarecrowServerChangeToken?
    var savedTokens: [ScarecrowServerChangeToken?] = []

    func loadToken(for zoneID: CKRecordZone.ID) async throws -> ScarecrowServerChangeToken? { token }
    func saveToken(_ token: ScarecrowServerChangeToken?, for zoneID: CKRecordZone.ID) async throws {
        self.token = token
        savedTokens.append(token)
    }
    func resetToken(for zoneID: CKRecordZone.ID) async throws { token = nil }
}

private actor ImportDispositions: ScarecrowMacDispositionStoring {
    var values: [String: ScarecrowMacImportDisposition] = [:]
    func save(_ disposition: ScarecrowMacImportDisposition, recordName: String) async throws {
        values[recordName] = disposition
    }
}

private actor ImportReceiver: ScarecrowMacImportReceiving {
    let outcomes: [String: ScarecrowMacImportDisposition]
    var receivedNames: [String] = []
    init(outcomes: [String: ScarecrowMacImportDisposition]) { self.outcomes = outcomes }
    func receive(
        packageRecords: [CKRecord],
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws -> [String: ScarecrowMacImportDisposition] {
        receivedNames.append(contentsOf: packageRecords.map(\.recordID.recordName))
        return outcomes
    }
}

private actor ImportTransport: ScarecrowCloudTransport {
    var results: [ScarecrowZoneChangesResult]
    var savedTypes: [String] = []
    var fetchCount = 0

    init(results: [ScarecrowZoneChangesResult]) { self.results = results }
    func save(_ record: CKRecord) async throws -> CKRecord {
        savedTypes.append(record.recordType)
        return record
    }
    func record(for recordID: CKRecord.ID) async throws -> CKRecord {
        throw ScarecrowCloudError.recordNotFound(recordID.recordName)
    }
    func createCustomZoneIfNeeded(zoneID: CKRecordZone.ID) async throws {}
    func save(records: [CKRecord], recordIDsToDelete: [CKRecord.ID]) async throws -> [CKRecord] { records }
    func fetchZoneChanges(
        zoneID: CKRecordZone.ID,
        since token: ScarecrowServerChangeToken?
    ) async throws -> ScarecrowZoneChangesResult {
        fetchCount += 1
        if results.isEmpty {
            return .init(changedRecords: [], serverChangeToken: token)
        }
        return results.removeFirst()
    }
}

private final class FailingImportDurability: ScarecrowMacImportDurability, @unchecked Sendable {
    private let lock = NSLock()
    private let failingFile: String
    private var files: [String] = []

    init(failingFile: String) {
        self.failingFile = failingFile
    }

    var synchronizedFiles: [String] {
        lock.withLock { files }
    }

    func synchronizeFile(at url: URL) throws {
        try lock.withLock {
            files.append(url.lastPathComponent)
            if url.lastPathComponent == failingFile {
                throw CocoaError(.fileWriteUnknown)
            }
        }
    }

    func synchronizeDirectory(at url: URL) throws {}
}

private struct ImportFixture {
    let sessionID = "phone-fixture-01"
    let packageRecords: [CKRecord]
    let ackRecord: CKRecord
    let unknownRecord: CKRecord
    let deletedID: CKRecord.ID

    init() throws {
        let directory = try temporaryImportDirectory()
        let audio = Data("closed-audio".utf8)
        let audioURL = directory.appendingPathComponent("audio.wav")
        try audio.write(to: audioURL)
        let audioDigest = SHA256.hash(data: audio).map { String(format: "%02x", $0) }.joined()
        let events = ScarecrowEventsAsset(events: [
            ScarecrowSessionEvent(
                kind: .note,
                timestamp: Date(timeIntervalSince1970: 0),
                text: "hello"
            ),
        ])
        let eventsData = try events.canonicalJSONLData()
        let eventsURL = directory.appendingPathComponent("events.jsonl")
        try eventsData.write(to: eventsURL)
        let eventsDigest = SHA256.hash(data: eventsData).map { String(format: "%02x", $0) }.joined()
        let made = try SessionManifestDocument.make(
            sessionID: sessionID,
            chunkSHA256: audioDigest,
            chunkBytes: Int64(audio.count),
            eventsSHA256: eventsDigest,
            eventsBytes: Int64(eventsData.count),
            createdAt: Date(timeIntervalSince1970: 1_777_000_000)
        )
        let manifestURL = directory.appendingPathComponent("manifest.json")
        try made.document.canonicalData().write(to: manifestURL)
        let manifest = try SessionManifestRecord(
            sessionID: sessionID,
            manifestDigest: made.manifestDigest,
            manifest: CKAsset(fileURL: manifestURL),
            totalBytes: Int64(audio.count),
            version: 2,
            eventsAsset: CKAsset(fileURL: eventsURL),
            eventsBytes: Int64(eventsData.count),
            eventsSHA256: eventsDigest
        ).record()
        let chunk = try SessionChunkRecord(
            sessionID: sessionID,
            sha256: audioDigest,
            manifestDigest: made.manifestDigest,
            bytes: CKAsset(fileURL: audioURL)
        ).record()
        let eventRecord = try SessionEventsRecord(
            sessionID: sessionID,
            sha256: eventsDigest,
            manifestDigest: made.manifestDigest,
            events: CKAsset(fileURL: eventsURL),
            totalBytes: Int64(eventsData.count)
        ).record()
        packageRecords = [manifest, chunk, eventRecord]
        let receiptURL = directory.appendingPathComponent("receipt.json")
        try Data("receipt".utf8).write(to: receiptURL)
        ackRecord = try SessionAckRecord(
            sessionID: sessionID,
            receiptDigest: String(repeating: "a", count: 64),
            receipt: CKAsset(fileURL: receiptURL)
        ).record()
        unknownRecord = CKRecord(
            recordType: "FutureRecord",
            recordID: .init(recordName: "future", zoneID: ScarecrowZoneConfig.defaultZoneID)
        )
        deletedID = .init(recordName: "deleted", zoneID: ScarecrowZoneConfig.defaultZoneID)
    }
}

private func temporaryImportDirectory() throws -> URL {
    let url = FileManager.default.temporaryDirectory
        .appendingPathComponent("scarecrow-import-\(UUID().uuidString)", isDirectory: true)
    try FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
    return url
}
