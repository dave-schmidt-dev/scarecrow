import Foundation
@testable import ScarecrowiOS
@testable import ScarecrowShared
import XCTest

extension ScarecrowOutboxTests {
    private final class FaultingSender: ScarecrowNearbySending, @unchecked Sendable {
        private let lock = NSLock()
        private let rejectionFault: JournalWriteFault?
        private var selectedPairID: String?
        private var nextPairReadError: ScarecrowNearbyError?
        private var sendFailures: [ScarecrowNearbyError]
        private var sendCount = 0

        init(pairID: String, sendFailures: [ScarecrowNearbyError] = [], rejectionFault: JournalWriteFault? = nil) {
            selectedPairID = pairID
            self.sendFailures = sendFailures
            self.rejectionFault = rejectionFault
        }

        var attempts: Int { lock.withLock { sendCount } }

        func setPairID(_ pairID: String) {
            lock.withLock { selectedPairID = pairID }
        }

        func failNextPairRead(with error: ScarecrowNearbyError = .timeout("pair lookup")) {
            lock.withLock { nextPairReadError = error }
        }

        func destinationPairID() throws -> String? {
            try lock.withLock {
                if let error = nextPairReadError {
                    nextPairReadError = nil
                    throw error
                }
                return selectedPairID
            }
        }

        func send(
            record: ScarecrowOutboxRecord,
            packageDirectory: URL,
            onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
        ) async throws -> ScarecrowNearbyReceiptEnvelope {
            let scriptedFailure = lock.withLock { () -> ScarecrowNearbyError? in
                sendCount += 1
                return sendFailures.isEmpty ? nil : sendFailures.removeFirst()
            }
            if let rejectionFault {
                rejectionFault.arm(file: "outbox_journal.json", point: .beforeReplace)
                throw ScarecrowNearbyError.terminalContentInvalid("synthetic Mac rejection")
            }
            if let scriptedFailure { throw scriptedFailure }
            return try await MockNearbySender().send(
                record: record, packageDirectory: packageDirectory, onProgress: onProgress)
        }
    }

    func testCancellationPreservesTheBoundQueuedPackage() async throws {
        let root = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let source = root.appendingPathComponent("cancelled.wav")
        _ = try createSampleAudio(at: source)
        let sender = MockNearbySender(shouldCancel: true)
        let outbox = ScarecrowOutbox(
            outboxDirectory: root.appendingPathComponent("Outbox"),
            nearbySender: sender,
            autoPublish: false)
        try await outbox.start()
        let sessionID = "00000000-0000-4000-8000-000000000061"
        _ = try await outbox.journalPackage(
            sessionID: sessionID,
            createdAt: Date(timeIntervalSince1970: 100),
            audioSourceURL: source)
        let queuedValue = await outbox.package(for: sessionID)
        let queued = try XCTUnwrap(queuedValue)

        do {
            _ = try await outbox.deliver(sessionID: sessionID)
            XCTFail("sender cancellation must propagate")
        } catch is CancellationError {
        } catch {
            XCTFail("unexpected cancellation error: \(error)")
        }

        let afterCancellation = await outbox.package(for: sessionID)
        XCTAssertEqual(sender.attempts, 1)
        XCTAssertTrue(outbox.hasRetainedBytes(for: sessionID))
        XCTAssertEqual(afterCancellation?.state, .queued)
        XCTAssertEqual(afterCancellation?.destinationPairID, "test-pair")
        XCTAssertEqual(afterCancellation?.deliveryAttempted, true)
        XCTAssertEqual(afterCancellation?.retryCount, queued.retryCount)
        let status = await outbox.status
        XCTAssertEqual(status.state, .idle)
        XCTAssertEqual(status.pendingCount, 1)
    }

