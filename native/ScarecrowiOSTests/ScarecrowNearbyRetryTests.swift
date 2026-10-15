import CloudKit
import CryptoKit
import Foundation
@_spi(Testing) @testable import ScarecrowiOS
@testable import ScarecrowShared
import XCTest

@MainActor
final class ScarecrowNearbyRetryTests: XCTestCase {
    private let sessionID = "00000000-0000-4000-8000-0000000000e3"
    private typealias Cloud = ScarecrowOutboxTests.MockOutboxCloudTransport
    private typealias Sender = ScarecrowOutboxTests.MockNearbySender

    private func root() throws -> URL {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        return url
    }

    private func source(in root: URL) throws -> URL {
        let url = root.appendingPathComponent("capture.wav")
        try Data("synthetic closed recording".utf8).write(to: url)
        return url
    }

    private func library(in root: URL) -> ScarecrowRecordingLibrary {
        ScarecrowRecordingLibrary(libraryDirectory: root.appendingPathComponent("Library"))
    }

    private func outbox(in root: URL, library: ScarecrowRecordingLibrary,
                        cloud: Cloud, sender: (any ScarecrowNearbySending)?,
                        autoPublish: Bool = false) -> ScarecrowOutbox {
        ScarecrowOutbox(outboxDirectory: root.appendingPathComponent("Outbox"), transport: cloud,
                        nearbySender: sender, recordingLibrary: library,
                        deliveryPolicy: .nearbyOnly, autoPublish: autoPublish)
    }

    func testRealAdapterOfflineSaveCleanupRelaunchAndLibraryOnlyRetry() async throws {
        let root = try root()
        defer { try? FileManager.default.removeItem(at: root) }
        let audio = try source(in: root)
        let bytes = try Data(contentsOf: audio)
        let events = ScarecrowEventsAsset(events: [.lifecycle(event: "recording_stopped", timestamp: Date())])
        let cloud = Cloud()
        cloud.customError = .recordNotFound("no iCloud account")
        let firstLibrary = library(in: root)
        let firstOutbox = outbox(in: root, library: firstLibrary, cloud: cloud, sender: nil)
        let uploader = LiveScarecrowiOSUploader(recordingLibrary: firstLibrary, outbox: firstOutbox)
        let enrollment = ScarecrowCaptureEnrollment(directory: root)
        let intent = ScarecrowCaptureEnrollmentIntent(sessionID: sessionID, createdAt: Date(),
            audioURL: audio, stage: .finalized, eventsAsset: events, displayTitle: nil, details: nil,
            audioProvenClosed: true, speechFinalized: true, speechFailure: nil)
        try enrollment.persist(intent)
        let saved = try await enrollment.enroll(intent, uploader: uploader)
        XCTAssertTrue(saved)
        XCTAssertFalse(FileManager.default.fileExists(atPath: audio.path))
        let libraryAudio = try await firstLibrary.validatedAssetURL(for: sessionID)
        XCTAssertEqual(try Data(contentsOf: libraryAudio), bytes)
        let journaled = await firstOutbox.package(for: sessionID)
        let libraryRecord = await firstLibrary.record(for: sessionID)
        XCTAssertEqual(journaled?.eventsSHA256, libraryRecord?.eventsSHA256)
        do {
            _ = try await uploader.retryPersistedUpload(sessionID: sessionID, onProgress: { _ in })
            XCTFail("unpaired save must remain available for retry")
        } catch {}
        XCTAssertEqual(cloud.cloudCallCount, 0)

        // Simulate transport journal loss. The durable phone library is sufficient.
        try FileManager.default.removeItem(at: root.appendingPathComponent("Outbox"))
        let restoredLibrary = library(in: root)
        let sender = Sender()
        let restoredOutbox = outbox(in: root, library: restoredLibrary, cloud: cloud, sender: sender)
        let restored = LiveScarecrowiOSUploader(recordingLibrary: restoredLibrary, outbox: restoredOutbox)
        let result = try await restored.retryPersistedUpload(sessionID: sessionID, onProgress: { _ in })
        XCTAssertEqual(result?.sessionID, sessionID)
        XCTAssertEqual(sender.attempts, 1)
        XCTAssertFalse(restoredOutbox.hasRetainedBytes(for: sessionID))
        let retainedURL = try await restoredLibrary.validatedAssetURL(for: sessionID)
        XCTAssertEqual(try Data(contentsOf: retainedURL), bytes)
        _ = try await restored.retryPersistedUpload(sessionID: sessionID, onProgress: { _ in })
        XCTAssertEqual(sender.attempts, 1, "exact receipt makes duplicate retry idempotent")
        XCTAssertEqual(cloud.cloudCallCount, 0)
    }

