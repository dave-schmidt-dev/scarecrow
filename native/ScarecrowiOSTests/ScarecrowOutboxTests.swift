import Combine
import CryptoKit
import Foundation
@testable import ScarecrowiOS
@testable import ScarecrowShared
import XCTest

final class ScarecrowOutboxTests: XCTestCase {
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
        let receiptManifestDigest: String?
        private let attemptsLock = NSLock()
        private var attemptCount = 0
        private var waitingAttemptContinuations: [CheckedContinuation<Void, Never>] = []

        var attempts: Int {
            attemptsLock.withLock { attemptCount }
        }

        init(
            shouldFail: Bool = false,
            shouldCancel: Bool = false,
            terminalContentInvalid: Bool = false,
            waitForConcurrentAttempts: Int? = nil,
            receiptManifestDigest: String? = nil
        ) {
            self.shouldFail = shouldFail
            self.shouldCancel = shouldCancel
            self.terminalContentInvalid = terminalContentInvalid
            self.waitForConcurrentAttempts = waitForConcurrentAttempts
            self.receiptManifestDigest = receiptManifestDigest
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
                onProgress(.init(
                    phase: .savingChunk,
                    message: "Sending recording directly",
                    fraction: 0.6))
                throw ScarecrowNearbyError.timeout("receipt receive")
            }
            let receipt = PhoneImportReceipt(
                sessionID: record.sessionID,
                manifestDigest: try receiptManifestDigest ?? XCTUnwrap(record.manifestDigest),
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

    func testJournalClosedPackageAndDeliver() async throws {
        let rootDir = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: rootDir) }

        let sourceAudioURL = rootDir.appendingPathComponent("source.wav")
        let audioData = try createSampleAudio(at: sourceAudioURL)
        let audioSHA = SHA256.hash(data: audioData).map { String(format: "%02x", $0) }.joined()

        let events = ScarecrowEventsAsset(events: [
            .note(text: "Test Note", timestamp: Date(timeIntervalSince1970: 0), id: "n1")
        ])

        let nearby = MockNearbySender()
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
            connectivity: ScarecrowSimpleConnectivityProvider(isConnected: true),
            nearbySender: nearby,
            recordingLibrary: library,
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

        let uploadResult = try await outbox.publish(sessionID: "00000000-0000-4000-8000-000000000001")

        XCTAssertEqual(uploadResult.sessionID, "00000000-0000-4000-8000-000000000001")
        XCTAssertEqual(uploadResult.manifestDigest, record.manifestDigest)
        XCTAssertEqual(nearby.attempts, 1)
        let updatedRecord = await outbox.package(for: "00000000-0000-4000-8000-000000000001")
        XCTAssertEqual(updatedRecord?.state, .acknowledged)
        XCTAssertFalse(outbox.hasRetainedBytes(for: "00000000-0000-4000-8000-000000000001"))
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
            recordingLibrary: library,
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
        let nearby = MockNearbySender()
        let relaunched = ScarecrowOutbox(
            outboxDirectory: outboxDirectory,
            nearbySender: nearby,
            autoPublish: false)
        try await relaunched.start()
        let restoredPackage = await relaunched.package(for: sessionID)
        let restored = try XCTUnwrap(restoredPackage)
        XCTAssertEqual(restored.eventsByteCount, journaled.eventsByteCount)
        XCTAssertEqual(restored.eventsSHA256, journaled.eventsSHA256)
        XCTAssertEqual(restored.manifestDigest, journaled.manifestDigest)

        await XCTAssertThrowsErrorAsync(try await relaunched.publish(sessionID: sessionID))
        XCTAssertEqual(nearby.attempts, 0)
        let rejectedPackage = await relaunched.package(for: sessionID)
        XCTAssertEqual(rejectedPackage?.state, .failed)

        try expectedEvents.write(to: stagedEventsURL, options: .atomic)
        let retried = try await relaunched.publish(sessionID: sessionID)
        XCTAssertEqual(retried.manifestDigest, journaled.manifestDigest)
        XCTAssertEqual(nearby.attempts, 1)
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
            recordingLibrary: library,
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
            nearbySender: MockNearbySender(),
            recordingLibrary: library,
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

    func testDirectExactReceiptAcknowledgesAndPurgesStaging() async throws {
        let root = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let source = root.appendingPathComponent("direct.wav")
        _ = try createSampleAudio(at: source)
        let nearby = MockNearbySender()
        let outbox = ScarecrowOutbox(
            outboxDirectory: root.appendingPathComponent("outbox"),
            nearbySender: nearby,
            autoPublish: false)
        try await outbox.start()
        _ = try await outbox.journalPackage(
            sessionID: "00000000-0000-4000-8000-000000000002", createdAt: Date(), audioSourceURL: source)

        _ = try await outbox.deliver(sessionID: "00000000-0000-4000-8000-000000000002")

        XCTAssertEqual(nearby.attempts, 1)
        XCTAssertFalse(outbox.hasRetainedBytes(for: "00000000-0000-4000-8000-000000000002"))
        let exactPackage = await outbox.package(for: "00000000-0000-4000-8000-000000000002")
        XCTAssertEqual(exactPackage?.state, .acknowledged)
    }