    func testJournalFaultDoesNotHideIntegrityOrTransportFailure() async throws {
        let root = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let sessionID = "00000000-0000-4000-8000-000000000067"
        let source = root.appendingPathComponent("recoverable.wav")
        let bytes = try createSampleAudio(at: source)
        let library = ScarecrowRecordingLibrary(libraryDirectory: root.appendingPathComponent("Library"))
        try await library.start()
        let fault = JournalWriteFault()
        let timeout = ScarecrowNearbyError.timeout("second send")
        let sender = FaultingSender(pairID: "test-pair", sendFailures: [.timeout("first send"), timeout])
        let outbox = ScarecrowOutbox(
            outboxDirectory: root.appendingPathComponent("Outbox"),
            nearbySender: sender,
            recordingLibrary: library,
            durability: ScarecrowRecordingDurability(checkpoint: { url, point in
                try fault.inject(at: url, point: point)
            }),
            autoPublish: false)
        try await outbox.start()
        _ = try await outbox.journalPackage(sessionID: sessionID, createdAt: Date(), audioSourceURL: source)
        let staged = root.appendingPathComponent("Outbox/\(sessionID)/audio.wav")
        try Data("damaged".utf8).write(to: staged)
        fault.arm(file: "outbox_journal.json", point: .beforeReplace)
        do {
            _ = try await outbox.deliver(sessionID: sessionID)
            XCTFail("Corrupt staging cannot be delivered")
        } catch let error as ScarecrowOutboxError {
            guard case .corruptPackage = error else {
                return XCTFail("Journal error hid the failed integrity check: \(error)")
            }
            let saved = await library.record(for: sessionID)
            XCTAssertEqual(saved?.transferState, .needsRetry)
            XCTAssertEqual(saved?.lastTransferError, error.localizedDescription)
        }
        let localStatus = await outbox.status
        XCTAssertEqual(localStatus.state, .error)
        XCTAssertEqual(sender.attempts, 0)
        try await outbox.restoreLibraryPackageIfNeeded(sessionID: sessionID)
        XCTAssertEqual(try Data(contentsOf: staged), bytes)

        // Bind the pair first so the next write fault only affects failure reporting.
        await XCTAssertThrowsErrorAsync(try await outbox.deliver(sessionID: sessionID))
        XCTAssertEqual(sender.attempts, 1)
        fault.arm(file: "outbox_journal.json", point: .beforeReplace)
        do {
            _ = try await outbox.deliver(sessionID: sessionID)
            XCTFail("The second timeout should reach the caller")
        } catch let error as ScarecrowNearbyError {
            XCTAssertEqual(error, timeout)
        }
        let saved = await library.record(for: sessionID)
        let status = await outbox.status
        XCTAssertEqual(saved?.transferState, .needsRetry)
        XCTAssertEqual(saved?.lastTransferError, timeout.localizedDescription)
        XCTAssertEqual(status.state, .error)
        XCTAssertEqual(sender.attempts, 2)
        XCTAssertTrue(outbox.hasRetainedBytes(for: sessionID))
        let shareURL = try await library.shareableAssetURL(for: sessionID)
        XCTAssertEqual(try Data(contentsOf: shareURL), bytes)
        _ = try await outbox.deliver(sessionID: sessionID)
        let delivered = await library.record(for: sessionID)
        XCTAssertEqual(delivered?.hasVerifiedMacAsset, true)
    }

    func testMacRejectionSurvivesJournalFaultAndRelaunch() async throws {
        let root = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let sessionID = "00000000-0000-4000-8000-000000000062"
        let source = root.appendingPathComponent("rejected.wav")
        let audioBytes = try createSampleAudio(at: source)
        let libraryDirectory = root.appendingPathComponent("Library", isDirectory: true)
        let library = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory)
        try await library.start()
        _ = try await library.commitLocalRecording(
            sessionID: sessionID,
            createdAt: Date(timeIntervalSince1970: 100),
            audioSourceURL: source,
            eventsAsset: ScarecrowEventsAsset(events: [
                .note(text: "synthetic fixture", timestamp: Date(timeIntervalSince1970: 101)),
            ]))
        let healthyLibraryValue = await library.record(for: sessionID)
        let healthyLibraryRecord = try XCTUnwrap(healthyLibraryValue)
        XCTAssertTrue(healthyLibraryRecord.hasVerifiedIPhoneAsset)
        XCTAssertFalse(healthyLibraryRecord.isQuarantined)

