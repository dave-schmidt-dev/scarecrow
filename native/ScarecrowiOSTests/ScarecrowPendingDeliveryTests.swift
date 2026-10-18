import CryptoKit
import Foundation
@_spi(Testing) @testable import ScarecrowiOS
@testable import ScarecrowShared
import XCTest

/// AUDIT-20261018-IOS-DELIVERY: phone-side faults stay retryable, only a Mac
/// rejection is terminal, and pending recordings drain without a manual Retry.
@MainActor
final class ScarecrowPendingDeliveryTests: XCTestCase {
    private let firstID = "00000000-0000-4000-8000-0000000000f1"
    private let secondID = "00000000-0000-4000-8000-0000000000f2"
    private typealias Cloud = ScarecrowOutboxTests.MockOutboxCloudTransport

    /// Sends according to a script, then succeeds with an exact receipt.
    final class ScriptedSender: ScarecrowNearbySending, @unchecked Sendable {
        private let lock = NSLock()
        private var script: [Error]
        private(set) var sentSessionIDs: [String] = []

        init(_ script: [Error] = []) { self.script = script }

        var attempts: Int { lock.withLock { sentSessionIDs.count } }

        func send(
            record: ScarecrowOutboxRecord,
            packageDirectory: URL,
            onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
        ) async throws -> ScarecrowNearbyReceiptEnvelope {
            let failure: Error? = lock.withLock {
                sentSessionIDs.append(record.sessionID)
                return script.isEmpty ? nil : script.removeFirst()
            }
            if let failure { throw failure }
            let receipt = PhoneImportReceipt(
                sessionID: record.sessionID,
                manifestDigest: try XCTUnwrap(record.manifestDigest),
                audioSHA256: record.audioSHA256,
                eventsSHA256: record.eventsSHA256,
                audioByteCount: record.audioByteCount,
                eventsByteCount: record.eventsByteCount,
                importedAt: Date(),
                eventCounts: [:])
            return .init(
                sessionID: record.sessionID,
                receiptDigest: try receipt.receiptDigest(),
                receipt: try receipt.canonicalData())
        }
    }

    /// Model-level fake: library rows plus a scripted persisted retry.
    final class DrainUploader: @unchecked Sendable, ScarecrowiOSUploadProviding {
        var canAttemptAutomaticDelivery = true
        var rows: [ScarecrowRecordingLibraryRecord]
        var failures: [String: Error] = [:]
        private(set) var retried: [String] = []

        init(rows: [ScarecrowRecordingLibraryRecord]) { self.rows = rows }

        func upload(
            sessionID: String, createdAt: Date, audioURL: URL, manifestURL: URL,
            byteCount: Int64, audioSHA256: String,
            onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
        ) async throws -> ScarecrowUploadResult {
            throw ScarecrowNearbyError.terminalContentInvalid("fixture rejected")
        }

        func recordingLibraryRecords() async throws -> [ScarecrowRecordingLibraryRecord]? { rows }

        func retryPersistedUpload(
            sessionID: String,
            onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
        ) async throws -> ScarecrowUploadResult? {
            retried.append(sessionID)
            if let failure = failures[sessionID] {
                if let nearby = failure as? ScarecrowNearbyError, case .terminalContentInvalid = nearby,
                   let index = rows.firstIndex(where: { $0.sessionID == sessionID }) {
                    rows[index].transferState = .needsRetry
                    rows[index].quarantine(.macRejected)
                }
                throw failure
            }
            if let index = rows.firstIndex(where: { $0.sessionID == sessionID }) {
                rows[index].hasVerifiedMacAsset = true
                rows[index].transferState = .sent
            }
            return .init(sessionID: sessionID, manifestDigest: "", chunkRecordName: "",
                         manifestRecordName: "", eventsRecordName: nil)
        }
    }