    func testTerminalNearbyContentFailureSkipsAutomaticRetry() async throws {
        let root = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let source = root.appendingPathComponent("terminal-rejection.wav")
        _ = try createSampleAudio(at: source)
        let nearby = MockNearbySender(terminalContentInvalid: true)
        let outbox = ScarecrowOutbox(
            outboxDirectory: root.appendingPathComponent("outbox"),
            nearbySender: nearby,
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
        let outbox = ScarecrowOutbox(
            outboxDirectory: outboxDirectory,
            nearbySender: MockNearbySender(),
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

        let journalData = try Data(contentsOf: outboxDirectory.appendingPathComponent("outbox_journal.json"))
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601
        let records = try decoder.decode([ScarecrowOutboxRecord].self, from: journalData)
        XCTAssertEqual(records.first(where: { $0.sessionID == sessionID })?.state, .acknowledged)

        // Relaunch retries cleanup from the durable acknowledged state.
        let relaunched = ScarecrowOutbox(
            outboxDirectory: outboxDirectory,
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
        let first = ScarecrowOutbox(
            outboxDirectory: outboxDirectory,
            nearbySender: MockNearbySender(shouldFail: true),
            autoPublish: false)
        try await first.start()
        let sessionID = "00000000-0000-4000-8000-000000000014"
        _ = try await first.journalPackage(
            sessionID: sessionID, createdAt: Date(), audioSourceURL: source)
        do {
            _ = try await first.publish(sessionID: sessionID)
            XCTFail("an unreachable Mac must fail delivery")
        } catch is ScarecrowNearbyError {}

        let nearby = MockNearbySender()
        let relaunched = ScarecrowOutbox(
            outboxDirectory: outboxDirectory,
            connectivity: ScarecrowSimpleConnectivityProvider(isConnected: true),
            nearbySender: nearby,
            autoPublish: false)
        try await relaunched.start()
        let persisted = await relaunched.package(for: sessionID)
        XCTAssertEqual(persisted?.state, .failed)
        XCTAssertTrue(relaunched.hasRetainedBytes(for: sessionID))

        _ = try await relaunched.deliver(sessionID: sessionID)
        let retried = await relaunched.package(for: sessionID)
        XCTAssertEqual(retried?.state, .acknowledged)
        XCTAssertEqual(nearby.attempts, 1)
    }

    func testJournalRejectsTraversalAbsoluteSeparatorsAndMalformedUUIDBeforeFilesystemUse() async throws {
        let root = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let source = root.appendingPathComponent("source.wav")
        _ = try createSampleAudio(at: source)
        let outbox = ScarecrowOutbox(
            outboxDirectory: root.appendingPathComponent("outbox"),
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
            autoPublish: false)
        do {
            try await outbox.start()
            XCTFail("symlink session directory must be rejected")
        } catch {}
    }

    func testInterruptedDirectAttemptRetainsBytesAndStaysRetryable() async throws {
        let root = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let source = root.appendingPathComponent("interrupted.wav")
        _ = try createSampleAudio(at: source)
        let nearby = MockNearbySender(shouldFail: true)
        let outbox = ScarecrowOutbox(
            outboxDirectory: root.appendingPathComponent("outbox"),
            nearbySender: nearby,
            autoPublish: false)
        try await outbox.start()
        let sessionID = "00000000-0000-4000-8000-000000000003"
        _ = try await outbox.journalPackage(
            sessionID: sessionID, createdAt: Date(), audioSourceURL: source)

        let progress = SafeArray<ScarecrowProgress>()
        do {
            _ = try await outbox.deliver(
                sessionID: sessionID,
                onProgress: { progress.append($0) })
            XCTFail("an interrupted direct attempt must fail")
        } catch let error as ScarecrowNearbyError {
            XCTAssertEqual(error, .timeout("receipt receive"))
        }

        XCTAssertEqual(nearby.attempts, 1)
        XCTAssertEqual(progress.values.map(\.fraction), [0.6])
        XCTAssertTrue(outbox.hasRetainedBytes(for: sessionID))
        let failed = await outbox.package(for: sessionID)
        XCTAssertEqual(failed?.state, .failed)
        let pending = await outbox.pendingPackages()
        XCTAssertEqual(pending.map(\.sessionID), [sessionID])

        // A timeout releases the exclusive lease, so a retry sends again.
        await XCTAssertThrowsErrorAsync(try await outbox.deliver(sessionID: sessionID))
        XCTAssertEqual(nearby.attempts, 2)
        XCTAssertTrue(outbox.hasRetainedBytes(for: sessionID))
    }

    func testConcurrentDirectAttemptsAreCountedExactly() async throws {
        let root = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let source = root.appendingPathComponent("concurrent-fallback.wav")
        _ = try createSampleAudio(at: source)
        let nearby = MockNearbySender(waitForConcurrentAttempts: 2)
        let outbox = ScarecrowOutbox(
            outboxDirectory: root.appendingPathComponent("outbox"),
            nearbySender: nearby,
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
    }

    func testCancelledDirectAttemptRetainsBytes() async throws {
        let root = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let source = root.appendingPathComponent("cancelled.wav")
        _ = try createSampleAudio(at: source)
        let nearby = MockNearbySender(shouldCancel: true)
        let outbox = ScarecrowOutbox(
            outboxDirectory: root.appendingPathComponent("outbox"),
            nearbySender: nearby,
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
        XCTAssertTrue(outbox.hasRetainedBytes(for: sessionID))
    }

    func testRelaunchDiscoversUnacknowledgedPackagesAndDelivers() async throws {
        let rootDir = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: rootDir) }

        let outboxDir = rootDir.appendingPathComponent("outbox", isDirectory: true)
        let sessionIDs = [
            "00000000-0000-4000-8000-0000000000f1",
            "00000000-0000-4000-8000-0000000000f2",
        ]
        let seed = ScarecrowOutbox(
            outboxDirectory: outboxDir,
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

        let connectivity = ScarecrowSimpleConnectivityProvider(isConnected: true)
        let nearby = MockNearbySender()

        let outbox = ScarecrowOutbox(
            outboxDirectory: outboxDir,
            connectivity: connectivity,
            nearbySender: nearby,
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

        // Both acknowledged and staging purged
        for id in journaledIDs {
            let pkg = await outbox.package(for: id)
            XCTAssertEqual(pkg?.state, .acknowledged)
            XCTAssertFalse(outbox.hasRetainedBytes(for: id))
        }
    }

    func testLegacyMigrationPersistsAliasAcrossRelaunch() async throws {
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

        let first = ScarecrowOutbox(
            outboxDirectory: outboxDirectory,
            autoPublish: false)
        try await first.start()
        let firstCatalog = await first.allPackages()
        let migrated = try XCTUnwrap(firstCatalog.first)
        XCTAssertNoThrow(try ScarecrowCanonicalSessionID.validate(migrated.sessionID))
        XCTAssertEqual(migrated.originalSessionID, legacyID)
        XCTAssertEqual(migrated.manifestDigest, manifestDigest)

        let relaunched = ScarecrowOutbox(
            outboxDirectory: outboxDirectory,
            autoPublish: false)
        try await relaunched.start()
        let relaunchedCatalog = await relaunched.allPackages()
        let durable = try XCTUnwrap(relaunchedCatalog.first)
        XCTAssertEqual(durable.originalSessionID, legacyID)
        XCTAssertEqual(durable.manifestDigest, manifestDigest)
    }

    func testConnectivityChangesTriggerVisibleRetries() async throws {
        let rootDir = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: rootDir) }

        let sourceAudioURL = rootDir.appendingPathComponent("source.wav")
        _ = try createSampleAudio(at: sourceAudioURL)

        let nearby = MockNearbySender()
        let connectivity = ScarecrowSimpleConnectivityProvider(isConnected: false)
        let outboxDir = rootDir.appendingPathComponent("outbox", isDirectory: true)

        let outbox = ScarecrowOutbox(
            outboxDirectory: outboxDir,
            connectivity: connectivity,
            nearbySender: nearby,
            autoPublish: true
        )
        try await outbox.start()

        let statusHistory = SafeArray<ScarecrowOutboxStatus.State>()
        await outbox.setStatusObserver { status in
            statusHistory.append(status.state)
        }

        _ = try await outbox.journalPackage(
            sessionID: "00000000-0000-4000-8000-000000000004",
            createdAt: Date(),
            audioSourceURL: sourceAudioURL
        )

        // Offline: pending packages are retained, not sent.
        let offlineResults = try await outbox.publishAllPending()
        XCTAssertTrue(offlineResults.isEmpty)
        XCTAssertEqual(nearby.attempts, 0)
        XCTAssertTrue(outbox.hasRetainedBytes(for: "00000000-0000-4000-8000-000000000004"))

        connectivity.setConnected(true)

        // Allow the async connectivity retry task to execute.
        try await Task.sleep(for: .milliseconds(150))

        let pkg = await outbox.package(for: "00000000-0000-4000-8000-000000000004")
        XCTAssertEqual(pkg?.state, .acknowledged)
        XCTAssertEqual(nearby.attempts, 1)
        XCTAssertTrue(statusHistory.values.contains(.offline))
        XCTAssertTrue(statusHistory.values.contains(.retrying))
    }

    func testRetainsBytesUntilExactMacReceiptValidation() async throws {
        let rootDir = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: rootDir) }

        let sourceAudioURL = rootDir.appendingPathComponent("source.wav")
        let audioData = try createSampleAudio(at: sourceAudioURL, byteCount: 800)
        let outboxDir = rootDir.appendingPathComponent("outbox", isDirectory: true)
        let sessionID = "00000000-0000-4000-8000-000000000005"

        let mismatched = ScarecrowOutbox(
            outboxDirectory: outboxDir,
            nearbySender: MockNearbySender(receiptManifestDigest: String(repeating: "f", count: 64)),
            autoPublish: false
        )
        try await mismatched.start()
        _ = try await mismatched.journalPackage(
            sessionID: sessionID,
            createdAt: Date(timeIntervalSince1970: 0),
            audioSourceURL: sourceAudioURL
        )

        // A receipt for a different manifest must not acknowledge or purge.
        await XCTAssertThrowsErrorAsync(try await mismatched.deliver(sessionID: sessionID))
        XCTAssertTrue(mismatched.hasRetainedBytes(for: sessionID))
        let unacknowledged = await mismatched.package(for: sessionID)
        XCTAssertNotEqual(unacknowledged?.state, .acknowledged)

        let exact = ScarecrowOutbox(
            outboxDirectory: outboxDir,
            nearbySender: MockNearbySender(),
            autoPublish: false)
        try await exact.start()
        _ = try await exact.deliver(sessionID: sessionID)
        let pkg = await exact.package(for: sessionID)
        XCTAssertEqual(pkg?.state, .acknowledged)
        XCTAssertFalse(exact.hasRetainedBytes(for: sessionID))

        let relaunched = ScarecrowOutbox(
            outboxDirectory: outboxDir,
            autoPublish: false)
        try await relaunched.start()
        let catalog = await relaunched.allPackages()
        XCTAssertEqual(catalog.map(\.sessionID), [sessionID])
        XCTAssertEqual(catalog.first?.state, .acknowledged)
        XCTAssertEqual(catalog.first?.audioByteCount, Int64(audioData.count))
    }

    func testDuplicateDeliveryReturnsSameIdentityWithoutResending() async throws {
        let rootDir = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: rootDir) }

