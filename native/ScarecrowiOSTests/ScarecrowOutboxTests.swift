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

        func destinationPairID() throws -> String? { "test-pair" }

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

    func createTempDirectory() -> URL {
        let dir = FileManager.default.temporaryDirectory
            .appendingPathComponent("scarecrow-outbox-tests-\(UUID().uuidString)", isDirectory: true)
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        return dir
    }

    func createSampleAudio(at url: URL, byteCount: Int = 1000) throws -> Data {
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

func XCTAssertThrowsErrorAsync<T>(
    _ expression: @autoclosure () async throws -> T,
    file: StaticString = #filePath,
    line: UInt = #line
) async {
    do {
        _ = try await expression()
        XCTFail("Expected expression to throw", file: file, line: line)
    } catch {}
}