    final class RecordingBackgroundTasks: ScarecrowBackgroundTasking {
        private(set) var begun: [Int] = []
        private(set) var ended: [Int] = []
        private var expirations: [Int: @MainActor () -> Void] = [:]
        private var next = 0

        func beginTask(named name: String, expirationHandler: @escaping @MainActor () -> Void) -> Int? {
            next += 1
            begun.append(next)
            expirations[next] = expirationHandler
            return next
        }

        func endTask(_ identifier: Int) { ended.append(identifier) }

        func expire(_ identifier: Int) { expirations[identifier]?() }
    }

    // MARK: - Fixtures

    private func makeRoot() throws -> URL {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        return url
    }

    private func audio(in root: URL, named name: String = "capture.wav") throws -> URL {
        let url = root.appendingPathComponent(name)
        try Data("synthetic closed recording \(name)".utf8).write(to: url)
        return url
    }

    private func row(_ sessionID: String, createdAt: TimeInterval,
                     state: ScarecrowRecordingTransferState = .waiting) -> ScarecrowRecordingLibraryRecord {
        .init(sessionID: sessionID, createdAt: Date(timeIntervalSince1970: createdAt),
              audioByteCount: 4, audioSHA256: String(repeating: "a", count: 64),
              hasVerifiedIPhoneAsset: true, transferState: state)
    }

    private func makeModel(
        uploader: any ScarecrowiOSUploadProviding,
        backgroundTasks: (any ScarecrowBackgroundTasking)? = nil,
        root: URL
    ) -> ScarecrowiOSViewModel {
        ScarecrowiOSViewModel(
            account: ScarecrowiOSTests.Account(.available),
            microphone: ScarecrowiOSTests.Microphone(.authorized),
            recorderFactory: ScarecrowiOSTests.RecorderFactory(),
            uploader: uploader,
            backgroundTasks: backgroundTasks,
            fileDirectory: root.appendingPathComponent("Captures", isDirectory: true))
    }

    private func stack(root: URL, sender: ScriptedSender, paired: Bool = true)
        -> (ScarecrowRecordingLibrary, ScarecrowOutbox, LiveScarecrowiOSUploader) {
        let library = ScarecrowRecordingLibrary(libraryDirectory: root.appendingPathComponent("Library"))
        let outbox = ScarecrowOutbox(
            outboxDirectory: root.appendingPathComponent("Outbox"), transport: Cloud(),
            nearbySender: sender, recordingLibrary: library,
            deliveryPolicy: .nearbyOnly, autoPublish: false)
        let uploader = LiveScarecrowiOSUploader(
            recordingLibrary: library, outbox: outbox, hasPairedMac: { paired })
        return (library, outbox, uploader)
    }

    // MARK: - R1: dispositions

    func testOnlyMacRejectionIsTerminal() {
        XCTAssertEqual(ScarecrowNearbyError.terminalContentInvalid("x").failureDisposition, .contentInvalid)
        XCTAssertEqual(ScarecrowNearbyError.integrityMismatch.failureDisposition, .localFault)
        XCTAssertEqual(ScarecrowNearbyError.receiptInvalid("digest mismatch").failureDisposition, .localFault)
        XCTAssertEqual(ScarecrowNearbyError.timeout("handshake").failureDisposition, .retryableIO)
        XCTAssertEqual(ScarecrowOutbox.failureDisposition(
            for: ScarecrowOutboxError.receiptMismatch(expected: "a", actual: "b")), .localFault)
        XCTAssertEqual(ScarecrowOutbox.failureDisposition(
            for: ScarecrowOutboxError.corruptPackage("x")), .localFault)
    }