    func testNearbyPolicyBlocksCloudOnStartupRetryFallbackReconnectAndFetch() async throws {
        let root = try root()
        defer { try? FileManager.default.removeItem(at: root) }
        let audio = try source(in: root)
        let library = library(in: root)
        try await library.start()
        let cloud = Cloud()
        let sender = Sender(shouldFail: true)
        let outbox = outbox(in: root, library: library, cloud: cloud, sender: sender, autoPublish: true)
        try await outbox.start()
        _ = try await outbox.journalPackage(sessionID: sessionID, createdAt: Date(), audioSourceURL: audio)
        do { _ = try await outbox.publish(sessionID: sessionID); XCTFail("receipt loss must fail") } catch {}
        await outbox.connectivityChanged(isConnected: true)
        _ = try await outbox.fetchAndProcessZoneReceipts()
        _ = try await outbox.relaunch()
        XCTAssertEqual(sender.attempts, 3, "one attempt per explicit trigger, no retry loop")
        XCTAssertEqual(cloud.cloudCallCount, 0)
        XCTAssertTrue(outbox.hasRetainedBytes(for: sessionID))
        let pending = await outbox.package(for: sessionID)
        XCTAssertEqual(pending?.failureDisposition, .retryableIO)
    }

    func testLegacyPublishedPackageRetriesNearbyWithoutRepublishingAfterReceiptLoss() async throws {
        let root = try root()
        defer { try? FileManager.default.removeItem(at: root) }
        let audio = try source(in: root)
        let library = library(in: root)
        try await library.start()
        let cloud = Cloud()
        let legacy = ScarecrowOutbox(outboxDirectory: root.appendingPathComponent("Outbox"),
            transport: cloud, recordingLibrary: library, deliveryPolicy: .legacyCloudFallback, autoPublish: false)
        try await legacy.start()
        let original = try await legacy.journalPackage(sessionID: sessionID, createdAt: Date(), audioSourceURL: audio)
        _ = try await legacy.publish(sessionID: sessionID)
        let callsAfterPublication = cloud.cloudCallCount
        let failing = outbox(in: root, library: library, cloud: cloud, sender: Sender(shouldFail: true))
        try await failing.start()
        do { _ = try await failing.deliver(sessionID: sessionID); XCTFail("lost receipt must fail") } catch {}
        XCTAssertTrue(failing.hasRetainedBytes(for: sessionID))
        let sender = Sender()
        let retried = outbox(in: root, library: library, cloud: cloud, sender: sender)
        try await retried.start()
        let result = try await retried.deliver(sessionID: sessionID)
        XCTAssertEqual(result.manifestDigest, original.manifestDigest)
        XCTAssertEqual(cloud.cloudCallCount, callsAfterPublication)
        XCTAssertFalse(retried.hasRetainedBytes(for: sessionID))
        let savedRecord = await library.record(for: sessionID)
        let record = try XCTUnwrap(savedRecord)
        XCTAssertTrue(record.hasVerifiedMacAsset)
        let asset = try await library.validatedAssetURL(for: sessionID)
        XCTAssertEqual(try Data(contentsOf: asset), try Data(contentsOf: audio))
    }

    func testTerminalContentRejectionIsNotRetriedOrRebuiltFromLibrary() async throws {
        let root = try root()
        defer { try? FileManager.default.removeItem(at: root) }
        let audio = try source(in: root)
        let library = library(in: root)
        let cloud = Cloud()
        let sender = Sender(terminalContentInvalid: true)
        let outbox = outbox(in: root, library: library, cloud: cloud, sender: sender)
        let uploader = LiveScarecrowiOSUploader(recordingLibrary: library, outbox: outbox)
        try await uploader.commitRecordingToLibrary(sessionID: sessionID, createdAt: Date(), audioURL: audio,
            displayTitle: nil, details: nil, isIncomplete: false, eventsAsset: .init(events: [.lifecycle(event: "recording_stopped", timestamp: Date(timeIntervalSince1970: 0))]))
        for _ in 0..<2 {
            do { _ = try await uploader.retryPersistedUpload(sessionID: sessionID, onProgress: { _ in }); XCTFail() } catch {}
        }
        XCTAssertEqual(sender.attempts, 1)
        XCTAssertEqual(cloud.cloudCallCount, 0)
        let savedRecord = await library.record(for: sessionID)
        let record = try XCTUnwrap(savedRecord)
        XCTAssertTrue(record.isQuarantined)
        XCTAssertFalse(ScarecrowRecordingResolver.resolve(record).enabledActions.contains(.retryToMac))
    }

