import CryptoKit
import Foundation
import XCTest
@_spi(Testing) import ScarecrowMac
import ScarecrowShared

final class ScarecrowImportTests: XCTestCase {
    func testStaleNearbyStagesAreSweptButLiveAndForeignEntriesSurvive() async throws {
        let destination = try temporaryImportDirectory(for: self)
        let committer = ScarecrowMacCanonicalCommitter(recordingsDirectory: destination)
        let stale = try await committer.createNearbyStagingDirectory()
        let live = try await committer.createNearbyStagingDirectory()
        let root = stale.deletingLastPathComponent()
        let old = Date(timeIntervalSinceNow: -7200)
        try Data("partial".utf8).write(to: stale.appendingPathComponent("audio.wav"))
        try Data("partial".utf8).write(to: live.appendingPathComponent("audio.wav"))
        let foreign = root.appendingPathComponent("not-a-stage", isDirectory: true)
        try FileManager.default.createDirectory(at: foreign, withIntermediateDirectories: false)
        let target = destination.appendingPathComponent("keep", isDirectory: true)
        try FileManager.default.createDirectory(at: target, withIntermediateDirectories: false)
        let link = root.appendingPathComponent(UUID().uuidString.lowercased())
        try FileManager.default.createSymbolicLink(at: link, withDestinationURL: target)
        for url in [stale, stale.appendingPathComponent("audio.wav"), foreign, live] {
            try FileManager.default.setAttributes([.modificationDate: old], ofItemAtPath: url.path)
        }

        let removed = await committer.sweepStaleNearbyStaging()

        XCTAssertEqual(removed, 1)
        XCTAssertFalse(FileManager.default.fileExists(atPath: stale.path))
        // The live stage's directory looks old but its audio was just written.
        XCTAssertTrue(FileManager.default.fileExists(atPath: live.appendingPathComponent("audio.wav").path))
        XCTAssertTrue(FileManager.default.fileExists(atPath: foreign.path))
        XCTAssertNotNil(try? FileManager.default.destinationOfSymbolicLink(atPath: link.path))
        XCTAssertTrue(FileManager.default.fileExists(atPath: target.path))
    }