    func testPhoneSideReceiptFailureStaysRetryableAndNextAttemptDelivers() async throws {
        let root = try makeRoot()
        defer { try? FileManager.default.removeItem(at: root) }
        let sender = ScriptedSender([ScarecrowNearbyError.receiptInvalid("digest mismatch")])
        let (library, outbox, uploader) = stack(root: root, sender: sender)
        try await uploader.commitRecordingToLibrary(
            sessionID: firstID, createdAt: Date(), audioURL: try audio(in: root),
            displayTitle: nil, details: nil, isIncomplete: false, eventsAsset: nil)

        do {
            _ = try await uploader.retryPersistedUpload(sessionID: firstID, onProgress: { _ in })
            XCTFail("the scripted receipt failure must surface")
        } catch {
            XCTAssertEqual(error as? ScarecrowNearbyError, .receiptInvalid("digest mismatch"))
        }
        let package = await outbox.package(for: firstID)
        XCTAssertEqual(package?.failureDisposition, .localFault)
        let loadedFailed = await library.record(for: firstID)
        let failed = try XCTUnwrap(loadedFailed)
        XCTAssertFalse(failed.isQuarantined, "a phone-side check must not quarantine")
        let actions = ScarecrowRecordingResolver.resolve(failed).enabledActions
        XCTAssertTrue(actions.contains(.retryToMac))
        XCTAssertEqual(ScarecrowRecordingResolver.resolve(failed).transferBadge, .needsRetry)

        _ = try await uploader.retryPersistedUpload(sessionID: firstID, onProgress: { _ in })
        XCTAssertEqual(sender.attempts, 2)
        let delivered = await library.record(for: firstID)
        XCTAssertEqual(delivered?.hasVerifiedMacAsset, true)
    }

    func testLocalFaultRetryRestagesCorruptStagingFromLibrary() async throws {
        let root = try makeRoot()
        defer { try? FileManager.default.removeItem(at: root) }
        let sender = ScriptedSender()
        let (library, outbox, uploader) = stack(root: root, sender: sender)
        try await uploader.commitRecordingToLibrary(
            sessionID: firstID, createdAt: Date(), audioURL: try audio(in: root),
            displayTitle: nil, details: nil, isIncomplete: false, eventsAsset: nil)
        let staged = root.appendingPathComponent("Outbox/\(firstID)/audio.wav")
        try Data("bit rot".utf8).write(to: staged)

        do {
            _ = try await outbox.deliver(sessionID: firstID)
            XCTFail("corrupt staging must fail verification")
        } catch {}
        let failedPackage = await outbox.package(for: firstID)
        XCTAssertEqual(failedPackage?.failureDisposition, .localFault)
        XCTAssertEqual(sender.attempts, 0)

        _ = try await uploader.retryPersistedUpload(sessionID: firstID, onProgress: { _ in })
        XCTAssertEqual(sender.attempts, 1, "retry restages from the library copy and sends")
        let delivered = await library.record(for: firstID)
        XCTAssertEqual(delivered?.hasVerifiedMacAsset, true)
        let retried = await outbox.package(for: firstID)
        XCTAssertEqual(retried?.retryCount, 1, "restaging keeps the retry count")
    }

    func testMacRejectionIsTerminalButShareAndRenameRemain() async throws {
        let root = try makeRoot()
        defer { try? FileManager.default.removeItem(at: root) }
        let sender = ScriptedSender([ScarecrowNearbyError.terminalContentInvalid("fixture rejected")])
        let (library, _, uploader) = stack(root: root, sender: sender)
        let source = try audio(in: root)
        let bytes = try Data(contentsOf: source)
        try await uploader.commitRecordingToLibrary(
            sessionID: firstID, createdAt: Date(), audioURL: source,
            displayTitle: nil, details: nil, isIncomplete: false, eventsAsset: nil)
        _ = try? await uploader.retryPersistedUpload(sessionID: firstID, onProgress: { _ in })

        let loadedRecord = await library.record(for: firstID)
        let record = try XCTUnwrap(loadedRecord)
        XCTAssertTrue(record.isQuarantined)
        let resolved = ScarecrowRecordingResolver.resolve(record)
        XCTAssertFalse(resolved.enabledActions.contains(.retryToMac))
        XCTAssertFalse(resolved.enabledActions.contains(.sendToMac))
        XCTAssertTrue(resolved.enabledActions.isSuperset(of: [.rename, .editDetails, .shareAudio]))
        XCTAssertEqual(resolved.transferBadge, .cannotSend)

        try await uploader.renameRecording(sessionID: firstID, title: "Vendor call")
        let renamed = await library.record(for: firstID)
        XCTAssertEqual(renamed?.displayTitle, "Vendor call")
        let shareURL = try await uploader.shareableRecordingAssetURL(sessionID: firstID)
        XCTAssertEqual(try Data(contentsOf: shareURL), bytes)
        do {
            _ = try await uploader.recordingAssetURL(sessionID: firstID)
            XCTFail("delivery must still refuse a quarantined row")
        } catch {}
    }