    func testIncompleteLibraryAssetCannotCreateDeliveryPackage() async throws {
        let root = try root()
        defer { try? FileManager.default.removeItem(at: root) }
        let audio = try source(in: root)
        let library = library(in: root)
        let cloud = Cloud()
        let sender = Sender()
        let outbox = outbox(in: root, library: library, cloud: cloud, sender: sender)
        let uploader = LiveScarecrowiOSUploader(recordingLibrary: library, outbox: outbox)
        try await uploader.commitRecordingToLibrary(sessionID: sessionID, createdAt: Date(), audioURL: audio,
            displayTitle: nil, details: nil, isIncomplete: true, eventsAsset: .init(events: []))
        do { _ = try await uploader.retryPersistedUpload(sessionID: sessionID, onProgress: { _ in }); XCTFail() } catch {}
        let package = await outbox.package(for: sessionID)
        XCTAssertNil(package)
        XCTAssertEqual(sender.attempts, 0)
        XCTAssertEqual(cloud.cloudCallCount, 0)
    }
    func testInterruptedStagingCleanupReenrollsFromDurableBytesAndPreservesOtherPaths() async throws {
        let root = try root()
        defer { try? FileManager.default.removeItem(at: root) }
        let audio = try source(in: root)
        let other = root.appendingPathComponent("other.wav")
        let bytes = try Data(contentsOf: audio)
        try bytes.write(to: other)
        let library = library(in: root)
        let cloud = Cloud()
        let outbox = outbox(in: root, library: library, cloud: cloud, sender: nil)
        let uploader = LiveScarecrowiOSUploader(recordingLibrary: library, outbox: outbox)
        let intent = ScarecrowCaptureEnrollmentIntent(sessionID: sessionID, createdAt: Date(),
            audioURL: audio, stage: .finalized, eventsAsset: .init(events: [.lifecycle(event: "recording_stopped", timestamp: Date(timeIntervalSince1970: 0))]), displayTitle: nil,
            details: nil, audioProvenClosed: true, speechFinalized: true, speechFailure: nil)
        let first = ScarecrowCaptureEnrollment(directory: root)
        try first.persist(intent)
        try await uploader.commitRecordingToLibrary(sessionID: sessionID, createdAt: intent.createdAt,
            audioURL: audio, displayTitle: nil, details: nil, isIncomplete: false, eventsAsset: intent.eventsAsset)
        let before = await outbox.package(for: sessionID)
        // Process exits after deleting owned WAV but before removing durable intent.
        try FileManager.default.removeItem(at: audio)
        let restored = ScarecrowCaptureEnrollment(directory: root)
        try restored.restore()
        let pending = try XCTUnwrap(restored.pendingSaves.first)
        let saved = try await restored.enroll(pending, uploader: uploader)
        XCTAssertTrue(saved)
        XCTAssertTrue(restored.pendingSaves.isEmpty)
        XCTAssertEqual(try Data(contentsOf: other), bytes)
        let after = await outbox.package(for: sessionID)
        XCTAssertEqual(after?.manifestDigest, before?.manifestDigest)
        let retained = try await library.validatedAssetURL(for: sessionID)
        XCTAssertEqual(try Data(contentsOf: retained), bytes)
        XCTAssertEqual(cloud.cloudCallCount, 0)
    }

    private actor HoldingSender: ScarecrowNearbySending {
        private var started = false
        private var startWaiter: CheckedContinuation<Void, Never>?
        private var releaseWaiter: CheckedContinuation<Void, Never>?

        func waitUntilStarted() async {
            if started { return }
            await withCheckedContinuation { startWaiter = $0 }
        }

        func release() { releaseWaiter?.resume(); releaseWaiter = nil }

        func send(record: ScarecrowOutboxRecord, packageDirectory: URL,
                  onProgress: @Sendable @escaping (ScarecrowProgress) -> Void) async throws -> ScarecrowNearbyReceiptEnvelope {
            await withCheckedContinuation { continuation in
                releaseWaiter = continuation
                started = true
                startWaiter?.resume()
                startWaiter = nil
            }
            return try await ScarecrowOutboxTests.MockNearbySender().send(
                record: record, packageDirectory: packageDirectory, onProgress: onProgress)
        }
    }

