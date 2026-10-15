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
        var fetchCount = 0
        var cloudCallCount = 0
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
            cloudCallCount += 1
            if let customError { throw customError }
            createdZones.insert(zoneID)
        }

        func save(_ record: CKRecord) async throws -> CKRecord {
            cloudCallCount += 1
            if let customError { throw customError }
            saved.append(record)
            records[record.recordID] = record
            return record
        }

        func save(records: [CKRecord], recordIDsToDelete: [CKRecord.ID]) async throws -> [CKRecord] {
            cloudCallCount += 1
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
            cloudCallCount += 1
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
            fetchCount += 1
            cloudCallCount += 1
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

    final class PurgeCrashWindowProbe: @unchecked Sendable {
        private let lock = NSLock()
        private let journalURL: URL
        private let audioURL: URL
        private var didInterrupt = false
        private(set) var journalState: ScarecrowOutboxPackageState?
        private(set) var bytesWereRetained = false

        init(journalURL: URL, audioURL: URL) {
            self.journalURL = journalURL
            self.audioURL = audioURL
        }

        func interruptBeforePurge(_ sessionID: String) throws {
            let shouldInterrupt = lock.withLock {
                guard !didInterrupt else { return false }
                didInterrupt = true
                return true
            }
            guard shouldInterrupt else { return }

            let decoder = JSONDecoder()
            decoder.dateDecodingStrategy = .iso8601
            let records = try decoder.decode(
                [ScarecrowOutboxRecord].self,
                from: Data(contentsOf: journalURL))
            let state = records.first { $0.sessionID == sessionID }?.state
            let retained = FileManager.default.fileExists(atPath: audioURL.path)
            lock.withLock {
                journalState = state
                bytesWereRetained = retained
            }
            throw ScarecrowOutboxError.storage("simulated stop before package purge")
        }
    }

    final class MockNearbySender: ScarecrowNearbySending, @unchecked Sendable {
        let shouldFail: Bool
        let shouldCancel: Bool
        let terminalContentInvalid: Bool
        let waitForConcurrentAttempts: Int?
        let retainProgressCallbackAfterFailure: Bool
        private let attemptsLock = NSLock()
        private var attemptCount = 0
        private var waitingAttemptContinuations: [CheckedContinuation<Void, Never>] = []
        private var retainedProgressCallback: (@Sendable (ScarecrowProgress) -> Void)?

        var attempts: Int {
            attemptsLock.withLock { attemptCount }
        }

        init(
            shouldFail: Bool = false,
            shouldCancel: Bool = false,
            terminalContentInvalid: Bool = false,
            waitForConcurrentAttempts: Int? = nil,
            retainProgressCallbackAfterFailure: Bool = false
        ) {
            self.shouldFail = shouldFail
            self.shouldCancel = shouldCancel
            self.terminalContentInvalid = terminalContentInvalid
            self.waitForConcurrentAttempts = waitForConcurrentAttempts
            self.retainProgressCallbackAfterFailure = retainProgressCallbackAfterFailure
        }

        func send(
            record: ScarecrowOutboxRecord,
            packageDirectory: URL,
            onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
        ) async throws -> ScarecrowNearbyReceiptEnvelope {
            await registerAttempt()
            if shouldCancel { throw CancellationError() }
            if terminalContentInvalid {
                throw ScarecrowNearbyError.terminalContentInvalid("fixture content invalid")
            }
            if shouldFail {
                if retainProgressCallbackAfterFailure {
                    attemptsLock.withLock {
                        retainedProgressCallback = onProgress
                    }
                }
                onProgress(.init(
                    phase: .savingChunk,
                    message: "Sending recording directly",
                    fraction: 0.6))
                throw ScarecrowNearbyError.timeout("receipt receive")
            }
            let receipt = PhoneImportReceipt(
                sessionID: record.sessionID,
                manifestDigest: try XCTUnwrap(record.manifestDigest),
                audioSHA256: record.audioSHA256,
                eventsSHA256: record.eventsSHA256,
                audioByteCount: record.audioByteCount,
                eventsByteCount: record.eventsByteCount,
                importedAt: Date(),
                eventCounts: [:])
            let data = try receipt.canonicalData()
            return .init(
                sessionID: record.sessionID,
                receiptDigest: try receipt.receiptDigest(),
                receipt: data)
        }

        func emitRetainedProgress() {
            let callback = attemptsLock.withLock { retainedProgressCallback }
            callback?(.init(
                phase: .savingChunk,
                message: "Retained direct transfer progress",
                fraction: 0.2))
        }

        private func registerAttempt() async {
            guard let waitForConcurrentAttempts else {
                attemptsLock.withLock { attemptCount += 1 }
                return
            }

            await withCheckedContinuation { continuation in
                let waiting = attemptsLock.withLock { () -> [CheckedContinuation<Void, Never>]? in
                    attemptCount += 1
                    guard attemptCount >= waitForConcurrentAttempts else {
                        waitingAttemptContinuations.append(continuation)
                        return nil
                    }
                    let waiting = waitingAttemptContinuations
                    waitingAttemptContinuations.removeAll()
                    return waiting
                }
                if let waiting {
                    waiting.forEach { $0.resume() }
                    continuation.resume()
                }
            }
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

    func testNearbyClientDeadlinesClampIdleAndOverallAndExpirePairingApproval() async throws {
        let now = Date(timeIntervalSince1970: 100)
        XCTAssertEqual(
            ScarecrowNearbyClientDeadline.interval(
                expiresAt: now.addingTimeInterval(30), idle: 5, now: now),
            5)
        XCTAssertEqual(
            ScarecrowNearbyClientDeadline.interval(
                expiresAt: now.addingTimeInterval(3), idle: 5, now: now),
            3)
        XCTAssertEqual(
            ScarecrowNearbyClientDeadline.interval(
                expiresAt: now.addingTimeInterval(-1), idle: 5, now: now),
            0)

        let suiteName = "scarecrow-pairing-timeout-\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suiteName))
        defer { defaults.removePersistentDomain(forName: suiteName) }
        let client = ScarecrowNearbyPairingClient(
            keychain: ScarecrowNearbyKeychain(service: "com.zerodelta.scarecrow.tests", defaults: defaults))
        let started = Date()
        do {
            _ = try await client.approve(
                "123456",
                approval: { _ in
                    try? await Task.sleep(for: .seconds(2))
                    return true
                },
                expiresAt: Date().addingTimeInterval(0.05))
            XCTFail("pairing approval must obey the absolute post-discovery deadline")
        } catch let error as ScarecrowNearbyError {
            XCTAssertEqual(error, .pairingExpired)
        }
        XCTAssertLessThan(Date().timeIntervalSince(started), 0.5)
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
        let library = ScarecrowRecordingLibrary(
            libraryDirectory: rootDir.appendingPathComponent("library", isDirectory: true))
        try await library.start()
        _ = try await library.commitLocalRecording(
            sessionID: "00000000-0000-4000-8000-000000000001",
            createdAt: Date(timeIntervalSince1970: 0),
            audioSourceURL: sourceAudioURL,
            eventsAsset: events)

        let outbox = ScarecrowOutbox(
            outboxDirectory: outboxDir,
            transport: transport,
            connectivity: connectivity,
            recordingLibrary: library,
            deliveryPolicy: .legacyCloudFallback,
            autoPublish: false
        )
        try await outbox.start()

        let record = try await outbox.journalPackage(
            sessionID: "00000000-0000-4000-8000-000000000001",
            createdAt: Date(timeIntervalSince1970: 0),
            audioSourceURL: sourceAudioURL
        )

        XCTAssertEqual(record.sessionID, "00000000-0000-4000-8000-000000000001")
        XCTAssertEqual(record.audioByteCount, Int64(audioData.count))
        XCTAssertEqual(record.audioSHA256, audioSHA)
        XCTAssertEqual(record.state, .queued)
        XCTAssertFalse(record.isMarkedIncomplete)
        XCTAssertTrue(outbox.hasRetainedBytes(for: "00000000-0000-4000-8000-000000000001"))

        // Now publish
        let progressPhases = SafeArray<ScarecrowProgress.Phase>()
        let uploadResult = try await outbox.publish(sessionID: "00000000-0000-4000-8000-000000000001") { progress in
            progressPhases.append(progress.phase)
        }

        XCTAssertEqual(uploadResult.sessionID, "00000000-0000-4000-8000-000000000001")
        XCTAssertEqual(uploadResult.manifestRecordName, "manifest-00000000-0000-4000-8000-000000000001")

        // INV-10: Chunk & Events saved before Manifest
        XCTAssertEqual(
            transport.saved.map(\.recordType),
            ["SessionChunk", "SessionEvents", "SessionManifest"]
        )

        // Verify package state is published and bytes are still retained
        let updatedRecord = await outbox.package(for: "00000000-0000-4000-8000-000000000001")
        XCTAssertEqual(updatedRecord?.state, .published)
        XCTAssertTrue(outbox.hasRetainedBytes(for: "00000000-0000-4000-8000-000000000001"))
    }

    func testLibrarySidecarIdentitySurvivesRelaunchAndRejectsStagedCorruption() async throws {
        let root = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let sessionID = "00000000-0000-4000-8000-0000000000e1"
        let audioURL = root.appendingPathComponent("source.wav")
        _ = try createSampleAudio(at: audioURL)
        let events = ScarecrowEventsAsset(events: [
            .lifecycle(event: "recording_started", timestamp: Date(timeIntervalSince1970: 0)),
            .speakerHint(label: "Speaker 1", name: "Avery", timestamp: Date(timeIntervalSince1970: 1)),
            .note(text: "exact bytes", timestamp: Date(timeIntervalSince1970: 2)),
            .lifecycle(event: "recording_stopped", timestamp: Date(timeIntervalSince1970: 3)),
        ])
        let expectedEvents = try events.canonicalJSONLData()
        let library = ScarecrowRecordingLibrary(
            libraryDirectory: root.appendingPathComponent("library", isDirectory: true))
        try await library.start()
        _ = try await library.commitLocalRecording(
            sessionID: sessionID,
            createdAt: Date(timeIntervalSince1970: 0),
            audioSourceURL: audioURL,
            eventsAsset: events)

        let outboxDirectory = root.appendingPathComponent("outbox", isDirectory: true)
        let first = ScarecrowOutbox(
            outboxDirectory: outboxDirectory,
            transport: MockOutboxCloudTransport(),
            recordingLibrary: library,
            deliveryPolicy: .legacyCloudFallback,
            autoPublish: false)
        try await first.start()
        let journaled = try await first.journalPackage(
            sessionID: sessionID,
            createdAt: Date(timeIntervalSince1970: 0),
            audioSourceURL: audioURL)
        let stagedEventsURL = outboxDirectory
            .appendingPathComponent(sessionID, isDirectory: true)
            .appendingPathComponent("iphone_events.jsonl")
        XCTAssertEqual(try Data(contentsOf: stagedEventsURL), expectedEvents)

        try Data("corrupted".utf8).write(to: stagedEventsURL, options: .atomic)
        let cloud = MockOutboxCloudTransport()
        let relaunched = ScarecrowOutbox(
            outboxDirectory: outboxDirectory,
            transport: cloud,
            deliveryPolicy: .legacyCloudFallback,
            autoPublish: false)
        try await relaunched.start()
        let restoredPackage = await relaunched.package(for: sessionID)
        let restored = try XCTUnwrap(restoredPackage)
        XCTAssertEqual(restored.eventsByteCount, journaled.eventsByteCount)
        XCTAssertEqual(restored.eventsSHA256, journaled.eventsSHA256)
        XCTAssertEqual(restored.manifestDigest, journaled.manifestDigest)

        await XCTAssertThrowsErrorAsync(try await relaunched.publish(sessionID: sessionID))
        XCTAssertTrue(cloud.saved.isEmpty)
        let rejectedPackage = await relaunched.package(for: sessionID)
        XCTAssertEqual(rejectedPackage?.state, .failed)

        try expectedEvents.write(to: stagedEventsURL, options: .atomic)
        let retried = try await relaunched.publish(sessionID: sessionID)
        XCTAssertEqual(retried.manifestDigest, journaled.manifestDigest)
        await XCTAssertThrowsErrorAsync(try await relaunched.validateReturnedManifestDigest(
            String(repeating: "0", count: 64), for: journaled))
    }

    func testJournalRejectsLostOrConflictingLibrarySidecars() async throws {
        let root = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let sessionID = "00000000-0000-4000-8000-0000000000e2"
        let audioURL = root.appendingPathComponent("source.wav")
        _ = try createSampleAudio(at: audioURL)
        let library = ScarecrowRecordingLibrary(
            libraryDirectory: root.appendingPathComponent("library", isDirectory: true))
        try await library.start()
        _ = try await library.commitLocalRecording(
            sessionID: sessionID,
            createdAt: Date(),
            audioSourceURL: audioURL,
            eventsAsset: .init(events: [.note(text: "original", timestamp: Date())]))
        let librarySidecarURL = try await library.validatedEventSidecarURL(for: sessionID)
        let sidecarURL = try XCTUnwrap(librarySidecarURL)
        let outbox = ScarecrowOutbox(
            outboxDirectory: root.appendingPathComponent("outbox", isDirectory: true),
            transport: MockOutboxCloudTransport(),
            recordingLibrary: library,
            deliveryPolicy: .legacyCloudFallback,
            autoPublish: false)
        try await outbox.start()

        try Data("conflict".utf8).write(to: sidecarURL, options: .atomic)
        await XCTAssertThrowsErrorAsync(try await outbox.journalPackage(
            sessionID: sessionID, createdAt: Date(), audioSourceURL: audioURL))

        try FileManager.default.removeItem(at: sidecarURL)
        await XCTAssertThrowsErrorAsync(try await outbox.journalPackage(
            sessionID: sessionID, createdAt: Date(), audioSourceURL: audioURL))
    }

    func testExactNearbyAcknowledgementPurgesOnlyOutboxStaging() async throws {
        let root = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let source = root.appendingPathComponent("source.wav")
        let expected = try createSampleAudio(at: source)
        let outboxDirectory = root.appendingPathComponent("outbox", isDirectory: true)
        let library = ScarecrowRecordingLibrary(
            libraryDirectory: root.appendingPathComponent("library", isDirectory: true))
        try await library.start()
        let outbox = ScarecrowOutbox(
            outboxDirectory: outboxDirectory,
            transport: MockOutboxCloudTransport(),
            nearbySender: MockNearbySender(),
            recordingLibrary: library,
            deliveryPolicy: .legacyCloudFallback,
            autoPublish: false)
        try await outbox.start()
        let sessionID = "00000000-0000-4000-8000-000000000099"

        _ = try await outbox.journalPackage(
            sessionID: sessionID,
            createdAt: Date(timeIntervalSince1970: 1),
            audioSourceURL: source)
        _ = try await outbox.deliver(sessionID: sessionID)

        XCTAssertFalse(outbox.hasRetainedBytes(for: sessionID), "exact receipt should purge staging")
        let libraryValue = await library.record(for: sessionID)
        let libraryRecord = try XCTUnwrap(libraryValue)
        XCTAssertEqual(libraryRecord.transferState, .sent)
        XCTAssertTrue(libraryRecord.hasVerifiedIPhoneAsset)
        XCTAssertTrue(libraryRecord.hasVerifiedMacAsset)
        let libraryAsset = try await library.validatedAssetURL(for: sessionID)
        XCTAssertEqual(try Data(contentsOf: libraryAsset), expected)
    }

    func testDirectExactReceiptPurgesWithoutCloudKitPublication() async throws {
        let root = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let source = root.appendingPathComponent("direct.wav")
        _ = try createSampleAudio(at: source)
        let cloud = MockOutboxCloudTransport()
        let nearby = MockNearbySender()
        let outbox = ScarecrowOutbox(
            outboxDirectory: root.appendingPathComponent("outbox"),
            transport: cloud,
            nearbySender: nearby,
            deliveryPolicy: .legacyCloudFallback,
            autoPublish: false)
        try await outbox.start()
        _ = try await outbox.journalPackage(
            sessionID: "00000000-0000-4000-8000-000000000002", createdAt: Date(), audioSourceURL: source)

        _ = try await outbox.deliver(sessionID: "00000000-0000-4000-8000-000000000002")

        XCTAssertEqual(nearby.attempts, 1)
        XCTAssertTrue(cloud.saved.isEmpty)
        XCTAssertFalse(outbox.hasRetainedBytes(for: "00000000-0000-4000-8000-000000000002"))
        let exactPackage = await outbox.package(for: "00000000-0000-4000-8000-000000000002")
        XCTAssertEqual(exactPackage?.state, .acknowledged)
    }

    func testTerminalNearbyContentFailureSkipsCloudFallbackAndAutomaticRetry() async throws {
        let root = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let source = root.appendingPathComponent("terminal-rejection.wav")
        _ = try createSampleAudio(at: source)
        let cloud = MockOutboxCloudTransport()
        let nearby = MockNearbySender(terminalContentInvalid: true)
        let outbox = ScarecrowOutbox(
            outboxDirectory: root.appendingPathComponent("outbox"),
            transport: cloud,
            nearbySender: nearby,
            deliveryPolicy: .legacyCloudFallback,
            autoPublish: false)
        try await outbox.start()
        let sessionID = "00000000-0000-4000-8000-0000000000e1"
        _ = try await outbox.journalPackage(
            sessionID: sessionID, createdAt: Date(), audioSourceURL: source)

        do {
            _ = try await outbox.deliver(sessionID: sessionID)
            XCTFail("terminal nearby rejection must be returned")
        } catch let error as ScarecrowNearbyError {
            XCTAssertEqual(error, .terminalContentInvalid("fixture content invalid"))
        }

        XCTAssertEqual(nearby.attempts, 1)
        XCTAssertTrue(cloud.saved.isEmpty)
        XCTAssertTrue(outbox.hasRetainedBytes(for: sessionID))
        let package = await outbox.package(for: sessionID)
        XCTAssertEqual(package?.state, .failed)
        XCTAssertEqual(package?.failureDisposition, .contentInvalid)
        let pending = await outbox.pendingPackages()
        XCTAssertTrue(pending.isEmpty)
    }

    func testAcknowledgementJournalIsDurableBeforePurgingPackageBytes() async throws {
        let root = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let source = root.appendingPathComponent("durable.wav")
        _ = try createSampleAudio(at: source)
        let outboxDirectory = root.appendingPathComponent("outbox")
        let cloud = MockOutboxCloudTransport()
        let outbox = ScarecrowOutbox(
            outboxDirectory: outboxDirectory,
            transport: cloud,
            nearbySender: MockNearbySender(),
            deliveryPolicy: .legacyCloudFallback,
            autoPublish: false)
        try await outbox.start()
        let sessionID = "00000000-0000-4000-8000-000000000013"
        _ = try await outbox.journalPackage(
            sessionID: sessionID, createdAt: Date(), audioSourceURL: source)

        let probe = PurgeCrashWindowProbe(
            journalURL: outboxDirectory.appendingPathComponent("outbox_journal.json"),
            audioURL: outboxDirectory.appendingPathComponent(sessionID).appendingPathComponent("audio.wav"))
        await outbox.setBeforeAcknowledgedPackagePurge(probe.interruptBeforePurge)
        do {
            _ = try await outbox.deliver(sessionID: sessionID)
            XCTFail("post-acknowledgement purge errors must be surfaced")
        } catch let error as ScarecrowOutboxError {
            guard case .storage(let message) = error else {
                return XCTFail("unexpected outbox error: \(error)")
            }
            XCTAssertEqual(message, "simulated stop before package purge")
        }

        // The injected stop occurs after saveJournal and before purgePackageFiles.
        XCTAssertEqual(probe.journalState, .acknowledged)
        XCTAssertTrue(probe.bytesWereRetained)
        XCTAssertTrue(outbox.hasRetainedBytes(for: sessionID))
        XCTAssertTrue(cloud.saved.isEmpty)

        let journalData = try Data(contentsOf: outboxDirectory.appendingPathComponent("outbox_journal.json"))
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601
        let records = try decoder.decode([ScarecrowOutboxRecord].self, from: journalData)
        XCTAssertEqual(records.first(where: { $0.sessionID == sessionID })?.state, .acknowledged)

        // Relaunch retries cleanup from the durable acknowledged state.
        let relaunched = ScarecrowOutbox(
            outboxDirectory: outboxDirectory,
            transport: MockOutboxCloudTransport(),
            deliveryPolicy: .legacyCloudFallback,
            autoPublish: false)
        try await relaunched.start()
        XCTAssertFalse(relaunched.hasRetainedBytes(for: sessionID))
        let relaunchedPackage = await relaunched.package(for: sessionID)
        XCTAssertEqual(relaunchedPackage?.state, .acknowledged)
        let temporaryFiles = try FileManager.default.contentsOfDirectory(
            at: outboxDirectory, includingPropertiesForKeys: nil)
            .filter { $0.lastPathComponent.hasPrefix(".outbox_journal.json.") }
        XCTAssertTrue(temporaryFiles.isEmpty)
    }

    func testFailedPackageRemainsRetryableAfterRelaunch() async throws {
        let root = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let source = root.appendingPathComponent("relaunch-retry.wav")
        _ = try createSampleAudio(at: source)
        let outboxDirectory = root.appendingPathComponent("outbox")
        let offline = ScarecrowSimpleConnectivityProvider(isConnected: false)
        let first = ScarecrowOutbox(
            outboxDirectory: outboxDirectory,
            transport: MockOutboxCloudTransport(),
            connectivity: offline,
            deliveryPolicy: .legacyCloudFallback,
            autoPublish: false)
        try await first.start()
        let sessionID = "00000000-0000-4000-8000-000000000014"
        _ = try await first.journalPackage(
            sessionID: sessionID, createdAt: Date(), audioSourceURL: source)
        do {
            _ = try await first.publish(sessionID: sessionID)
            XCTFail("offline publication must fail")
        } catch ScarecrowOutboxError.offline {}

        let cloud = MockOutboxCloudTransport()
        let relaunched = ScarecrowOutbox(
            outboxDirectory: outboxDirectory,
            transport: cloud,
            connectivity: ScarecrowSimpleConnectivityProvider(isConnected: true),
            deliveryPolicy: .legacyCloudFallback,
            autoPublish: false)
        try await relaunched.start()
        let persisted = await relaunched.package(for: sessionID)
        XCTAssertEqual(persisted?.state, .failed)
        XCTAssertTrue(relaunched.hasRetainedBytes(for: sessionID))

        _ = try await relaunched.deliver(sessionID: sessionID)
        let retried = await relaunched.package(for: sessionID)
        XCTAssertEqual(retried?.state, .published)
    }

    func testJournalRejectsTraversalAbsoluteSeparatorsAndMalformedUUIDBeforeFilesystemUse() async throws {
        let root = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let source = root.appendingPathComponent("source.wav")
        _ = try createSampleAudio(at: source)
        let outbox = ScarecrowOutbox(
            outboxDirectory: root.appendingPathComponent("outbox"),
            transport: MockOutboxCloudTransport(),
            deliveryPolicy: .legacyCloudFallback,
            autoPublish: false)
        try await outbox.start()

        for value in ["..", "../escape", "/tmp/escape", "folder/escape", "folder\\escape", "bad\u{2215}id", "bad"] {
            do {
                _ = try await outbox.journalPackage(
                    sessionID: value, createdAt: Date(), audioSourceURL: source)
                XCTFail("accepted unsafe session ID \(value)")
            } catch {}
        }
        XCTAssertEqual(
            try FileManager.default.contentsOfDirectory(
                at: root.appendingPathComponent("outbox"),
                includingPropertiesForKeys: nil).filter { $0.hasDirectoryPath }.count,
            0)
    }

    func testRelaunchRejectsSymlinkSessionDirectory() async throws {
        let root = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let outboxDirectory = root.appendingPathComponent("outbox")
        let target = root.appendingPathComponent("target")
        try FileManager.default.createDirectory(at: outboxDirectory, withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: target, withIntermediateDirectories: true)
        try Data("audio".utf8).write(to: target.appendingPathComponent("audio.wav"))
        try FileManager.default.createSymbolicLink(
            at: outboxDirectory.appendingPathComponent("00000000-0000-4000-8000-00000000000a"),
            withDestinationURL: target)
        let outbox = ScarecrowOutbox(
            outboxDirectory: outboxDirectory,
            transport: MockOutboxCloudTransport(),
            deliveryPolicy: .legacyCloudFallback,
            autoPublish: false)
        do {
            try await outbox.start()
            XCTFail("symlink session directory must be rejected")
        } catch {}
    }

    func testInterruptedDirectAttemptRetainsBytesAndFallsBackExactlyOnce() async throws {
        let root = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let source = root.appendingPathComponent("fallback.wav")
        _ = try createSampleAudio(at: source)
        let cloud = MockOutboxCloudTransport()
        let nearby = MockNearbySender(shouldFail: true)
        let outbox = ScarecrowOutbox(
            outboxDirectory: root.appendingPathComponent("outbox"),
            transport: cloud,
            nearbySender: nearby,
            deliveryPolicy: .legacyCloudFallback,
            autoPublish: false)
        try await outbox.start()
        _ = try await outbox.journalPackage(
            sessionID: "00000000-0000-4000-8000-000000000003", createdAt: Date(), audioSourceURL: source)

        let progress = SafeArray<ScarecrowProgress>()
        _ = try await outbox.deliver(
            sessionID: "00000000-0000-4000-8000-000000000003",
            onProgress: { progress.append($0) })

        XCTAssertEqual(nearby.attempts, 1)
        let fallbackProgress = try XCTUnwrap(
            progress.values.first { $0.message == "Direct transfer unavailable; using iCloud" })
        XCTAssertEqual(fallbackProgress.phase, .validating)
        XCTAssertEqual(fallbackProgress.message, "Direct transfer unavailable; using iCloud")
        XCTAssertGreaterThanOrEqual(fallbackProgress.fraction, 0.6)
        // The CloudKit path reports its own scale, 0.05 through 0.80 and then
        // 1 at .complete. A bound indicator must never retreat when the direct
        // attempt hands over.
        let fractions = progress.values.map(\.fraction)
        XCTAssertGreaterThan(fractions.count, 2)
        XCTAssertEqual(fractions, fractions.sorted(), "progress moved backwards: \(fractions)")
        XCTAssertEqual(cloud.saved.filter { $0.recordType == "SessionManifest" }.count, 1)
        XCTAssertTrue(outbox.hasRetainedBytes(for: "00000000-0000-4000-8000-000000000003"))
        let fallbackPackage = await outbox.package(for: "00000000-0000-4000-8000-000000000003")
        XCTAssertEqual(fallbackPackage?.state, .published)

        XCTAssertEqual(fractions.last, 1, "stream did not reach 100%: \(fractions)")

        // A timeout releases the exclusive lease. Retrying remains direct-first,
        // then returns the idempotent CloudKit identity without republishing.
        //
        // The retry observes progress too. Its direct attempt fails again and
        // announces the same fallback floor, but publishCloudKit then takes an
        // idempotent early return -- so without a terminal event the indicator
        // would sit at that floor while deliver() reported success. Monotonicity
        // alone cannot catch that: a stream that stops at the floor is still
        // non-decreasing.
        let retryProgress = SafeArray<ScarecrowProgress>()
        _ = try await outbox.deliver(
            sessionID: "00000000-0000-4000-8000-000000000003",
            onProgress: { retryProgress.append($0) })
        XCTAssertEqual(nearby.attempts, 2)
        XCTAssertEqual(cloud.saved.filter { $0.recordType == "SessionManifest" }.count, 1)
        let retryFractions = retryProgress.values.map(\.fraction)
        XCTAssertEqual(retryFractions, retryFractions.sorted(), "retry moved backwards: \(retryFractions)")
        XCTAssertEqual(retryProgress.values.last?.phase, .complete)
        XCTAssertEqual(retryFractions.last, 1, "retry stream stalled at \(retryFractions)")
    }

    func testConcurrentDirectAttemptsAreCountedExactly() async throws {
        let root = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let source = root.appendingPathComponent("concurrent-fallback.wav")
        _ = try createSampleAudio(at: source)
        let cloud = MockOutboxCloudTransport()
        let nearby = MockNearbySender(waitForConcurrentAttempts: 2)
        let outbox = ScarecrowOutbox(
            outboxDirectory: root.appendingPathComponent("outbox"),
            transport: cloud,
            nearbySender: nearby,
            deliveryPolicy: .legacyCloudFallback,
            autoPublish: false)
        try await outbox.start()
        let firstID = "00000000-0000-4000-8000-0000000000d1"
        let secondID = "00000000-0000-4000-8000-0000000000d2"
        _ = try await outbox.journalPackage(
            sessionID: firstID, createdAt: Date(), audioSourceURL: source)
        _ = try await outbox.journalPackage(
            sessionID: secondID, createdAt: Date(), audioSourceURL: source)

        async let first = outbox.deliver(sessionID: firstID)
        async let second = outbox.deliver(sessionID: secondID)
        _ = try await (first, second)

        XCTAssertEqual(nearby.attempts, 2)
        XCTAssertTrue(cloud.saved.isEmpty)
    }

    func testRetainedDirectProgressAfterFallbackIsIgnored() async throws {
        let root = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let source = root.appendingPathComponent("retained-progress.wav")
        _ = try createSampleAudio(at: source)
        let nearby = MockNearbySender(
            shouldFail: true,
            retainProgressCallbackAfterFailure: true)
        let outbox = ScarecrowOutbox(
            outboxDirectory: root.appendingPathComponent("outbox"),
            transport: MockOutboxCloudTransport(),
            nearbySender: nearby,
            deliveryPolicy: .legacyCloudFallback,
            autoPublish: false)
        try await outbox.start()
        let sessionID = "00000000-0000-4000-8000-0000000000d3"
        _ = try await outbox.journalPackage(
            sessionID: sessionID, createdAt: Date(), audioSourceURL: source)

        let progress = SafeArray<ScarecrowProgress>()
        _ = try await outbox.deliver(
            sessionID: sessionID,
            onProgress: { progress.append($0) })
        let fallbackProgress = progress.values
        XCTAssertTrue(fallbackProgress.contains {
            $0.message == "Direct transfer unavailable; using iCloud"
        })
        XCTAssertEqual(fallbackProgress.last?.fraction, 1)

        nearby.emitRetainedProgress()

        XCTAssertEqual(progress.values, fallbackProgress)
        XCTAssertEqual(
            progress.values.map(\.fraction),
            progress.values.map(\.fraction).sorted(),
            "retained direct progress moved fallback progress backwards")
    }

    func testCancelledDirectAttemptDoesNotFallThroughToCloudKit() async throws {
        let root = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let source = root.appendingPathComponent("cancelled.wav")
        _ = try createSampleAudio(at: source)
        let cloud = MockOutboxCloudTransport()
        let nearby = MockNearbySender(shouldCancel: true)
        let outbox = ScarecrowOutbox(
            outboxDirectory: root.appendingPathComponent("outbox"),
            transport: cloud,
            nearbySender: nearby,
            deliveryPolicy: .legacyCloudFallback,
            autoPublish: false)
        try await outbox.start()
        let sessionID = "00000000-0000-4000-8000-00000000000c"
        _ = try await outbox.journalPackage(
            sessionID: sessionID, createdAt: Date(), audioSourceURL: source)

        do {
            _ = try await outbox.deliver(sessionID: sessionID)
            XCTFail("cancellation must be rethrown")
        } catch is CancellationError {}

        XCTAssertEqual(nearby.attempts, 1)
        XCTAssertTrue(cloud.saved.isEmpty)
        XCTAssertTrue(outbox.hasRetainedBytes(for: sessionID))
    }

    func testRelaunchDiscoversUnacknowledgedPackagesAndPublishes() async throws {
        let rootDir = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: rootDir) }

        let outboxDir = rootDir.appendingPathComponent("outbox", isDirectory: true)
        let sessionIDs = [
            "00000000-0000-4000-8000-0000000000f1",
            "00000000-0000-4000-8000-0000000000f2",
        ]
        let seed = ScarecrowOutbox(
            outboxDirectory: outboxDir,
            transport: MockOutboxCloudTransport(),
            deliveryPolicy: .legacyCloudFallback,
            autoPublish: false)
        try await seed.start()
        for sessionID in sessionIDs {
            let sourceURL = rootDir.appendingPathComponent("\(sessionID).wav")
            _ = try createSampleAudio(at: sourceURL, byteCount: 500)
            _ = try await seed.journalPackage(
                sessionID: sessionID,
                createdAt: Date(),
                audioSourceURL: sourceURL)
        }

        let transport = MockOutboxCloudTransport()
        let connectivity = ScarecrowSimpleConnectivityProvider(isConnected: true)
        let nearby = MockNearbySender(shouldFail: true)

        let outbox = ScarecrowOutbox(
            outboxDirectory: outboxDir,
            transport: transport,
            connectivity: connectivity,
            nearbySender: nearby,
            deliveryPolicy: .legacyCloudFallback,
            autoPublish: false
        )
        try await outbox.start()

        let pendingBefore = await outbox.pendingPackages()
        XCTAssertEqual(pendingBefore.count, 2)
        let journaledIDs = pendingBefore.map(\.sessionID).sorted()
        XCTAssertEqual(journaledIDs, sessionIDs)

        // Relaunch with auto-publish
        let relaunchResults = try await outbox.relaunch()
        XCTAssertEqual(relaunchResults.count, 2)
        XCTAssertEqual(relaunchResults.map(\.sessionID).sorted(), journaledIDs)
        XCTAssertEqual(nearby.attempts, 2)

        // Both published and bytes retained
        for id in journaledIDs {
            let pkg = await outbox.package(for: id)
            XCTAssertEqual(pkg?.state, .published)
            XCTAssertTrue(outbox.hasRetainedBytes(for: id))
        }
    }

    func testLegacyMigrationPersistsAliasAcrossRelaunchAndAcceptsOnlyExactLegacyAck() async throws {
        let root = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let outboxDirectory = root.appendingPathComponent("outbox", isDirectory: true)
        try FileManager.default.createDirectory(at: outboxDirectory, withIntermediateDirectories: true)

        let legacyID = "legacy-published-session"
        let legacyDirectory = outboxDirectory.appendingPathComponent(legacyID, isDirectory: true)
        try FileManager.default.createDirectory(at: legacyDirectory, withIntermediateDirectories: false)
        let audio = try createSampleAudio(at: legacyDirectory.appendingPathComponent("audio.wav"), byteCount: 700)
        let audioSHA = SHA256.hash(data: audio).map { String(format: "%02x", $0) }.joined()
        let manifestDigest = String(repeating: "d", count: 64)
        let legacyRecord = ScarecrowOutboxRecord(
            sessionID: legacyID,
            createdAt: Date(timeIntervalSince1970: 100),
            audioByteCount: Int64(audio.count),
            audioSHA256: audioSHA,
            manifestDigest: manifestDigest,
            state: .published)
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        encoder.dateEncodingStrategy = .iso8601
        try encoder.encode([legacyRecord]).write(
            to: outboxDirectory.appendingPathComponent("outbox_journal.json"),
            options: .atomic)

        let transport = MockOutboxCloudTransport()
        let first = ScarecrowOutbox(
            outboxDirectory: outboxDirectory,
            transport: transport,
            deliveryPolicy: .legacyCloudFallback,
            autoPublish: false)
        try await first.start()
        let firstCatalog = await first.allPackages()
        let migrated = try XCTUnwrap(firstCatalog.first)
        XCTAssertNoThrow(try ScarecrowCanonicalSessionID.validate(migrated.sessionID))
        XCTAssertEqual(migrated.originalSessionID, legacyID)
        XCTAssertEqual(migrated.manifestDigest, manifestDigest)

        let relaunched = ScarecrowOutbox(
            outboxDirectory: outboxDirectory,
            transport: transport,
            deliveryPolicy: .legacyCloudFallback,
            autoPublish: false)
        try await relaunched.start()
        let relaunchedCatalog = await relaunched.allPackages()
        let durable = try XCTUnwrap(relaunchedCatalog.first)
        XCTAssertEqual(durable.originalSessionID, legacyID)
        XCTAssertEqual(durable.manifestDigest, manifestDigest)

        let receipt = PhoneImportReceipt(
            sessionID: legacyID,
            manifestDigest: manifestDigest,
            audioSHA256: audioSHA,
            audioByteCount: Int64(audio.count),
            importedAt: Date(),
            eventCounts: [:])
        let receiptURL = root.appendingPathComponent("legacy-receipt.json")
        try receipt.canonicalData().write(to: receiptURL, options: .atomic)
        let acknowledgement = CKRecord(
            recordType: ScarecrowRecordType.sessionAck.rawValue,
            recordID: .init(recordName: "ack-legacy", zoneID: ScarecrowZoneConfig.defaultZoneID))
        acknowledgement["session_id"] = legacyID as CKRecordValue
        acknowledgement["receipt_digest"] = try receipt.receiptDigest() as CKRecordValue
        acknowledgement["receipt"] = CKAsset(fileURL: receiptURL)

        let accepted = try await relaunched.processReceiptRecord(acknowledgement)
        let acknowledged = await relaunched.package(for: durable.sessionID)
        XCTAssertTrue(accepted)
        XCTAssertEqual(acknowledged?.state, .acknowledged)
        XCTAssertFalse(relaunched.hasRetainedBytes(for: durable.sessionID))

        let unrelated = CKRecord(
            recordType: ScarecrowRecordType.sessionAck.rawValue,
            recordID: .init(recordName: "ack-unrelated", zoneID: ScarecrowZoneConfig.defaultZoneID))
        unrelated["session_id"] = "unrelated-legacy-id" as CKRecordValue
        unrelated["receipt_digest"] = try receipt.receiptDigest() as CKRecordValue
        unrelated["receipt"] = CKAsset(fileURL: receiptURL)
        await XCTAssertThrowsErrorAsync(try await relaunched.processReceiptRecord(unrelated))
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
            deliveryPolicy: .legacyCloudFallback,
            autoPublish: true
        )
        try await outbox.start()

        let statusHistory = SafeArray<ScarecrowOutboxStatus.State>()
        await outbox.setStatusObserver { status in
            statusHistory.append(status.state)
        }

        // Journal package while offline
        _ = try await outbox.journalPackage(
            sessionID: "00000000-0000-4000-8000-000000000004",
            createdAt: Date(),
            audioSourceURL: sourceAudioURL
        )

        // Attempt manual publish while offline throws offline error
        do {
            _ = try await outbox.publish(sessionID: "00000000-0000-4000-8000-000000000004")
            XCTFail("Expected offline error")
        } catch let error as ScarecrowOutboxError {
            XCTAssertEqual(error, .offline)
        }

        XCTAssertEqual(transport.saved.count, 0)
        XCTAssertTrue(outbox.hasRetainedBytes(for: "00000000-0000-4000-8000-000000000004"))

        // Connectivity restored!
        connectivity.setConnected(true)

        // Allow async connectivity retry task to execute
        try await Task.sleep(for: .milliseconds(150))

        // Should now be published
        let pkg = await outbox.package(for: "00000000-0000-4000-8000-000000000004")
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
            deliveryPolicy: .legacyCloudFallback,
            autoPublish: false
        )
        try await outbox.start()

        _ = try await outbox.journalPackage(
            sessionID: "00000000-0000-4000-8000-000000000005",
            createdAt: Date(timeIntervalSince1970: 0),
            audioSourceURL: sourceAudioURL
        )

        let uploadResult = try await outbox.publish(sessionID: "00000000-0000-4000-8000-000000000005")
        XCTAssertTrue(outbox.hasRetainedBytes(for: "00000000-0000-4000-8000-000000000005"))

        // Create an invalid receipt (mismatched digest)
        let invalidReceipt = PhoneImportReceipt(
            sessionID: "00000000-0000-4000-8000-000000000005",
            manifestDigest: String(repeating: "f", count: 64),
            audioSHA256: audioSHA,
            audioByteCount: Int64(audioData.count),
            importedAt: Date(),
            eventCounts: [:]
        )
        let invalidReceiptURL = rootDir.appendingPathComponent("bad_receipt.json")
        try invalidReceipt.canonicalData().write(to: invalidReceiptURL)
        let badAckRecord = try SessionAckRecord(
            sessionID: "00000000-0000-4000-8000-000000000005",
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
        XCTAssertTrue(outbox.hasRetainedBytes(for: "00000000-0000-4000-8000-000000000005"))

        // Create an exact matching valid receipt
        let validReceipt = PhoneImportReceipt(
            sessionID: "00000000-0000-4000-8000-000000000005",
            manifestDigest: uploadResult.manifestDigest,
            audioSHA256: audioSHA,
            audioByteCount: Int64(audioData.count),
            importedAt: Date(),
            eventCounts: [:]
        )
        let validReceiptURL = rootDir.appendingPathComponent("good_receipt.json")
        try validReceipt.canonicalData().write(to: validReceiptURL)
        let goodAckRecord = try SessionAckRecord(
            sessionID: "00000000-0000-4000-8000-000000000005",
            receiptDigest: try validReceipt.receiptDigest(),
            receipt: CKAsset(fileURL: validReceiptURL)
        ).record()

        let accepted = try await outbox.processReceiptRecord(goodAckRecord)
        XCTAssertTrue(accepted)

        // State is acknowledged and bytes are purged
        let pkg = await outbox.package(for: "00000000-0000-4000-8000-000000000005")
        XCTAssertEqual(pkg?.state, .acknowledged)
        XCTAssertFalse(outbox.hasRetainedBytes(for: "00000000-0000-4000-8000-000000000005"))

        let relaunched = ScarecrowOutbox(
            outboxDirectory: outboxDir,
            transport: transport,
            deliveryPolicy: .legacyCloudFallback,
            autoPublish: false)
        try await relaunched.start()
        let catalog = await relaunched.allPackages()
        XCTAssertEqual(catalog.map(\.sessionID), ["00000000-0000-4000-8000-000000000005"])
        XCTAssertEqual(catalog.first?.state, .acknowledged)
        XCTAssertEqual(catalog.first?.audioByteCount, Int64(audioData.count))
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
            deliveryPolicy: .legacyCloudFallback,
            autoPublish: false
        )
        try await outbox.start()

        _ = try await outbox.journalPackage(
            sessionID: "00000000-0000-4000-8000-000000000006",
            createdAt: Date(timeIntervalSince1970: 0),
            audioSourceURL: sourceAudioURL
        )

        let firstResult = try await outbox.publish(sessionID: "00000000-0000-4000-8000-000000000006")
        XCTAssertTrue(outbox.hasRetainedBytes(for: "00000000-0000-4000-8000-000000000006"))
        let firstSavedCount = transport.saved.count

        // Second publish returns identical result and does not duplicate records or delete bytes
        let secondResult = try await outbox.publish(sessionID: "00000000-0000-4000-8000-000000000006")
        XCTAssertEqual(firstResult, secondResult)
        XCTAssertEqual(secondResult.sessionID, "00000000-0000-4000-8000-000000000006")
        XCTAssertEqual(secondResult.manifestDigest, firstResult.manifestDigest)
        XCTAssertEqual(secondResult.chunkRecordName, firstResult.chunkRecordName)
        XCTAssertEqual(secondResult.manifestRecordName, firstResult.manifestRecordName)

        XCTAssertTrue(outbox.hasRetainedBytes(for: "00000000-0000-4000-8000-000000000006"))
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
            deliveryPolicy: .legacyCloudFallback,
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
            deliveryPolicy: .legacyCloudFallback,
            autoPublish: false
        )
        try await outbox.start()

        let record = try await outbox.journalPackage(
            sessionID: "00000000-0000-4000-8000-000000000007",
            createdAt: Date(),
            audioSourceURL: sourceAudioURL
        )

        XCTAssertTrue(record.isMarkedIncomplete)
        XCTAssertTrue(outbox.hasRetainedBytes(for: "00000000-0000-4000-8000-000000000007"))

        // Attempting to publish must be rejected
        do {
            _ = try await outbox.publish(sessionID: "00000000-0000-4000-8000-000000000007")
            XCTFail("Expected incompletePackage error")
        } catch let error as ScarecrowOutboxError {
            guard case .incompletePackage = error else {
                return XCTFail("Unexpected error: \(error)")
            }
        }

        // Must NOT save any records to CloudKit
        XCTAssertEqual(transport.saved.count, 0)
        // Must retain all bytes on disk
        XCTAssertTrue(outbox.hasRetainedBytes(for: "00000000-0000-4000-8000-000000000007"))

        // Relaunch skips incomplete packages
        let relaunchResults = try await outbox.relaunch()
        XCTAssertEqual(relaunchResults.count, 0)
        XCTAssertEqual(transport.saved.count, 0)
        XCTAssertTrue(outbox.hasRetainedBytes(for: "00000000-0000-4000-8000-000000000007"))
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
            deliveryPolicy: .legacyCloudFallback,
            autoPublish: false
        )
        try await outbox.start()

        _ = try await outbox.journalPackage(
            sessionID: "00000000-0000-4000-8000-000000000008",
            createdAt: Date(timeIntervalSince1970: 0),
            audioSourceURL: sourceAudioURL
        )
        let uploadResult = try await outbox.publish(sessionID: "00000000-0000-4000-8000-000000000008")

        // Prepare valid ack record
        let receipt = PhoneImportReceipt(
            sessionID: "00000000-0000-4000-8000-000000000008",
            manifestDigest: uploadResult.manifestDigest,
            audioSHA256: audioSHA,
            audioByteCount: Int64(audioData.count),
            importedAt: Date(),
            eventCounts: [:]
        )
        let receiptURL = rootDir.appendingPathComponent("receipt_zone.json")
        try receipt.canonicalData().write(to: receiptURL)
        let ackRecord = try SessionAckRecord(
            sessionID: "00000000-0000-4000-8000-000000000008",
            receiptDigest: try receipt.receiptDigest(),
            receipt: CKAsset(fileURL: receiptURL)
        ).record()

        // Add a chunk record and manifest record to zone changes (which should be ignored by receipt consumer)
        let dummyManifest = CKRecord(recordType: ScarecrowRecordType.sessionManifest.rawValue, recordID: .init(recordName: "manifest-00000000-0000-4000-8000-000000000008"))
        transport.changePages = [
            ScarecrowZoneChangesResult(
                changedRecords: [dummyManifest, ackRecord],
                serverChangeToken: ScarecrowServerChangeToken(tokenString: "token-zone-1"),
                moreComing: false
            )
        ]

        let acknowledged = try await outbox.fetchAndProcessZoneReceipts()
        XCTAssertEqual(acknowledged, ["00000000-0000-4000-8000-000000000008"])
        XCTAssertFalse(outbox.hasRetainedBytes(for: "00000000-0000-4000-8000-000000000008"))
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
            deliveryPolicy: .legacyCloudFallback,
            autoPublish: false)
        try await outbox.start()
        _ = try await outbox.journalPackage(
            sessionID: "00000000-0000-4000-8000-000000000009",
            createdAt: Date(timeIntervalSince1970: 0),
            audioSourceURL: sourceAudioURL)
        let uploadResult = try await outbox.publish(sessionID: "00000000-0000-4000-8000-000000000009")

        func ackRecord(audioSHA256: String, fileName: String) throws -> CKRecord {
            let receipt = PhoneImportReceipt(
                sessionID: "00000000-0000-4000-8000-000000000009",
                manifestDigest: uploadResult.manifestDigest,
                audioSHA256: audioSHA256,
                audioByteCount: Int64(audioData.count),
                importedAt: Date(),
                eventCounts: [:])
            let receiptURL = rootDir.appendingPathComponent(fileName)
            try receipt.canonicalData().write(to: receiptURL)
            return try SessionAckRecord(
                sessionID: "00000000-0000-4000-8000-000000000009",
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
        XCTAssertTrue(outbox.hasRetainedBytes(for: "00000000-0000-4000-8000-000000000009"))

        transport.changePagePointer = 0
        transport.changePages = [
            ScarecrowZoneChangesResult(
                changedRecords: [try ackRecord(audioSHA256: audioSHA, fileName: "good.json")],
                serverChangeToken: .init(tokenString: "saved-after-success"),
                moreComing: false),
        ]
        let acknowledged = try await outbox.fetchAndProcessZoneReceipts()
        let savedCursor = try await cursorStore.loadToken(for: ScarecrowZoneConfig.defaultZoneID)
        XCTAssertEqual(acknowledged, ["00000000-0000-4000-8000-000000000009"])
        XCTAssertEqual(savedCursor?.stringValue, "saved-after-success")
        XCTAssertFalse(outbox.hasRetainedBytes(for: "00000000-0000-4000-8000-000000000009"))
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