        let fault = JournalWriteFault()
        let sender = FaultingSender(pairID: "test-pair", rejectionFault: fault)
        let outboxDirectory = root.appendingPathComponent("Outbox", isDirectory: true)
        let outbox = ScarecrowOutbox(
            outboxDirectory: outboxDirectory,
            nearbySender: sender,
            recordingLibrary: library,
            durability: ScarecrowRecordingDurability(checkpoint: { url, point in
                try fault.inject(at: url, point: point)
            }),
            autoPublish: false)
        try await outbox.start()
        _ = try await outbox.journalPackage(
            sessionID: sessionID,
            createdAt: Date(timeIntervalSince1970: 100),
            audioSourceURL: source)

        let rejection = ScarecrowNearbyError.terminalContentInvalid("synthetic Mac rejection")
        do {
            _ = try await outbox.deliver(sessionID: sessionID)
            XCTFail("the Mac rejection must remain the reported error")
        } catch let error as ScarecrowNearbyError {
            XCTAssertEqual(error, rejection)
        } catch {
            XCTFail("unexpected delivery error: \(error)")
        }

        XCTAssertEqual(sender.attempts, 1)
        XCTAssertTrue(outbox.hasRetainedBytes(for: sessionID))
        let rejectedRecord = await outbox.package(for: sessionID)
        XCTAssertEqual(rejectedRecord?.state, .failed)
        XCTAssertEqual(rejectedRecord?.failureDisposition, .contentInvalid)
        let pendingAfterRejection = await outbox.pendingPackages()
        XCTAssertFalse(pendingAfterRejection.contains { $0.sessionID == sessionID })
        let shareURL = try await library.shareableAssetURL(for: sessionID)
        XCTAssertEqual(try Data(contentsOf: shareURL), audioBytes)
        let quarantinedValue = await library.record(for: sessionID)
        let quarantined = try XCTUnwrap(quarantinedValue)
        XCTAssertEqual(quarantined.quarantineReason, .macRejected)
        XCTAssertTrue(quarantined.hasVerifiedIPhoneAsset)

        // A second failed flush must not restore an earlier queued row.
        fault.arm(file: "outbox_journal.json", point: .beforeReplace)
        let blocked = try XCTUnwrap(rejectedRecord)
        await XCTAssertThrowsErrorAsync(try await outbox.saveJournal(proposedRecords: [sessionID: blocked]))
        let inProcessResults = try await outbox.publishAllPending()
        XCTAssertTrue(inProcessResults.isEmpty)
        do {
            _ = try await outbox.deliver(sessionID: sessionID)
            XCTFail("a terminal Mac rejection must not resend in-process")
        } catch let error as ScarecrowNearbyError {
            XCTAssertEqual(error.failureDisposition, .contentInvalid)
        }
        XCTAssertEqual(sender.attempts, 1)