    func testConcurrentRetryAndReconstructionRespectExclusivePackageLease() async throws {
        let root = try root()
        defer { try? FileManager.default.removeItem(at: root) }
        let audio = try source(in: root)
        let library = library(in: root)
        try await library.start()
        let cloud = Cloud()
        let sender = HoldingSender()
        let outbox = outbox(in: root, library: library, cloud: cloud, sender: sender)
        try await outbox.start()
        _ = try await outbox.journalPackage(sessionID: sessionID, createdAt: Date(), audioSourceURL: audio)
        let first = Task { try await outbox.deliver(sessionID: sessionID) }
        await sender.waitUntilStarted()
        do {
            _ = try await outbox.deliver(sessionID: sessionID)
            XCTFail("concurrent delivery must reject")
        } catch {
            XCTAssertEqual(error as? ScarecrowOutboxError, .duplicatePublication(sessionID))
        }
        do {
            try await outbox.restoreLibraryPackageIfMissing(sessionID: sessionID)
            XCTFail("reconstruction must share the lease")
        } catch {
            XCTAssertEqual(error as? ScarecrowOutboxError, .duplicatePublication(sessionID))
        }
        await sender.release()
        _ = try await first.value
        XCTAssertEqual(cloud.cloudCallCount, 0)
    }

    func testNearbyCancellationRetainsBytesWithoutCloudFallback() async throws {
        let root = try root()
        defer { try? FileManager.default.removeItem(at: root) }
        let audio = try source(in: root)
        let library = library(in: root)
        try await library.start()
        let cloud = Cloud()
        let sender = Sender(shouldCancel: true)
        let outbox = outbox(in: root, library: library, cloud: cloud, sender: sender)
        try await outbox.start()
        _ = try await outbox.journalPackage(sessionID: sessionID, createdAt: Date(), audioSourceURL: audio)
        do {
            _ = try await outbox.deliver(sessionID: sessionID)
            XCTFail("cancellation must propagate")
        } catch is CancellationError {} catch { XCTFail("unexpected cancellation error: \(error)") }
        XCTAssertEqual(sender.attempts, 1)
        XCTAssertEqual(cloud.cloudCallCount, 0)
        XCTAssertTrue(outbox.hasRetainedBytes(for: sessionID))
    }

    func testRetryRemainsAvailableUntilExactMacPresenceIsAcknowledged() async throws {
        let root = try root()
        defer { try? FileManager.default.removeItem(at: root) }
        let audio = try source(in: root)
        let library = library(in: root)
        try await library.start()
        _ = try await library.commitLocalRecording(sessionID: sessionID, createdAt: Date(), audioSourceURL: audio)
        for state in [ScarecrowRecordingTransferState.sending, .awaitingReceipt, .needsRetry, .sent] {
            try await library.updateTransfer(sessionID: sessionID, state: state)
            let saved = await library.record(for: sessionID)
            let record = try XCTUnwrap(saved)
            XCTAssertTrue(ScarecrowRecordingResolver.resolve(record).enabledActions.contains(.retryToMac))
        }
        try await library.acknowledgeMacPresence(sessionID: sessionID)
        let acknowledged = await library.record(for: sessionID)
        let record = try XCTUnwrap(acknowledged)
        XCTAssertFalse(ScarecrowRecordingResolver.resolve(record).enabledActions.contains(.retryToMac))
    }

    @MainActor
    private final class HeldRetryUploader: ScarecrowiOSUploadProviding {
        let record: ScarecrowRecordingLibraryRecord
        private(set) var calls = 0
        private var started: CheckedContinuation<Void, Never>?
        private var release: CheckedContinuation<Void, Never>?
        private var onProgress: (@Sendable (ScarecrowProgress) -> Void)?

        init(record: ScarecrowRecordingLibraryRecord) { self.record = record }

        func waitUntilStarted() async {
            if calls > 0 { return }
            await withCheckedContinuation { started = $0 }
        }