        let sourceAudioURL = rootDir.appendingPathComponent("source.wav")
        _ = try createSampleAudio(at: sourceAudioURL)

        let nearby = MockNearbySender()
        let outbox = ScarecrowOutbox(
            outboxDirectory: rootDir.appendingPathComponent("outbox", isDirectory: true),
            nearbySender: nearby,
            autoPublish: false
        )
        try await outbox.start()

        _ = try await outbox.journalPackage(
            sessionID: "00000000-0000-4000-8000-000000000006",
            createdAt: Date(timeIntervalSince1970: 0),
            audioSourceURL: sourceAudioURL
        )

        let firstResult = try await outbox.publish(sessionID: "00000000-0000-4000-8000-000000000006")
        let secondResult = try await outbox.publish(sessionID: "00000000-0000-4000-8000-000000000006")
        XCTAssertEqual(firstResult, secondResult)
        XCTAssertEqual(secondResult.sessionID, "00000000-0000-4000-8000-000000000006")
        XCTAssertEqual(nearby.attempts, 1)
    }

    func testRejectsPublicationForIncompletePackagesAndRetainsBytes() async throws {
        let rootDir = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: rootDir) }

        let sourceAudioURL = rootDir.appendingPathComponent("source.wav")
        _ = try createSampleAudio(at: sourceAudioURL, byteCount: 400)
        let incompleteMarker = rootDir.appendingPathComponent("source.wav.incomplete")
        try Data("in progress\n".utf8).write(to: incompleteMarker)

        let nearby = MockNearbySender()
        let outboxDir = rootDir.appendingPathComponent("outbox", isDirectory: true)

        let outbox = ScarecrowOutbox(
            outboxDirectory: outboxDir,
            nearbySender: nearby,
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

        // Must NOT send anything to the Mac
        XCTAssertEqual(nearby.attempts, 0)
        // Must retain all bytes on disk
        XCTAssertTrue(outbox.hasRetainedBytes(for: "00000000-0000-4000-8000-000000000007"))

        // Relaunch skips incomplete packages
        let relaunchResults = try await outbox.relaunch()
        XCTAssertEqual(relaunchResults.count, 0)
        XCTAssertEqual(nearby.attempts, 0)
        XCTAssertTrue(outbox.hasRetainedBytes(for: "00000000-0000-4000-8000-000000000007"))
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