        let relaunchedLibrary = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory)
        try await relaunchedLibrary.start()
        let relaunchedSender = MockNearbySender()
        let relaunched = ScarecrowOutbox(
            outboxDirectory: outboxDirectory,
            nearbySender: relaunchedSender,
            recordingLibrary: relaunchedLibrary,
            autoPublish: false)
        try await relaunched.start()
        let restored = await relaunched.package(for: sessionID)
        XCTAssertEqual(restored?.state, .failed)
        XCTAssertEqual(restored?.failureDisposition, .contentInvalid)
        XCTAssertTrue(relaunched.hasRetainedBytes(for: sessionID))
        let pendingAfterRelaunch = await relaunched.pendingPackages()
        XCTAssertFalse(pendingAfterRelaunch.contains { $0.sessionID == sessionID })
        let relaunchResults = try await relaunched.publishAllPending()
        XCTAssertTrue(relaunchResults.isEmpty)
        do {
            _ = try await relaunched.deliver(sessionID: sessionID)
            XCTFail("a terminal Mac rejection must not resend after relaunch")
        } catch let error as ScarecrowNearbyError {
            XCTAssertEqual(error.failureDisposition, .contentInvalid)
        }
        XCTAssertEqual(relaunchedSender.attempts, 0)
        let sharedAfterRelaunch = try await relaunchedLibrary.shareableAssetURL(for: sessionID)
        XCTAssertEqual(try Data(contentsOf: sharedAfterRelaunch), audioBytes)
    }

    func testTransientPairLookupDoesNotMarkBoundFailureLocalOnly() async throws {
        let root = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let source = root.appendingPathComponent("bound-retry.wav")
        _ = try createSampleAudio(at: source)
        let pairA = "pair-a"
        let pairB = "pair-b"
        let sender = FaultingSender(
            pairID: pairA,
            sendFailures: [.timeout("initial send")])
        let outbox = ScarecrowOutbox(
            outboxDirectory: root.appendingPathComponent("Outbox"),
            nearbySender: sender,
            autoPublish: false)
        try await outbox.start()
        let sessionID = "00000000-0000-4000-8000-000000000063"
        _ = try await outbox.journalPackage(
            sessionID: sessionID,
            createdAt: Date(timeIntervalSince1970: 100),
            audioSourceURL: source)

        do {
            _ = try await outbox.deliver(sessionID: sessionID)
            XCTFail("the first scripted send must fail")
        } catch let error as ScarecrowNearbyError {
            XCTAssertEqual(error, .timeout("initial send"))
        } catch {
            XCTFail("unexpected initial send error: \(error)")
        }
        let failedValue = await outbox.package(for: sessionID)
        let failed = try XCTUnwrap(failedValue)
        XCTAssertEqual(failed.state, .failed)
        XCTAssertEqual(failed.destinationPairID, pairA)
        XCTAssertEqual(failed.retryCount, 1)

        sender.failNextPairRead()
        let pendingDuringLookupFailure = await outbox.pendingPackages()
        XCTAssertTrue(pendingDuringLookupFailure.contains { $0.sessionID == sessionID })
        sender.failNextPairRead()
        let localOnlyDuringLookupFailure = await outbox.localOnlyReasons()
        XCTAssertNil(localOnlyDuringLookupFailure[sessionID])

        sender.failNextPairRead()
        do {
            _ = try await outbox.deliver(sessionID: sessionID)
            XCTFail("a failed pair read must stop before sending")
        } catch let error as ScarecrowNearbyError {
            XCTAssertEqual(error, .timeout("pair lookup"))
        } catch {
            XCTFail("unexpected pair lookup error: \(error)")
        }
        XCTAssertEqual(sender.attempts, 1)

        sender.setPairID(pairB)
        do {
            _ = try await outbox.deliver(sessionID: sessionID)
            XCTFail("a confirmed different pair must remain blocked")
        } catch let error as ScarecrowOutboxError {
            XCTAssertEqual(error, .destinationPairChanged)
        } catch {
            XCTFail("unexpected pair mismatch error: \(error)")
        }
        XCTAssertEqual(sender.attempts, 1)

        sender.setPairID(pairA)
        _ = try await outbox.deliver(sessionID: sessionID)
        XCTAssertEqual(sender.attempts, 2)
        let delivered = await outbox.package(for: sessionID)
        XCTAssertEqual(delivered?.destinationPairID, pairA)
        XCTAssertEqual(delivered?.state, .acknowledged)
    }

    func testFirstSendProofWriteFailureRollsBackAndBoundRetryCanProceed() async throws {
        let root = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let fault = JournalWriteFault()
        let library = ScarecrowRecordingLibrary(
            libraryDirectory: root.appendingPathComponent("Library"),
            durability: ScarecrowRecordingDurability(checkpoint: { url, point in
                try fault.inject(at: url, point: point)
            }))
        try await library.start()
        let source = root.appendingPathComponent("first-send-proof.wav")
        _ = try createSampleAudio(at: source)
        let sessionID = "00000000-0000-4000-8000-000000000053"
        let sender = MockNearbySender()
        let outbox = ScarecrowOutbox(
            outboxDirectory: root.appendingPathComponent("Outbox"),
            nearbySender: sender,
            recordingLibrary: library,
            autoPublish: false)
        try await outbox.start()
        _ = try await outbox.journalPackage(
            sessionID: sessionID, createdAt: Date(), audioSourceURL: source)

        fault.arm(file: "recording_library.json", point: .beforeReplace)
        do {
            _ = try await outbox.deliver(sessionID: sessionID)
            XCTFail("a failed first-send proof commit must stop before transport")
        } catch let error as ScarecrowOutboxError {
            XCTAssertEqual(error, .storage("simulated durable write fault"))
        }
        XCTAssertEqual(sender.attempts, 0)
        let libraryAfterFailure = await library.record(for: sessionID)
        XCTAssertEqual(libraryAfterFailure?.firstSendEligible, true)
        let boundAfterFailure = await outbox.package(for: sessionID)
        XCTAssertEqual(boundAfterFailure?.destinationPairID, "test-pair")
        XCTAssertEqual(boundAfterFailure?.deliveryAttempted, true)
        XCTAssertEqual(boundAfterFailure?.retryCount, 0)

        // A saved destination alone cannot bypass the unfinished library write.
        fault.arm(file: "recording_library.json", point: .beforeReplace)
        await XCTAssertThrowsErrorAsync(try await outbox.deliver(sessionID: sessionID))
        XCTAssertEqual(sender.attempts, 0)

        _ = try await outbox.deliver(sessionID: sessionID)
        XCTAssertEqual(sender.attempts, 1)
        let libraryAfterRetry = await library.record(for: sessionID)
        XCTAssertEqual(libraryAfterRetry?.firstSendEligible, false)
        let delivered = await outbox.package(for: sessionID)
        XCTAssertEqual(delivered?.state, .acknowledged)
    }

    func testStartupSkipsUnchangedPendingJournalButPersistsDiscoveryChanges() async throws {
        let root = createTempDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let journalWrites = SafeArray<URL>()
        let durability = ScarecrowRecordingDurability(didPersist: { journalWrites.append($0) })
        let libraryDirectory = root.appendingPathComponent("Library")
        let outboxDirectory = root.appendingPathComponent("Outbox")
        let library = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory)
        try await library.start()
        let offline = ScarecrowSimpleConnectivityProvider(isConnected: false)
        let outbox = ScarecrowOutbox(
            outboxDirectory: outboxDirectory,
            connectivity: offline,
            nearbySender: MockNearbySender(),
            recordingLibrary: library,
            durability: durability,
            autoPublish: false)
        try await outbox.start()
        let source = root.appendingPathComponent("unchanged-pending.wav")
        _ = try createSampleAudio(at: source)
        let sessionID = "00000000-0000-4000-8000-000000000054"
        _ = try await outbox.journalPackage(
            sessionID: sessionID, createdAt: Date(), audioSourceURL: source)
        let writeCountAfterStaging = journalWrites.values.filter {
            $0.lastPathComponent == "outbox_journal.json"
        }.count
        let pendingBefore = await outbox.pendingPackages()
        XCTAssertEqual(pendingBefore.map(\.sessionID), [sessionID])

        let relaunchedLibrary = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory)
        try await relaunchedLibrary.start()
        let relaunched = ScarecrowOutbox(
            outboxDirectory: outboxDirectory,
            connectivity: offline,
            nearbySender: MockNearbySender(),
            recordingLibrary: relaunchedLibrary,
            durability: durability,
            autoPublish: false)
        try await relaunched.start()
        let writeCountAfterUnchangedStart = journalWrites.values.filter {
            $0.lastPathComponent == "outbox_journal.json"
        }.count
        XCTAssertEqual(writeCountAfterUnchangedStart, writeCountAfterStaging)
        let pendingAfter = await relaunched.pendingPackages()
        XCTAssertEqual(pendingAfter.map(\.sessionID), [sessionID])

        try FileManager.default.removeItem(at: outboxDirectory.appendingPathComponent("outbox_journal.json"))
        let beforeDiscoveryRecovery = journalWrites.values.filter {
            $0.lastPathComponent == "outbox_journal.json"
        }.count
        _ = try await relaunched.relaunch()
        let afterDiscoveryRecovery = journalWrites.values.filter {
            $0.lastPathComponent == "outbox_journal.json"
        }.count
        XCTAssertGreaterThan(afterDiscoveryRecovery, beforeDiscoveryRecovery)
        let recovered = await relaunched.package(for: sessionID)
        XCTAssertEqual(recovered?.deliveryAttempted, false)
        XCTAssertEqual(recovered?.destinationPairID, nil)
    }
}