    func testSessionIDValidation() {
        XCTAssertTrue(ScarecrowMacSessionIDValidator.isValidSessionID("2026-08-23_01.test"))
        XCTAssertFalse(ScarecrowMacSessionIDValidator.isValidSessionID("../../private"))
        XCTAssertFalse(ScarecrowMacSessionIDValidator.isValidSessionID(""))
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
            active.lastPathComponent,
        ]))
        XCTAssertGreaterThanOrEqual(try XCTUnwrap(rows.first { $0.source == .phone }?.byteCount), Int64(audio.count))
        let completedLocal = try XCTUnwrap(rows.first { $0.name == local.lastPathComponent })
        XCTAssertEqual(completedLocal.source, .local)
        XCTAssertFalse(rows.contains { $0.name == incomplete.lastPathComponent })
        let malformedActive = try XCTUnwrap(rows.first { $0.name == active.lastPathComponent })
        guard case .legacyUnavailable(let reason) = malformedActive.recoveryDisposition else {
            return XCTFail("Malformed active markers must remain visible for manual review")
        }
        XCTAssertFalse(reason.isEmpty)
        XCTAssertFalse(malformedActive.enabledActions.contains(.recover))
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

    // MARK: - Canonical committer safety (retained from the retired cloud receiver)

    func testCanonicalCommitPublishesReceiptClearsOwnedMarkerThenReplaysAndQuarantinesCorruptBytes() async throws {
        let destination = try temporaryImportDirectory(for: self)
        let package = try canonicalPackage(
            sessionID: "10000000-0000-4000-8000-000000000001",
            audio: Data("closed-audio".utf8),
            events: try canonicalEventsData(text: "hello"),
            createdAt: 1_777_000_000)
        let committer = ScarecrowMacCanonicalCommitter(recordingsDirectory: destination)

        let first = try await committer.commit(package, onProgress: { _ in })
        XCTAssertEqual(first.disposition, .imported)
        let receiptURL = try XCTUnwrap(first.receiptURL)
        let directory = receiptURL.deletingLastPathComponent()
        XCTAssertTrue(directory.lastPathComponent.hasSuffix("_phone"))
        for name in ["audio.wav", "iphone_events.jsonl", "transcript.jsonl", "phone_import.json"] {
            XCTAssertTrue(
                FileManager.default.fileExists(atPath: directory.appendingPathComponent(name).path))
        }
        XCTAssertFalse(
            FileManager.default.fileExists(atPath: directory.appendingPathComponent(".active").path))
        let index = try Data(contentsOf: destination.appendingPathComponent(".native-import-index.json"))
        XCTAssertTrue(String(decoding: index, as: UTF8.self).contains(package.document.sessionID))
        let originalReceipt = try Data(contentsOf: receiptURL)

        let replay = try await committer.commit(package, onProgress: { _ in })
        XCTAssertEqual(replay.disposition, .duplicate)
        XCTAssertEqual(try Data(contentsOf: receiptURL), originalReceipt)

        try Data("corrupt".utf8).write(to: directory.appendingPathComponent("audio.wav"))
        let corruptReplay = try await committer.commit(package, onProgress: { _ in })
        XCTAssertEqual(corruptReplay.disposition, .quarantined)
        XCTAssertNil(corruptReplay.receipt)
    }

    func testForeignOrUnreadableMarkerSurvivesDuplicateReplay() async throws {
        let destination = try temporaryImportDirectory(for: self)
        let package = try canonicalPackage(
            sessionID: "10000000-0000-4000-8000-000000000002",
            audio: Data("marker-audio".utf8),
            createdAt: 1_777_000_010)
        let committer = ScarecrowMacCanonicalCommitter(recordingsDirectory: destination)
        let imported = try await committer.commit(package, onProgress: { _ in })
        let directory = try XCTUnwrap(imported.receiptURL).deletingLastPathComponent()
        let indexURL = destination.appendingPathComponent(".native-import-index.json")
        let markerURL = directory.appendingPathComponent(".active")

        try FileManager.default.removeItem(at: indexURL)
        let foreign = try JSONSerialization.data(withJSONObject: [
            "owner": "native-import-supervisor",
            "phase": "native-import-processing",
            "token": "another-import-attempt",
        ])
        try foreign.write(to: markerURL, options: .atomic)
        let foreignReplay = try await committer.commit(package, onProgress: { _ in })
        XCTAssertEqual(foreignReplay.disposition, .duplicate)
        XCTAssertEqual(try Data(contentsOf: markerURL), foreign)

        try FileManager.default.removeItem(at: indexURL)
        try Data("not-json".utf8).write(to: markerURL, options: .atomic)
        let unreadableReplay = try await committer.commit(package, onProgress: { _ in })
        XCTAssertEqual(unreadableReplay.disposition, .duplicate)
        XCTAssertEqual(try Data(contentsOf: markerURL), Data("not-json".utf8))
    }

    func testIndexRepairRejectsCorruptOptionalEvents() async throws {
        let destination = try temporaryImportDirectory(for: self)
        let package = try canonicalPackage(
            sessionID: "10000000-0000-4000-8000-000000000003",
            audio: Data("closed-audio".utf8),
            events: try canonicalEventsData(text: "hello"),
            createdAt: 1_777_000_020)
        let committer = ScarecrowMacCanonicalCommitter(recordingsDirectory: destination)
        let imported = try await committer.commit(package, onProgress: { _ in })
        let directory = try XCTUnwrap(imported.receiptURL).deletingLastPathComponent()
        let indexURL = destination.appendingPathComponent(".native-import-index.json")
        try FileManager.default.removeItem(at: indexURL)
        try Data("torn-events".utf8).write(to: directory.appendingPathComponent("iphone_events.jsonl"))

        let replay = try await committer.commit(package, onProgress: { _ in })
        XCTAssertEqual(replay.disposition, .quarantined)
        XCTAssertFalse(FileManager.default.fileExists(atPath: indexURL.path))
    }

    func testDurabilityFailureBeforeIndexCommitNeverReportsSuccess() async throws {
        let destination = try temporaryImportDirectory(for: self)
        let package = try canonicalPackage(
            sessionID: "10000000-0000-4000-8000-000000000004",
            audio: Data("durable-audio".utf8),
            createdAt: 1_777_000_030)
        let durability = FailingImportDurability(failingFile: ".native-import-index.json")
        let committer = ScarecrowMacCanonicalCommitter(
            recordingsDirectory: destination,
            durability: durability)

        do {
            _ = try await committer.commit(package, onProgress: { _ in })
            XCTFail("failed durable index flush must abort before reporting success")
        } catch {}
        XCTAssertTrue(durability.synchronizedFiles.contains(".native-import-index.json"))
    }

    func testRestartAfterFaultInjectionReturnsExactReceiptAndPreservesMarker() async throws {
        let destination = try temporaryImportDirectory(for: self)
        let package = try canonicalPackage(
            sessionID: "10000000-0000-4000-8000-000000000005",
            audio: Data("restart-audio".utf8),
            createdAt: 1_777_000_040)
        let failing = ScarecrowMacCanonicalCommitter(
            recordingsDirectory: destination,
            durability: FailingImportDurability(failingFile: ".native-import-index.json"))
        do {
            _ = try await failing.commit(package, onProgress: { _ in })
            XCTFail("fault injection must stop before durable index publication")
        } catch {}
        let directory = try XCTUnwrap(
            try FileManager.default.contentsOfDirectory(at: destination, includingPropertiesForKeys: nil)
                .first { $0.lastPathComponent.hasSuffix("_phone") })
        let receiptURL = directory.appendingPathComponent("phone_import.json")
        let originalReceipt = try Data(contentsOf: receiptURL)
        XCTAssertTrue(FileManager.default.fileExists(atPath: directory.appendingPathComponent(".active").path))
        let indexURL = destination.appendingPathComponent(".native-import-index.json")
        try? FileManager.default.removeItem(at: indexURL)

        let restarted = ScarecrowMacCanonicalCommitter(recordingsDirectory: destination)
        let replay = try await restarted.commit(package, onProgress: { _ in })

        XCTAssertEqual(replay.disposition, .duplicate)
        XCTAssertEqual(try Data(contentsOf: receiptURL), originalReceipt)
        // Restart cannot prove ownership of a marker created by the failed
        // process, so it preserves that marker while still repairing the index.
        XCTAssertTrue(FileManager.default.fileExists(atPath: directory.appendingPathComponent(".active").path))
        let repairedIndex = try Data(contentsOf: indexURL)
        XCTAssertTrue(String(decoding: repairedIndex, as: UTF8.self).contains(package.document.sessionID))
    }

    func testIndexRepairRejectsSymlinkedCanonicalAsset() async throws {
        let destination = try temporaryImportDirectory(for: self)
        let package = try canonicalPackage(
            sessionID: "10000000-0000-4000-8000-000000000006",
            audio: Data("closed-audio".utf8),
            createdAt: 1_777_000_050)
        let committer = ScarecrowMacCanonicalCommitter(recordingsDirectory: destination)
        let imported = try await committer.commit(package, onProgress: { _ in })
        let directory = try XCTUnwrap(imported.receiptURL).deletingLastPathComponent()
        let audio = directory.appendingPathComponent("audio.wav")
        let external = destination.appendingPathComponent("external.wav")
        try Data("closed-audio".utf8).write(to: external)
        try FileManager.default.removeItem(at: audio)
        try FileManager.default.createSymbolicLink(at: audio, withDestinationURL: external)
        let indexURL = destination.appendingPathComponent(".native-import-index.json")
        try FileManager.default.removeItem(at: indexURL)

        let replay = try await committer.commit(package, onProgress: { _ in })
        XCTAssertEqual(replay.disposition, .quarantined)
        XCTAssertFalse(FileManager.default.fileExists(atPath: indexURL.path))
    }

    func testTombstoneReplayRetainsCanonicalReceiptAndNeverRestoresDirectory() async throws {
        let root = try temporaryImportDirectory(for: self)
        let package = try canonicalPackage(
            sessionID: "10000000-0000-4000-8000-000000000099",
            audio: Data("original-audio".utf8), createdAt: 1_777_000_100)
        let committer = ScarecrowMacCanonicalCommitter(recordingsDirectory: root)
        let original = try await committer.commit(package, onProgress: { _ in })
        let receiptURL = try XCTUnwrap(original.receiptURL)
        let originalData = try Data(contentsOf: receiptURL)
        let address = receiptURL.deletingLastPathComponent().lastPathComponent
        let ledger = root.appendingPathComponent(".trash-intents", isDirectory: true)
        try FileManager.default.createDirectory(at: ledger, withIntermediateDirectories: true)
        let key = SHA256.hash(data: Data(address.utf8)).map { String(format: "%02x", $0) }.joined()
        let intent = UUID().uuidString
        let source = String(repeating: "a", count: 64)
        func persist(_ raw: Data) throws {
            let proof: [String: Any] = ["schema": 1, "address": address, "intent_id": intent,
                "source_digest": source, "receipt_data": raw.base64EncodedString(),
                "receipt_sha256": SHA256.hash(data: raw).map { String(format: "%02x", $0) }.joined()]
            let record: [String: Any] = ["schema": 1, "address": address,
                "recording_id": UUID().uuidString, "generation": UUID().uuidString,
                "state": "trashed", "intent_id": intent, "source_digest": source, "phone_receipt": proof]
            try JSONSerialization.data(withJSONObject: record).write(
                to: ledger.appendingPathComponent(key + ".json"), options: .atomic)
        }
        try persist(originalData)
        try FileManager.default.removeItem(at: receiptURL.deletingLastPathComponent())
        let replay = try await committer.commit(package, onProgress: { _ in })
        XCTAssertEqual(replay.disposition, .duplicate)
        XCTAssertNil(replay.receiptURL)
        XCTAssertEqual(try replay.receipt?.canonicalData(), originalData)
        XCTAssertFalse(FileManager.default.fileExists(atPath: root.appendingPathComponent(address).path))
        let conflict = try canonicalPackage(sessionID: package.document.sessionID,
            audio: Data("changed-audio".utf8), createdAt: 1_777_000_100)
        do {
            _ = try await committer.commit(conflict, onProgress: { _ in })
            XCTFail("different incoming bytes must not receive retained commitment")
        } catch {}
        try persist(originalData + Data("\n".utf8))
        do {
            _ = try await committer.commit(package, onProgress: { _ in })
            XCTFail("noncanonical receipts cannot be reproduced exactly by the existing wire encoder")
        } catch {}
        XCTAssertFalse(FileManager.default.fileExists(atPath: root.appendingPathComponent(address).path))
    }

    func testTombstoneLookupRequiresCanonicalIndexedAddress() async throws {
        let root = try temporaryImportDirectory(for: self)
        let package = try canonicalPackage(
            sessionID: "10000000-0000-4000-8000-000000000098",
            audio: Data("indexed-address-audio".utf8), createdAt: 1_777_000_110)
        let committer = ScarecrowMacCanonicalCommitter(recordingsDirectory: root)
        let original = try await committer.commit(package, onProgress: { _ in })
        let indexURL = root.appendingPathComponent(".native-import-index.json")
        var index = try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(contentsOf: indexURL)) as? [String: [String: Any]])
        var entry = try XCTUnwrap(index[package.document.sessionID])
        entry["directory"] = "../outside-recording"
        index[package.document.sessionID] = entry
        try JSONSerialization.data(withJSONObject: index, options: [.sortedKeys]).write(to: indexURL)

        do {
            _ = try await committer.commit(package, onProgress: { _ in })
            XCTFail("a tombstone lookup must reject an address outside the validated import index")
        } catch {
            XCTAssertEqual((error as? ScarecrowCloudError), .invalidRecord(
                "Import index does not bind this canonical session"))
        }
        XCTAssertTrue(FileManager.default.fileExists(atPath: try XCTUnwrap(original.receiptURL).path))
    }

    private func canonicalPackage(
        sessionID: String,
        audio: Data,
        events: Data? = nil,
        createdAt: TimeInterval
    ) throws -> ScarecrowMacCanonicalPackage {
        let audioDigest = SHA256.hash(data: audio).map { String(format: "%02x", $0) }.joined()
        let eventsDigest: String? = events.map { data in
            SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
        }
        let made = try SessionManifestDocument.make(
            sessionID: sessionID,
            chunkSHA256: audioDigest,
            chunkBytes: Int64(audio.count),
            eventsSHA256: eventsDigest,
            eventsBytes: events.map { Int64($0.count) },
            createdAt: Date(timeIntervalSince1970: createdAt))
        return .init(
            document: made.document,
            manifestDigest: made.manifestDigest,
            audioData: audio,
            eventsData: events)
    }

    private func canonicalEventsData(text: String) throws -> Data {
        try ScarecrowEventsAsset(events: [
            ScarecrowSessionEvent(
                kind: .note,
                timestamp: Date(timeIntervalSince1970: 0),
                text: text),
        ]).canonicalJSONLData()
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
