import CloudKit
import CryptoKit
import Foundation
import XCTest
@_spi(Testing) import ScarecrowMac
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
        let fixture = try ImportFixture(testCase: self)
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
        let fixture = try ImportFixture(testCase: self)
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

    func testProductionReceiverCommitsReceiptIndexClearsMarkerThenAckAndReplays() async throws {
        let fixture = try ImportFixture(testCase: self)
        let destination = try temporaryImportDirectory(for: self)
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
        XCTAssertTrue(FileManager.default.fileExists(atPath: session.appendingPathComponent("iphone_events.jsonl").path))
        XCTAssertTrue(FileManager.default.fileExists(atPath: session.appendingPathComponent("transcript.jsonl").path))
        XCTAssertTrue(FileManager.default.fileExists(atPath: session.appendingPathComponent("phone_import.json").path))
        XCTAssertFalse(FileManager.default.fileExists(atPath: session.appendingPathComponent(".active").path))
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

    func testForeignOrUnreadableMarkerDoesNotBlockAckOrDelete() async throws {
        let fixture = try ImportFixture(testCase: self)
        let destination = try temporaryImportDirectory(for: self)
        let transport = ImportTransport(results: [])
        let receiver = ScarecrowMacCanonicalPackageReceiver(
            transport: transport,
            recordingsDirectory: destination
        )
        _ = try await receiver.receive(packageRecords: fixture.packageRecords, onProgress: { _ in })
        let session = try XCTUnwrap(
            try FileManager.default.contentsOfDirectory(at: destination, includingPropertiesForKeys: nil)
                .first { $0.lastPathComponent.hasSuffix("_phone") }
        )
        let indexURL = destination.appendingPathComponent(".native-import-index.json")
        let markerURL = session.appendingPathComponent(".active")

        try FileManager.default.removeItem(at: indexURL)
        try JSONSerialization.data(withJSONObject: [
            "owner": "native-import-supervisor",
            "phase": "native-import-processing",
            "token": "another-import-attempt"
        ]).write(to: markerURL, options: .atomic)
        let foreignReplay = try await receiver.receive(
            packageRecords: fixture.packageRecords,
            onProgress: { _ in }
        )
        XCTAssertTrue(foreignReplay.values.allSatisfy { $0 == .duplicate })
        XCTAssertTrue(FileManager.default.fileExists(atPath: markerURL.path))

        try FileManager.default.removeItem(at: indexURL)
        try Data("not-json".utf8).write(to: markerURL, options: .atomic)
        let unreadableReplay = try await receiver.receive(
            packageRecords: fixture.packageRecords,
            onProgress: { _ in }
        )
        XCTAssertTrue(unreadableReplay.values.allSatisfy { $0 == .duplicate })
        XCTAssertEqual(try Data(contentsOf: markerURL), Data("not-json".utf8))
        let savedTypes = await transport.savedTypes
        XCTAssertEqual(savedTypes.count, 3)
    }

    func testDestinationIndexRepairRejectsCorruptOptionalEvents() async throws {
        let fixture = try ImportFixture(testCase: self)
        let destination = try temporaryImportDirectory(for: self)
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
            to: session.appendingPathComponent("iphone_events.jsonl")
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
        let fixture = try ImportFixture(testCase: self)
        let destination = try temporaryImportDirectory(for: self)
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

    func testRestartRepairsPublishedDirectoryMissingIndexAndReturnsExactReceipt() async throws {
        let fixture = try ImportFixture(testCase: self)
        let destination = try temporaryImportDirectory(for: self)
        let firstTransport = ImportTransport(results: [])
        let failing = ScarecrowMacCanonicalPackageReceiver(
            transport: firstTransport,
            recordingsDirectory: destination,
            durability: FailingImportDurability(failingFile: ".native-import-index.json"))
        do {
            _ = try await failing.receive(packageRecords: fixture.packageRecords, onProgress: { _ in })
            XCTFail("fault injection must stop before durable index publication")
        } catch {}
        let directory = try XCTUnwrap(
            try FileManager.default.contentsOfDirectory(at: destination, includingPropertiesForKeys: nil)
                .first { $0.lastPathComponent.hasSuffix("_phone") })
        let receiptURL = directory.appendingPathComponent("phone_import.json")
        let originalReceipt = try Data(contentsOf: receiptURL)
        XCTAssertTrue(FileManager.default.fileExists(atPath: directory.appendingPathComponent(".active").path))
        try? FileManager.default.removeItem(at: destination.appendingPathComponent(".native-import-index.json"))

        let restartTransport = ImportTransport(results: [])
        let restarted = ScarecrowMacCanonicalPackageReceiver(
            transport: restartTransport,
            recordingsDirectory: destination)
        let replay = try await restarted.receive(packageRecords: fixture.packageRecords, onProgress: { _ in })

        XCTAssertTrue(replay.values.allSatisfy { $0 == .duplicate })
        XCTAssertEqual(try Data(contentsOf: receiptURL), originalReceipt)
        // Restart cannot prove ownership of a marker created by the failed
        // process, so it preserves that marker while still repairing/acking.
        XCTAssertTrue(FileManager.default.fileExists(atPath: directory.appendingPathComponent(".active").path))
        let repairedIndex = try Data(contentsOf: destination.appendingPathComponent(".native-import-index.json"))
        XCTAssertTrue(String(decoding: repairedIndex, as: UTF8.self).contains(fixture.sessionID))
        let savedTypes = await restartTransport.savedTypes
        XCTAssertEqual(savedTypes, [ScarecrowRecordType.sessionAck.rawValue])
    }

    func testCommitRejectsSourceMutationBetweenValidationAndCanonicalCopy() async throws {
        let sourceDirectory = try temporaryImportDirectory(for: self)
        let destination = try temporaryImportDirectory(for: self)
        let audio = Data("closed-audio".utf8)
        let replacement = Data("tamper-audio".utf8)
        XCTAssertEqual(audio.count, replacement.count)
        let audioURL = sourceDirectory.appendingPathComponent("audio.wav")
        try audio.write(to: audioURL)
        let digest = SHA256.hash(data: audio).map { String(format: "%02x", $0) }.joined()
        let made = try SessionManifestDocument.make(
            sessionID: "10000000-0000-4000-8000-00000000000a",
            chunkSHA256: digest,
            chunkBytes: Int64(audio.count),
            createdAt: Date(timeIntervalSince1970: 1_777_000_100))
        let committer = ScarecrowMacCanonicalCommitter(
            recordingsDirectory: destination,
            _testingBeforeVerifiedCopy: {
                try replacement.write(to: audioURL, options: .atomic)
            })

        do {
            _ = try await committer.commitStaged(
                .init(
                    document: made.document,
                    manifestDigest: made.manifestDigest,
                    audioURL: audioURL,
                    eventsURL: nil),
                onProgress: { _ in })
            XCTFail("changed source bytes must not be published or receipted")
        } catch let error as ScarecrowNearbyError {
            XCTAssertEqual(error, .integrityMismatch)
        }
        XCTAssertFalse(try FileManager.default.contentsOfDirectory(
            at: destination,
            includingPropertiesForKeys: nil).contains { $0.lastPathComponent.hasSuffix("_phone") })
    }

    func testRecordingCatalogIncludesCanonicalCommitAndCompletedLocalOnly() async throws {
        let destination = try temporaryImportDirectory(for: self)
        let audio = Data("catalog-audio".utf8)
        let audioDigest = SHA256.hash(data: audio).map { String(format: "%02x", $0) }.joined()
        let made = try SessionManifestDocument.make(
            sessionID: "10000000-0000-4000-8000-00000000000d",
            chunkSHA256: audioDigest,
            chunkBytes: Int64(audio.count),
            createdAt: Date(timeIntervalSince1970: 1_777_000_300)
        )
        let committer = ScarecrowMacCanonicalCommitter(recordingsDirectory: destination)
        let committed = try await committer.commit(
            .init(
                document: made.document,
                manifestDigest: made.manifestDigest,
                audioData: audio,
                eventsData: nil
            ),
            onProgress: { _ in }
        )
        XCTAssertEqual(committed.disposition, .imported)

        let local = destination.appendingPathComponent("2026-08-28_15-00-00", isDirectory: true)
        try FileManager.default.createDirectory(at: local, withIntermediateDirectories: false)
        try Data("local-audio".utf8).write(to: local.appendingPathComponent("audio.flac"))
        try Data("local-events".utf8).write(to: local.appendingPathComponent("transcript.jsonl"))

        let incomplete = destination.appendingPathComponent("2026-08-28_15-01-00", isDirectory: true)
        try FileManager.default.createDirectory(at: incomplete, withIntermediateDirectories: false)
        try Data("open-audio".utf8).write(to: incomplete.appendingPathComponent("audio.wav"))
        try Data("open-events".utf8).write(to: incomplete.appendingPathComponent("transcript.jsonl"))
        try Data().write(to: incomplete.appendingPathComponent("audio.wav.incomplete"))

        let active = destination.appendingPathComponent("2026-08-28_15-02-00", isDirectory: true)
        try FileManager.default.createDirectory(at: active, withIntermediateDirectories: false)
        try Data("active-audio".utf8).write(to: active.appendingPathComponent("audio.wav"))
        try Data("active-events".utf8).write(to: active.appendingPathComponent("transcript.jsonl"))
        try Data().write(to: active.appendingPathComponent(".active"))

        let quarantine = destination.appendingPathComponent(".native-import-quarantine", isDirectory: true)
        try FileManager.default.createDirectory(at: quarantine, withIntermediateDirectories: true)
        let staging = destination.appendingPathComponent(".nearby-transfer-staging", isDirectory: true)
        try FileManager.default.createDirectory(at: staging, withIntermediateDirectories: true)

        let indexURL = destination.appendingPathComponent(".native-import-index.json")
        var index = try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(contentsOf: indexURL)) as? [String: Any])
        index["foreign-corrupt-entry"] = ["audio_bytes": "not-an-integer"]
        try JSONSerialization.data(withJSONObject: index, options: [.sortedKeys])
            .write(to: indexURL, options: .atomic)

        let rows = try ScarecrowMacRecordingCatalog(recordingsDirectory: destination).load()

        XCTAssertEqual(Set(rows.map(\.name)), Set([
            try XCTUnwrap(committed.receiptURL?.deletingLastPathComponent().lastPathComponent),
            local.lastPathComponent,
        ]))
        XCTAssertGreaterThanOrEqual(try XCTUnwrap(rows.first { $0.source == .phone }?.byteCount), Int64(audio.count))
        XCTAssertEqual(rows.first { $0.source == .local }?.name, local.lastPathComponent)
        XCTAssertFalse(rows.contains { $0.name == incomplete.lastPathComponent })
        XCTAssertFalse(rows.contains { $0.name == active.lastPathComponent })
        XCTAssertFalse(rows.contains { $0.name.hasPrefix(".") })
    }

    func testIndexWritesSnakeCaseReadsLegacyAndSkipsCorruptForeignEntry() async throws {
        let destination = try temporaryImportDirectory(for: self)
        let committer = ScarecrowMacCanonicalCommitter(recordingsDirectory: destination)

        func package(sessionID: String, createdAt: Date, bytes: String) throws -> ScarecrowMacCanonicalPackage {
            let audio = Data(bytes.utf8)
            let digest = SHA256.hash(data: audio).map { String(format: "%02x", $0) }.joined()
            let made = try SessionManifestDocument.make(
                sessionID: sessionID,
                chunkSHA256: digest,
                chunkBytes: Int64(audio.count),
                createdAt: createdAt)
            return .init(
                document: made.document,
                manifestDigest: made.manifestDigest,
                audioData: audio,
                eventsData: nil)
        }

        let firstID = "10000000-0000-4000-8000-00000000000e"
        let secondID = "10000000-0000-4000-8000-00000000000f"
        _ = try await committer.commit(
            package(
                sessionID: firstID,
                createdAt: Date(timeIntervalSince1970: 1_777_000_400),
                bytes: "first-index-audio"),
            onProgress: { _ in })

        let indexURL = destination.appendingPathComponent(".native-import-index.json")
        var index = try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(contentsOf: indexURL)) as? [String: Any])
        let canonical = try XCTUnwrap(index[firstID] as? [String: Any])
        XCTAssertNotNil(canonical["audio_sha256"])
        XCTAssertNotNil(canonical["audio_bytes"])
        XCTAssertNotNil(canonical["manifest_digest"])
        XCTAssertNil(canonical["audioSHA256"])

        index[firstID] = [
            "audioSHA256": try XCTUnwrap(canonical["audio_sha256"]),
            "audioBytes": try XCTUnwrap(canonical["audio_bytes"]),
            "directory": try XCTUnwrap(canonical["directory"]),
            "eventsSHA256": NSNull(),
            "eventsBytes": NSNull(),
            "manifestDigest": try XCTUnwrap(canonical["manifest_digest"]),
        ]
        index["foreign-corrupt-entry"] = ["audioBytes": "invalid"]
        try JSONSerialization.data(withJSONObject: index, options: [.sortedKeys])
            .write(to: indexURL, options: .atomic)

        let second = try await committer.commit(
            package(
                sessionID: secondID,
                createdAt: Date(timeIntervalSince1970: 1_777_000_500),
                bytes: "second-index-audio"),
            onProgress: { _ in })
        XCTAssertEqual(second.disposition, .imported)

        let rewritten = try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(contentsOf: indexURL)) as? [String: Any])
        XCTAssertEqual(Set(rewritten.keys), Set([firstID, secondID, "foreign-corrupt-entry"]))
        XCTAssertEqual(
            (rewritten["foreign-corrupt-entry"] as? [String: Any])?["audioBytes"] as? String,
            "invalid")
        for (sessionID, value) in rewritten where sessionID != "foreign-corrupt-entry" {
            let entry = try XCTUnwrap(value as? [String: Any])
            XCTAssertNotNil(entry["audio_sha256"])
            XCTAssertNotNil(entry["manifest_digest"])
            XCTAssertNil(entry["audioSHA256"])
        }
    }

    func testSameSecondDestinationCollisionNeverEvictsFirstCanonicalCommit() async throws {
        let sourceDirectory = try temporaryImportDirectory(for: self)
        let destination = try temporaryImportDirectory(for: self)
        let createdAt = Date(timeIntervalSince1970: 1_777_000_200)
        let firstAudio = Data("first-closed-audio".utf8)
        let secondAudio = Data("second-closed-audio".utf8)
        let firstAudioURL = sourceDirectory.appendingPathComponent("first.wav")
        let secondAudioURL = sourceDirectory.appendingPathComponent("second.wav")
        try firstAudio.write(to: firstAudioURL)
        try secondAudio.write(to: secondAudioURL)

        func package(sessionID: String, audio: Data, url: URL) throws -> ScarecrowMacCanonicalStagedPackage {
            let digest = SHA256.hash(data: audio).map { String(format: "%02x", $0) }.joined()
            let made = try SessionManifestDocument.make(
                sessionID: sessionID,
                chunkSHA256: digest,
                chunkBytes: Int64(audio.count),
                createdAt: createdAt)
            return .init(
                document: made.document,
                manifestDigest: made.manifestDigest,
                audioURL: url,
                eventsURL: nil)
        }

        let firstSessionID = "10000000-0000-4000-8000-00000000000b"
        let secondSessionID = "10000000-0000-4000-8000-00000000000c"
        let firstPackage = try package(sessionID: firstSessionID, audio: firstAudio, url: firstAudioURL)
        let secondPackage = try package(sessionID: secondSessionID, audio: secondAudio, url: secondAudioURL)
        let committer = ScarecrowMacCanonicalCommitter(recordingsDirectory: destination)

        let firstResult = try await committer.commitStaged(firstPackage, onProgress: { _ in })
        XCTAssertEqual(firstResult.disposition, .imported)
        let firstDirectory = try XCTUnwrap(firstResult.receiptURL?.deletingLastPathComponent())
        let firstAudioBefore = try Data(contentsOf: firstDirectory.appendingPathComponent("audio.wav"))
        let firstReceiptBefore = try Data(contentsOf: firstDirectory.appendingPathComponent("phone_import.json"))
        let indexURL = destination.appendingPathComponent(".native-import-index.json")
        let indexBefore = try Data(contentsOf: indexURL)

        let secondResult = try await committer.commitStaged(secondPackage, onProgress: { _ in })

        XCTAssertEqual(secondResult.disposition, .quarantined)
        XCTAssertNil(secondResult.receipt)
        XCTAssertEqual(try Data(contentsOf: firstDirectory.appendingPathComponent("audio.wav")), firstAudioBefore)
        XCTAssertEqual(
            try Data(contentsOf: firstDirectory.appendingPathComponent("phone_import.json")),
            firstReceiptBefore)
        XCTAssertEqual(try Data(contentsOf: indexURL), indexBefore)
        let indexed = String(decoding: indexBefore, as: UTF8.self)
        XCTAssertTrue(indexed.contains(firstSessionID))
        XCTAssertFalse(indexed.contains(secondSessionID))
        XCTAssertTrue(FileManager.default.fileExists(atPath: firstDirectory.path))
        let visibleDirectories = try FileManager.default.contentsOfDirectory(
            at: destination,
            includingPropertiesForKeys: nil).filter { $0.lastPathComponent.hasSuffix("_phone") }
        XCTAssertEqual(
            visibleDirectories.map { $0.resolvingSymlinksInPath().path },
            [firstDirectory.resolvingSymlinksInPath().path])
        let quarantine = destination.appendingPathComponent(".native-import-quarantine", isDirectory: true)
        XCTAssertEqual(try FileManager.default.contentsOfDirectory(at: quarantine, includingPropertiesForKeys: nil).count, 1)
    }

    func testIndexRepairRejectsSymlinkedCanonicalAsset() async throws {
        let fixture = try ImportFixture(testCase: self)
        let destination = try temporaryImportDirectory(for: self)
        let receiver = ScarecrowMacCanonicalPackageReceiver(
            transport: ImportTransport(results: []),
            recordingsDirectory: destination)
        _ = try await receiver.receive(packageRecords: fixture.packageRecords, onProgress: { _ in })
        let directory = try XCTUnwrap(
            try FileManager.default.contentsOfDirectory(at: destination, includingPropertiesForKeys: nil)
                .first { $0.lastPathComponent.hasSuffix("_phone") })
        let audio = directory.appendingPathComponent("audio.wav")
        let external = destination.appendingPathComponent("external.wav")
        try Data("closed-audio".utf8).write(to: external)
        try FileManager.default.removeItem(at: audio)
        try FileManager.default.createSymbolicLink(at: audio, withDestinationURL: external)
        try FileManager.default.removeItem(at: destination.appendingPathComponent(".native-import-index.json"))

        let replay = try await receiver.receive(packageRecords: fixture.packageRecords, onProgress: { _ in })
        XCTAssertTrue(replay.values.allSatisfy { $0 == .quarantined })
        XCTAssertFalse(FileManager.default.fileExists(
            atPath: destination.appendingPathComponent(".native-import-index.json").path))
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
    let sessionID = "10000000-0000-4000-8000-000000000001"
    let packageRecords: [CKRecord]
    let ackRecord: CKRecord
    let unknownRecord: CKRecord
    let deletedID: CKRecord.ID

    init(testCase: XCTestCase) throws {
        let directory = try temporaryImportDirectory(for: testCase)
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
        let eventsURL = directory.appendingPathComponent("iphone_events.jsonl")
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

private func temporaryImportDirectory(for testCase: XCTestCase) throws -> URL {
    let url = FileManager.default.temporaryDirectory
        .appendingPathComponent("scarecrow-import-\(UUID().uuidString)", isDirectory: true)
    // Create a unique leaf atomically so teardown cannot claim a path another
    // process created after a UUID collision.
    try FileManager.default.createDirectory(at: url, withIntermediateDirectories: false)
    testCase.addTeardownBlock {
        try? FileManager.default.removeItem(at: url)
    }
    return url
}