        func emitProgress(_ fraction: Double) {
            onProgress?(.init(phase: .savingChunk, message: "Sending recording", fraction: fraction))
        }

        func finish() { release?.resume(); release = nil }

        func recordingLibraryRecords() async throws -> [ScarecrowRecordingLibraryRecord]? { [record] }

        func retryPersistedUpload(sessionID: String,
            onProgress: @Sendable @escaping (ScarecrowProgress) -> Void) async throws -> ScarecrowUploadResult? {
            calls += 1
            guard calls == 1 else { throw ScarecrowOutboxError.duplicatePublication(sessionID) }
            self.onProgress = onProgress
            await withCheckedContinuation { continuation in
                release = continuation
                started?.resume()
                started = nil
            }
            return .init(sessionID: sessionID, manifestDigest: "synthetic",
                chunkRecordName: "chunk", manifestRecordName: "manifest")
        }

        func upload(sessionID: String, createdAt: Date, audioURL: URL, manifestURL: URL,
            byteCount: Int64, audioSHA256: String,
            onProgress: @Sendable @escaping (ScarecrowProgress) -> Void) async throws -> ScarecrowUploadResult {
            throw ScarecrowOutboxError.storage("unused upload path")
        }
    }

    @MainActor
    private struct UnusedAccount: ScarecrowiOSAccountProviding {
        func accountState() async -> ScarecrowiOSAccountState { .unavailable }
    }

    @MainActor
    private struct AuthorizedMicrophone: ScarecrowiOSMicrophoneProviding {
        func currentState() -> ScarecrowiOSMicrophoneState { .authorized }
        func requestAccess() async -> ScarecrowiOSMicrophoneState { .authorized }
    }

    @MainActor
    private struct UnusedRecorderFactory: ScarecrowiOSAudioRecorderProviding {
        func makeRecorder(at url: URL) throws -> any ScarecrowiOSAudioRecording {
            throw ScarecrowOutboxError.storage("unused recorder path")
        }
    }

    func testRetryDuringSameSessionDeliveryPreservesOriginalProgressAndSuccess() async throws {
        let root = try root()
        defer { try? FileManager.default.removeItem(at: root) }
        let audio = try source(in: root)
        let library = library(in: root)
        try await library.start()
        _ = try await library.commitLocalRecording(sessionID: sessionID, createdAt: Date(), audioSourceURL: audio)
        try await library.updateTransfer(sessionID: sessionID, state: .sending)
        let saved = await library.record(for: sessionID)
        let uploader = HeldRetryUploader(record: try XCTUnwrap(saved))
        let model = ScarecrowiOSViewModel(account: UnusedAccount(), microphone: AuthorizedMicrophone(),
            recorderFactory: UnusedRecorderFactory(), uploader: uploader, fileDirectory: root)
        let first = Task { await model.retryUpload(sessionID: sessionID) }
        await uploader.waitUntilStarted()
        uploader.emitProgress(0.2)
        for _ in 0..<100 where model.progress?.fraction != 0.2 { await Task.yield() }
        XCTAssertEqual(model.progress?.fraction, 0.2)
        await model.retryUpload(sessionID: sessionID)
        XCTAssertEqual(uploader.calls, 1)
        XCTAssertEqual(model.deliveryState, .uploading(sessionID: sessionID))
        XCTAssertEqual(model.progress?.fraction, 0.2)
        uploader.emitProgress(0.8)
        for _ in 0..<100 where model.progress?.fraction != 0.8 { await Task.yield() }
        XCTAssertEqual(model.progress?.fraction, 0.8, "original operation must still own progress")
        uploader.finish()
        await first.value
        XCTAssertEqual(model.deliveryState, .success(sessionID: sessionID))
        XCTAssertNil(model.errorMessage)

        // A lease owned outside this model is benign, but must not strand its
        // fresh presentation in uploading and suppress later explicit retries.
        await model.retryUpload(sessionID: sessionID)
        XCTAssertEqual(uploader.calls, 2)
        XCTAssertEqual(model.deliveryState, .idle)
        XCTAssertNil(model.errorMessage)
        XCTAssertNil(model.progress)
        await model.retryUpload(sessionID: sessionID)
        XCTAssertEqual(uploader.calls, 3)
        XCTAssertEqual(model.deliveryState, .idle)
    }

}