    func testLegacyPhoneSideQuarantineIsReleasedButMacRejectionStays() async throws {
        let root = try makeRoot()
        defer { try? FileManager.default.removeItem(at: root) }
        let libraryDirectory = root.appendingPathComponent("Library")
        let first = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory)
        try await first.start()
        try await first.commitLocalRecording(
            sessionID: firstID, createdAt: Date(), audioSourceURL: try audio(in: root, named: "a.wav"))
        try await first.commitLocalRecording(
            sessionID: secondID, createdAt: Date(), audioSourceURL: try audio(in: root, named: "b.wav"))
        try await first.markTerminalDeliveryFailure(
            sessionID: firstID, error: ScarecrowNearbyError.receiptInvalid("digest mismatch").localizedDescription)
        try await first.markTerminalDeliveryFailure(
            sessionID: secondID, error: ScarecrowNearbyError.terminalContentInvalid("bad").localizedDescription)
        try writeAsEarlierBuild(libraryDirectory: libraryDirectory)

        let relaunched = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory)
        try await relaunched.start()
        let released = await relaunched.record(for: firstID)
        let rejected = await relaunched.record(for: secondID)
        XCTAssertEqual(released?.isQuarantined, false)
        XCTAssertEqual(rejected?.isQuarantined, true)
    }

    /// Earlier builds persisted no quarantine reason.
    private func writeAsEarlierBuild(libraryDirectory: URL) throws {
        let journal = libraryDirectory.appendingPathComponent("recording_library.json")
        let rows = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(contentsOf: journal)) as? [[String: Any]])
        let legacy = rows.map { row in row.filter { $0.key != "quarantineReason" } }
        try JSONSerialization.data(withJSONObject: legacy).write(to: journal, options: .atomic)
    }

    func testReloadedOutboxDispositionKeepsOnlyMacRejectionsTerminal() {
        func record(_ disposition: ScarecrowTransferFailureDisposition?, _ error: String?) -> ScarecrowOutboxRecord {
            .init(sessionID: firstID, createdAt: Date(), audioByteCount: 1,
                  audioSHA256: String(repeating: "a", count: 64), state: .failed,
                  lastError: error, failureDisposition: disposition)
        }
        let mac = ScarecrowNearbyError.terminalContentInvalid("bad").localizedDescription
        let phone = ScarecrowNearbyError.integrityMismatch.localizedDescription
        XCTAssertEqual(ScarecrowOutbox.reloadedDisposition(of: record(.contentInvalid, mac)), .contentInvalid)
        XCTAssertEqual(ScarecrowOutbox.reloadedDisposition(of: record(.contentInvalid, phone)), .localFault)
        XCTAssertEqual(ScarecrowOutbox.reloadedDisposition(of: record(.retryableIO, nil)), .retryableIO)
        XCTAssertNil(ScarecrowOutbox.reloadedDisposition(of: record(nil, nil)))
    }

    func testMacRejectionOnRetryHidesTryAgain() async throws {
        let root = try makeRoot()
        defer { try? FileManager.default.removeItem(at: root) }
        let uploader = DrainUploader(rows: [
            row(firstID, createdAt: 1, state: .needsRetry), row(secondID, createdAt: 2, state: .needsRetry),
        ])
        uploader.failures[firstID] = ScarecrowNearbyError.terminalContentInvalid("fixture rejected")
        uploader.failures[secondID] = ScarecrowNearbyError.timeout("connection handshake")
        let model = makeModel(uploader: uploader, root: root)
        await model.retryUpload(sessionID: firstID)
        XCTAssertNotNil(model.errorMessage)
        XCTAssertFalse(model.canRetry, "a Mac rejection must not offer Try again")

        await model.retryUpload(sessionID: secondID)
        XCTAssertTrue(model.canRetry, "a transport failure stays retryable")
    }

    func testNotRetryableRowShowsReasonInsteadOfSilentlyReturning() async throws {
        let root = try makeRoot()
        defer { try? FileManager.default.removeItem(at: root) }
        var quarantined = row(firstID, createdAt: 1, state: .needsRetry)
        quarantined.isQuarantined = true
        let uploader = DrainUploader(rows: [quarantined])
        let model = makeModel(uploader: uploader, root: root)
        await model.retryUpload(sessionID: firstID)
        XCTAssertEqual(model.errorMessage, ScarecrowiOSViewModel.notRetryableMessage)
        XCTAssertFalse(model.canRetry)
        XCTAssertTrue(uploader.retried.isEmpty)
    }

    // MARK: - R2: automatic and bulk redelivery

    /// Acceptance: a pending recording reaches the Mac at launch with no Retry.
    func testLaunchDeliversPendingRecordingWithoutManualRetry() async throws {
        let root = try makeRoot()
        defer { try? FileManager.default.removeItem(at: root) }
        let sender = ScriptedSender()
        let (library, _, uploader) = stack(root: root, sender: sender)
        try await library.start()
        try await library.commitLocalRecording(
            sessionID: firstID, createdAt: Date(), audioSourceURL: try audio(in: root))
        let tasks = RecordingBackgroundTasks()
        let model = makeModel(uploader: uploader, backgroundTasks: tasks, root: root)

        await model.refreshPreflight()
        await model.waitForScheduledPendingDelivery()

        XCTAssertEqual(sender.attempts, 1)
        let delivered = await library.record(for: firstID)
        XCTAssertEqual(delivered?.hasVerifiedMacAsset, true)
        XCTAssertEqual(model.recordings.first?.location, .both)
        XCTAssertEqual(model.pendingDeliveryCount, 0)
        XCTAssertEqual(tasks.begun, [1])
        XCTAssertEqual(tasks.ended, [1], "the background task ends exactly once")
        XCTAssertNil(model.errorMessage)
    }

    func testUnpairedInstallSkipsAutomaticDelivery() async throws {
        let root = try makeRoot()
        defer { try? FileManager.default.removeItem(at: root) }
        let uploader = DrainUploader(rows: [row(firstID, createdAt: 1)])
        uploader.canAttemptAutomaticDelivery = false
        let model = makeModel(uploader: uploader, root: root)
        model.schedulePendingDelivery()
        await model.waitForScheduledPendingDelivery()
        XCTAssertTrue(uploader.retried.isEmpty)

        await model.retryAllPending()
        XCTAssertEqual(uploader.retried, [firstID], "Retry all is user-initiated and still attempts")
    }

    func testDrainIsSequentialOldestFirstAndQuietWhenMacIsAway() async throws {
        let root = try makeRoot()
        defer { try? FileManager.default.removeItem(at: root) }
        let uploader = DrainUploader(rows: [row(secondID, createdAt: 2), row(firstID, createdAt: 1)])
        uploader.failures[firstID] = ScarecrowNearbyError.timeout("connection handshake")
        let model = makeModel(uploader: uploader, root: root)
        await model.refreshRecordings()
        XCTAssertEqual(model.pendingDeliveryCount, 2)

        model.schedulePendingDelivery()
        model.schedulePendingDelivery()
        await model.waitForScheduledPendingDelivery()

        XCTAssertEqual(uploader.retried, [firstID], "a transport failure stops the drain; one run only")
        XCTAssertNil(model.errorMessage, "an unprompted drain never shows a failure card")
        XCTAssertFalse(model.canRetry)
        XCTAssertEqual(model.deliveryState, .idle)
        XCTAssertFalse(model.isDeliveringPending)
    }

    func testRetryAllContinuesPastPerRecordingFaultAndReportsIt() async throws {
        let root = try makeRoot()
        defer { try? FileManager.default.removeItem(at: root) }
        let uploader = DrainUploader(rows: [row(firstID, createdAt: 1), row(secondID, createdAt: 2)])
        uploader.failures[firstID] = ScarecrowNearbyError.receiptInvalid("digest mismatch")
        let model = makeModel(uploader: uploader, root: root)

        await model.retryAllPending()

        XCTAssertEqual(uploader.retried, [firstID, secondID])
        XCTAssertNotNil(model.errorMessage)
        XCTAssertTrue(model.canRetry, "a local fault stays retryable")
        XCTAssertEqual(model.pendingDeliveryCount, 1)
    }

    /// A Mac rejection of the oldest row must not block the rows behind it,
    /// and must retire the Try again an earlier failure card offered.
    func testAutomaticRejectionRetiresStaleTryAgainAndHealthyRowStillSends() async throws {
        let root = try makeRoot()
        defer { try? FileManager.default.removeItem(at: root) }
        let uploader = DrainUploader(rows: [
            row(firstID, createdAt: 1, state: .needsRetry), row(secondID, createdAt: 2),
        ])
        uploader.failures[firstID] = ScarecrowNearbyError.timeout("connection handshake")
        let model = makeModel(uploader: uploader, root: root)
        await model.retryUpload(sessionID: firstID)
        XCTAssertTrue(model.canRetry)

        uploader.failures[firstID] = ScarecrowNearbyError.terminalContentInvalid("poisoned events")
        model.schedulePendingDelivery()
        await model.waitForScheduledPendingDelivery()

        XCTAssertEqual(uploader.retried, [firstID, firstID, secondID], "the healthy row still sends")
        XCTAssertFalse(model.canRetry, "the stale Try again is retired")
        XCTAssertEqual(
            model.deliveryState,
            .failure(sessionID: firstID, message: ScarecrowiOSViewModel.notRetryableMessage))
        await model.retryUpload()
        XCTAssertEqual(uploader.retried.count, 3, "Try again cannot resend a rejected row")
        XCTAssertEqual(model.pendingDeliveryCount, 0)
    }

    // MARK: - R2: background task

    func testBackgroundTaskEndsOnceOnFailure() async throws {
        let tasks = RecordingBackgroundTasks()
        do {
            _ = try await tasks.runDelivery(named: "test") { () async throws -> Int in
                throw ScarecrowNearbyError.timeout("handshake")
            }
            XCTFail("failure must propagate")
        } catch {}
        XCTAssertEqual(tasks.ended, [1])
    }

    func testDrainStopRules() {
        XCTAssertTrue(ScarecrowPendingDelivery.stopsDrain(after: ScarecrowNearbyError.timeout("handshake")))
        XCTAssertTrue(ScarecrowPendingDelivery.stopsDrain(after: CancellationError()))
        XCTAssertFalse(ScarecrowPendingDelivery.stopsDrain(after: ScarecrowNearbyError.receiptInvalid("x")))
        XCTAssertFalse(ScarecrowPendingDelivery.stopsDrain(after: ScarecrowNearbyError.terminalContentInvalid("x")))
        XCTAssertFalse(ScarecrowPendingDelivery.stopsDrain(
            after: ScarecrowRecordingLibraryError.assetUnavailable(firstID)))
    }
}
