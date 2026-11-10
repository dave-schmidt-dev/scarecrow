import Combine
import CryptoKit
import Foundation
@testable import ScarecrowiOS
@testable import ScarecrowShared
import XCTest

extension ScarecrowOutboxTests {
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
}
