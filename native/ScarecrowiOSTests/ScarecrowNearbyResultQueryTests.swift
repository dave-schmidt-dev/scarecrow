import CryptoKit
import Foundation
@_spi(Testing) @testable import ScarecrowiOS
@testable import ScarecrowShared
import XCTest

@MainActor
final class ScarecrowNearbyResultQueryTests: XCTestCase {
    private let sessionID = "00000000-0000-4000-8000-0000000000e2"
    private let pairA = "11111111-1111-4111-8111-111111111111"
    private let pairB = "22222222-2222-4222-8222-222222222222"

    private final class ResultSender: ScarecrowNearbySending, ScarecrowNearbyResultQuerying, @unchecked Sendable {
        let pairID: String?
        private let lock = NSLock()
        private var sentRecords: [ScarecrowOutboxRecord] = []
        private var snapshot: ScarecrowNearbyResultSnapshot?
        private var queryFailure: Error?
        private var sendFailure: Error?
        private var destinationPairReadSequence: [String?] = []
        private var destinationPairReadIndex = 0

        init(pairID: String?) {
            self.pairID = pairID
        }

        var records: [ScarecrowOutboxRecord] { lock.withLock { sentRecords } }
        func setSnapshot(_ value: ScarecrowNearbyResultSnapshot?) { lock.withLock { snapshot = value } }
        func setQueryFailure(_ value: Error?) { lock.withLock { queryFailure = value } }
        func setSendFailure(_ value: Error?) { lock.withLock { sendFailure = value } }
        func setDestinationPairReadSequence(_ value: [String?]) {
            lock.withLock {
                destinationPairReadSequence = value
                destinationPairReadIndex = 0
            }
        }

        func destinationPairID() throws -> String? {
            lock.withLock {
                guard destinationPairReadIndex < destinationPairReadSequence.count else { return pairID }
                defer { destinationPairReadIndex += 1 }
                return destinationPairReadSequence[destinationPairReadIndex]
            }
        }

        func send(
            record: ScarecrowOutboxRecord,
            packageDirectory: URL,
            onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
        ) async throws -> ScarecrowNearbyReceiptEnvelope {
            let failure = lock.withLock { () -> Error? in
                sentRecords.append(record)
                return sendFailure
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

        func queryResult(
            source: ScarecrowNearbyResultSource,
            onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
        ) async throws -> ScarecrowNearbyResultSnapshot {
            if let queryFailure { throw queryFailure }
            guard let snapshot else {
                throw ScarecrowNearbyResultError.notFound
            }
            return snapshot
        }
    }

    private func root() throws -> URL {
        let url = FileManager.default.temporaryDirectory
            .appendingPathComponent("nearby-results-query-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        return url
    }

    private func makeOutbox(
        root: URL,
        sender: any ScarecrowNearbySending,
        library: ScarecrowRecordingLibrary?
    ) -> ScarecrowOutbox {
        ScarecrowOutbox(
            outboxDirectory: root.appendingPathComponent("Outbox"),
            nearbySender: sender,
            recordingLibrary: library,
            autoPublish: false)
    }

    private func snapshot(
        revision: Int,
        summary: String?,
        labels: [(String, ScarecrowNearbyResultSpeaker)],
        manifestDigest: String
    ) throws -> ScarecrowNearbyResultSnapshot {
        let source = try ScarecrowNearbyResultSource(
            pairID: pairA,
            sessionID: sessionID,
            manifestDigest: manifestDigest)
        let content = try ScarecrowNearbyResultContent(
            source: source,
            summary: summary.map {
                ScarecrowNearbyResultSummary(text: $0, currency: .current)
            },
            labels: try labels.map { try ScarecrowNearbyResultLabel(entryID: $0.0, speaker: $0.1) })
        return .init(
            revision: revision,
            contentDigest: try content.contentDigest(),
            content: content)
    }

    private func deliveredPackage(
        root: URL,
        sender: ResultSender
    ) async throws -> (ScarecrowOutbox, ScarecrowRecordingLibrary, URL, Data) {
        let audio = root.appendingPathComponent("capture.wav")
        let original = Data("synthetic closed recording".utf8)
        try original.write(to: audio)
        let library = ScarecrowRecordingLibrary(libraryDirectory: root.appendingPathComponent("Library"))
        let outbox = makeOutbox(root: root, sender: sender, library: library)
        let record = try await outbox.journalPackage(
            sessionID: sessionID, createdAt: Date(), audioSourceURL: audio)
        XCTAssertNil(record.destinationPairID, "binding is written at the first upload attempt")
        _ = try await outbox.deliver(sessionID: sessionID)
        let libraryAudio = try await library.validatedAssetURL(for: sessionID)
        XCTAssertEqual(try Data(contentsOf: libraryAudio), original)
        return (outbox, library, libraryAudio, original)
    }

    func testOriginalPairIsDurableBeforeTheFirstUploadByteAndSurvivesCleanup() async throws {
        let root = try root()
        defer { try? FileManager.default.removeItem(at: root) }
        let sender = ResultSender(pairID: pairA)
        _ = try await deliveredPackage(root: root, sender: sender)

        XCTAssertEqual(sender.records.count, 1)
        XCTAssertEqual(sender.records[0].destinationPairID, pairA)
        let journal = try Data(contentsOf: root.appendingPathComponent("Outbox/outbox_journal.json"))
        let text = try XCTUnwrap(String(data: journal, encoding: .utf8))
        XCTAssertTrue(text.contains("\"destination_pair_id\":\"\(pairA)\""))

        let library = ScarecrowRecordingLibrary(
            libraryDirectory: root.appendingPathComponent("Library"))
        try await library.start()
        let relaunched = makeOutbox(root: root, sender: ResultSender(pairID: pairA), library: library)
        _ = try await relaunched.relaunch()
        let restored = await relaunched.package(for: sessionID)
        XCTAssertEqual(restored?.state, .acknowledged)
        XCTAssertEqual(restored?.destinationPairID, pairA,
                       "acknowledgement cleanup must retain the original owner")
    }

    func testPairSelectionChangeDuringVerificationDoesNotClaimOrAttemptUpload() async throws {
        let root = try root()
        defer { try? FileManager.default.removeItem(at: root) }
        let audio = root.appendingPathComponent("capture.wav")
        try Data("synthetic closed recording".utf8).write(to: audio)
        let sender = ResultSender(pairID: pairA)
        let outbox = makeOutbox(root: root, sender: sender, library: nil)
        try await outbox.start()
        _ = try await outbox.journalPackage(
            sessionID: sessionID, createdAt: Date(), audioSourceURL: audio)

        sender.setDestinationPairReadSequence([pairA, pairB])
        do {
            _ = try await outbox.deliver(sessionID: sessionID)
            XCTFail("the selected Mac changed while staged audio was verified")
        } catch {
            XCTAssertEqual(error as? ScarecrowOutboxError, .destinationPairChanged)
        }
        XCTAssertTrue(sender.records.isEmpty, "the changing selection receives zero sends")
        let unchanged = await outbox.package(for: sessionID)
        XCTAssertNil(unchanged?.destinationPairID)
        XCTAssertEqual(unchanged?.deliveryAttempted, false)
        XCTAssertEqual(unchanged?.retryCount, 0)

        sender.setDestinationPairReadSequence([])
        _ = try await outbox.deliver(sessionID: sessionID)
        XCTAssertEqual(sender.records.count, 1)
        XCTAssertEqual(sender.records.first?.destinationPairID, pairA)
        XCTAssertEqual(sender.records.first?.deliveryAttempted, true)
    }

    func testLostReceiptFollowedByRepairCannotClaimEarlierPairResults() async throws {
        let root = try root()
        defer { try? FileManager.default.removeItem(at: root) }
        let (originalOutbox, _, _, _) = try await deliveredPackage(
            root: root, sender: ResultSender(pairID: pairA))
        let originalPackage = await originalOutbox.package(for: sessionID)
        let manifestDigest = try XCTUnwrap(originalPackage?.manifestDigest)

        let library = ScarecrowRecordingLibrary(
            libraryDirectory: root.appendingPathComponent("Library"))
        try await library.start()
        let newSender = ResultSender(pairID: pairB)
        newSender.setSnapshot(try snapshot(
            revision: 3,
            summary: "Mac summary",
            labels: [],
            manifestDigest: manifestDigest))
        let repaired = makeOutbox(root: root, sender: newSender, library: library)
        _ = try await repaired.relaunch()
        do {
            _ = try await repaired.queryResults(sessionID: sessionID)
            XCTFail("a re-pair must not claim the original pair's results")
        } catch {
            XCTAssertEqual(error as? ScarecrowNearbyResultError, .notFound)
        }
        let repairedResult = try await repaired.storedResults(sessionID: sessionID)
        XCTAssertNil(repairedResult)
    }

    func testRetryRestageAndRelaunchNeverRetargetEarlierPair() async throws {
        let root = try root()
        defer { try? FileManager.default.removeItem(at: root) }
        let library = ScarecrowRecordingLibrary(
            libraryDirectory: root.appendingPathComponent("Library"))
        try await library.start()
        let senderA = ResultSender(pairID: pairA)
        senderA.setSendFailure(ScarecrowNearbyError.timeout("receipt receive"))
        let first = makeOutbox(root: root, sender: senderA, library: library)
        try await first.start()
        let audio = root.appendingPathComponent("capture.wav")
        try Data("synthetic closed recording".utf8).write(to: audio)
        let record = try await first.journalPackage(
            sessionID: sessionID, createdAt: Date(), audioSourceURL: audio)
        XCTAssertNil(record.destinationPairID)
        XCTAssertEqual(record.deliveryAttempted, false)
        do {
            _ = try await first.deliver(sessionID: sessionID)
            XCTFail("the first receipt is intentionally lost")
        } catch is ScarecrowNearbyError {}
        XCTAssertEqual(senderA.records.first?.destinationPairID, pairA)
        XCTAssertEqual(senderA.records.first?.deliveryAttempted, true)

        let stagedAudio = root.appendingPathComponent("Outbox")
            .appendingPathComponent(sessionID).appendingPathComponent("audio.wav")
        try Data("corrupt staging".utf8).write(to: stagedAudio, options: .atomic)
        do {
            _ = try await first.deliver(sessionID: sessionID)
            XCTFail("corrupt staging must be rejected before the sender")
        } catch let error as ScarecrowOutboxError {
            guard case .corruptPackage = error else { return XCTFail("unexpected error: \(error)") }
        }
        let localFault = await first.package(for: sessionID)
        XCTAssertEqual(localFault?.failureDisposition, .localFault)

        let senderB = ResultSender(pairID: pairB)
        let relaunched = makeOutbox(root: root, sender: senderB, library: library)
        try await relaunched.start()
        let uploader = LiveScarecrowiOSUploader(
            recordingLibrary: library, outbox: relaunched, hasPairedMac: { true })
        do {
            _ = try await uploader.retryPersistedUpload(sessionID: sessionID, onProgress: { _ in })
            XCTFail("a restaged recording must remain tied to its original pair")
        } catch {
            XCTAssertEqual(error as? ScarecrowOutboxError, .destinationPairChanged)
        }
        XCTAssertTrue(senderB.records.isEmpty, "the replacement pair receives zero bytes")
        let restored = await relaunched.package(for: sessionID)
        XCTAssertEqual(restored?.destinationPairID, pairA)
        XCTAssertEqual(restored?.deliveryAttempted, true)
        XCTAssertEqual(restored?.retryCount, localFault?.retryCount)
        let pending = await relaunched.pendingPackages()
        let localOnly = await relaunched.localOnlyReasons()
        XCTAssertTrue(pending.isEmpty)
        XCTAssertTrue(localOnly[sessionID]?.contains("Share Audio") == true)
        let libraryRow = await library.record(for: sessionID)
        let libraryRecord = try XCTUnwrap(libraryRow)
        let item = ScarecrowRecordingCatalogItem(
            record: libraryRecord, localOnlyReason: localOnly[sessionID])
        XCTAssertTrue(item.enabledActions.contains(.shareAudio))
        XCTAssertFalse(item.enabledActions.contains(.retryToMac))
        XCTAssertEqual(item.transferBadge, .cannotSend)

        try FileManager.default.removeItem(at: stagedAudio.deletingLastPathComponent())
        let restartedSenderB = ResultSender(pairID: pairB)
        let restartedOnB = makeOutbox(root: root, sender: restartedSenderB, library: library)
        try await restartedOnB.start()
        let restaged = await restartedOnB.package(for: sessionID)
        XCTAssertEqual(restaged?.destinationPairID, pairA)
        XCTAssertEqual(restaged?.deliveryAttempted, true)
        XCTAssertEqual(restaged?.retryCount, localFault?.retryCount)
        let restartedUploader = LiveScarecrowiOSUploader(
            recordingLibrary: library, outbox: restartedOnB, hasPairedMac: { true })
        do {
            _ = try await restartedUploader.retryPersistedUpload(
                sessionID: sessionID, onProgress: { _ in })
            XCTFail("a missing staging directory must not change the saved Mac owner")
        } catch {
            XCTAssertEqual(error as? ScarecrowOutboxError, .destinationPairChanged)
        }
        XCTAssertTrue(restartedSenderB.records.isEmpty, "the replacement pair receives zero bytes")
        let stillBound = await restartedOnB.package(for: sessionID)
        XCTAssertEqual(stillBound?.destinationPairID, pairA)
        XCTAssertEqual(stillBound?.deliveryAttempted, true)
        XCTAssertEqual(stillBound?.retryCount, localFault?.retryCount)
    }

    func testPairOwnershipFailuresAreNotRetryableAndKeepShareAudioAvailable() {
        XCTAssertFalse(ScarecrowiOSViewModel.isRetryable(ScarecrowOutboxError.destinationPairChanged))
        XCTAssertFalse(ScarecrowiOSViewModel.isRetryable(ScarecrowOutboxError.ambiguousLegacyPackage))
        XCTAssertTrue(ScarecrowiOSViewModel.notRetryableMessage.contains("Share Audio"))
    }

    func testLibraryFirstStagingRemainsEligibleForFirstSendAfterRelaunch() async throws {
        let root = try root()
        defer { try? FileManager.default.removeItem(at: root) }
        let library = ScarecrowRecordingLibrary(
            libraryDirectory: root.appendingPathComponent("Library"))
        try await library.start()
        let source = root.appendingPathComponent("capture.wav")
        try Data("synthetic closed recording".utf8).write(to: source)
        let firstOutbox = makeOutbox(root: root, sender: ResultSender(pairID: pairA), library: library)
        let firstUploader = LiveScarecrowiOSUploader(
            recordingLibrary: library, outbox: firstOutbox, hasPairedMac: { true })
        try await firstUploader.commitRecordingToLibrary(
            sessionID: sessionID,
            createdAt: Date(),
            audioURL: source,
            displayTitle: nil,
            details: nil,
            isIncomplete: false,
            eventsAsset: nil)
        let first = await firstOutbox.package(for: sessionID)
        XCTAssertEqual(first?.deliveryAttempted, false)
        XCTAssertNil(first?.destinationPairID)

        let sender = ResultSender(pairID: pairA)
        let relaunched = makeOutbox(root: root, sender: sender, library: library)
        try await relaunched.start()
        let restored = await relaunched.package(for: sessionID)
        XCTAssertEqual(restored?.deliveryAttempted, false)
        XCTAssertNil(restored?.destinationPairID)
        let uploader = LiveScarecrowiOSUploader(
            recordingLibrary: library, outbox: relaunched, hasPairedMac: { true })
        _ = try await uploader.retryPersistedUpload(sessionID: sessionID, onProgress: { _ in })
        XCTAssertEqual(sender.records.first?.destinationPairID, pairA)
        XCTAssertEqual(sender.records.first?.deliveryAttempted, true)
    }

    func testFullOutboxLossAfterAttemptKeepsRecordingLocalOnly() async throws {
        let root = try root()
        defer { try? FileManager.default.removeItem(at: root) }
        let libraryDirectory = root.appendingPathComponent("Library")
        let outboxDirectory = root.appendingPathComponent("Outbox")
        let original = Data("synthetic retained library audio".utf8)
        let source = root.appendingPathComponent("capture.wav")
        try original.write(to: source)

        let firstLibrary = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory)
        let senderA = ResultSender(pairID: pairA)
        senderA.setSendFailure(ScarecrowNearbyError.timeout("receipt receive"))
        let outboxA = makeOutbox(root: root, sender: senderA, library: firstLibrary)
        let uploaderA = LiveScarecrowiOSUploader(
            recordingLibrary: firstLibrary, outbox: outboxA, hasPairedMac: { true })
        try await uploaderA.commitRecordingToLibrary(
            sessionID: sessionID,
            createdAt: Date(),
            audioURL: source,
            displayTitle: nil,
            details: nil,
            isIncomplete: false,
            eventsAsset: nil)
        do {
            _ = try await uploaderA.retryPersistedUpload(sessionID: sessionID, onProgress: { _ in })
            XCTFail("the first Mac intentionally loses its receipt")
        } catch is ScarecrowNearbyError {}
        XCTAssertEqual(senderA.records.first?.destinationPairID, pairA)
        XCTAssertEqual(senderA.records.first?.deliveryAttempted, true)

        try FileManager.default.removeItem(at: outboxDirectory)
        let relaunchedLibrary = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory)
        let senderB = ResultSender(pairID: pairB)
        let relaunchedOutbox = makeOutbox(root: root, sender: senderB, library: relaunchedLibrary)
        let uploaderB = LiveScarecrowiOSUploader(
            recordingLibrary: relaunchedLibrary, outbox: relaunchedOutbox, hasPairedMac: { true })
        try await uploaderB.prepare()
        let reasonsBeforeRetry = await uploaderB.recordingLocalOnlyReasons()
        let libraryBeforeRetryValue = await relaunchedLibrary.record(for: sessionID)
        let libraryBeforeRetry = try XCTUnwrap(libraryBeforeRetryValue)
        let lockedItem = ScarecrowRecordingCatalogItem(
            record: libraryBeforeRetry, localOnlyReason: reasonsBeforeRetry[sessionID])
        XCTAssertTrue(reasonsBeforeRetry[sessionID]?.contains("Share Audio") == true)
        XCTAssertEqual(lockedItem.deliveryStatus, "Local only")
        XCTAssertTrue(lockedItem.enabledActions.contains(.shareAudio))
        XCTAssertFalse(lockedItem.enabledActions.contains(.retryToMac))
        let pendingBeforeRetry = await relaunchedOutbox.pendingPackages()
        XCTAssertTrue(pendingBeforeRetry.isEmpty)
        do {
            _ = try await uploaderB.retryPersistedUpload(sessionID: sessionID, onProgress: { _ in })
            XCTFail("lost outbox ownership must not make the recording eligible for Mac B")
        } catch {
            let ownershipError = error as? ScarecrowOutboxError
            XCTAssertTrue(
                ownershipError == .ambiguousLegacyPackage || ownershipError == .destinationPairChanged,
                "recovery must report missing or mismatched owner evidence")
        }

        XCTAssertTrue(senderB.records.isEmpty, "Mac B receives zero sends")
        let pendingAfterRecovery = await relaunchedOutbox.pendingPackages()
        XCTAssertTrue(pendingAfterRecovery.isEmpty)
        let localOnly = await uploaderB.recordingLocalOnlyReasons()
        XCTAssertTrue(localOnly[sessionID]?.contains("Share Audio") == true)
        let localRecordValue = await relaunchedOutbox.package(for: sessionID)
        XCTAssertNotEqual(localRecordValue?.destinationPairID, pairB)
        if let localRecordValue { XCTAssertEqual(localRecordValue.deliveryAttempted, true) }
        let libraryRecordValue = await relaunchedLibrary.record(for: sessionID)
        let libraryRecord = try XCTUnwrap(libraryRecordValue)
        XCTAssertEqual(libraryRecord.transferState, .needsRetry)
        XCTAssertFalse(libraryRecord.firstSendEligible)
        let item = ScarecrowRecordingCatalogItem(record: libraryRecord, localOnlyReason: localOnly[sessionID])
        XCTAssertEqual(item.deliveryStatus, "Local only")
        XCTAssertTrue(item.enabledActions.contains(.shareAudio))
        XCTAssertFalse(item.enabledActions.contains(.retryToMac))
        let retainedAudio = try await relaunchedLibrary.validatedAssetURL(for: sessionID)
        XCTAssertEqual(try Data(contentsOf: retainedAudio), original)
    }

    func testFreshStagedLibraryRecordingSendsToFirstMacAfterJournalLoss() async throws {
        let root = try root()
        defer { try? FileManager.default.removeItem(at: root) }
        let libraryDirectory = root.appendingPathComponent("Library")
        let outboxDirectory = root.appendingPathComponent("Outbox")
        let original = Data("synthetic unsent library audio".utf8)
        let source = root.appendingPathComponent("capture.wav")
        try original.write(to: source)
        let createdAt = Date(timeIntervalSince1970: 1_700_000_000)
        let events = ScarecrowEventsAsset(events: [
            .note(text: "synthetic event", timestamp: createdAt.addingTimeInterval(1)),
        ])
        let expectedEvents = try events.canonicalJSONLData()

        let firstLibrary = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory)
        let firstSender = ResultSender(pairID: pairA)
        let firstOutbox = makeOutbox(root: root, sender: firstSender, library: firstLibrary)
        let firstUploader = LiveScarecrowiOSUploader(
            recordingLibrary: firstLibrary, outbox: firstOutbox, hasPairedMac: { true })
        try await firstUploader.commitRecordingToLibrary(
            sessionID: sessionID,
            createdAt: createdAt,
            audioURL: source,
            displayTitle: nil,
            details: nil,
            isIncomplete: false,
            eventsAsset: events)
        let stagedValue = await firstOutbox.package(for: sessionID)
        let staged = try XCTUnwrap(stagedValue)
        XCTAssertEqual(staged.deliveryAttempted, false)
        XCTAssertNil(staged.destinationPairID)
        XCTAssertEqual(staged.eventsByteCount, Int64(expectedEvents.count))
        let stagedManifestDigest = try XCTUnwrap(staged.manifestDigest)
        let libraryFirstSend = await firstLibrary.record(for: sessionID)
        XCTAssertEqual(libraryFirstSend?.firstSendEligible, true)
        XCTAssertTrue(firstSender.records.isEmpty)
        try FileManager.default.removeItem(at: outboxDirectory.appendingPathComponent("outbox_journal.json"))
        let stagedDirectory = outboxDirectory.appendingPathComponent(sessionID)
        XCTAssertEqual(try Data(contentsOf: stagedDirectory.appendingPathComponent("audio.wav")), original)
        XCTAssertEqual(try Data(contentsOf: stagedDirectory.appendingPathComponent("iphone_events.jsonl")), expectedEvents)
        // Discovery may find only part of either copy after an interrupted save.
        try Data(original.prefix(4)).write(to: stagedDirectory.appendingPathComponent("audio.wav"))
        try Data(expectedEvents.prefix(4)).write(to: stagedDirectory.appendingPathComponent("iphone_events.jsonl"))

        let relaunchedLibrary = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory)
        let senderA = ResultSender(pairID: pairA)
        let relaunchedOutbox = makeOutbox(root: root, sender: senderA, library: relaunchedLibrary)
        let uploader = LiveScarecrowiOSUploader(
            recordingLibrary: relaunchedLibrary, outbox: relaunchedOutbox, hasPairedMac: { true })
        try await uploader.prepare()
        let recoveredFirstSend = await relaunchedLibrary.record(for: sessionID)
        XCTAssertEqual(recoveredFirstSend?.firstSendEligible, true)
        XCTAssertEqual(try Data(contentsOf: stagedDirectory.appendingPathComponent("audio.wav")), original)
        XCTAssertEqual(try Data(contentsOf: stagedDirectory.appendingPathComponent("iphone_events.jsonl")), expectedEvents)
        let result = try await uploader.retryPersistedUpload(sessionID: sessionID, onProgress: { _ in })

        XCTAssertEqual(senderA.records.count, 1)
        XCTAssertEqual(result?.manifestDigest, stagedManifestDigest)
        XCTAssertEqual(senderA.records.first?.destinationPairID, pairA)
        XCTAssertEqual(senderA.records.first?.deliveryAttempted, true)
        XCTAssertEqual(senderA.records.first?.eventsSHA256, staged.eventsSHA256)
        let deliveredValue = await relaunchedOutbox.package(for: sessionID)
        let delivered = try XCTUnwrap(deliveredValue)
        XCTAssertEqual(delivered.state, .acknowledged)
        let libraryRecordValue = await relaunchedLibrary.record(for: sessionID)
        let libraryRecord = try XCTUnwrap(libraryRecordValue)
        XCTAssertTrue(libraryRecord.hasVerifiedMacAsset)
        let retainedAudio = try await relaunchedLibrary.validatedAssetURL(for: sessionID)
        XCTAssertEqual(try Data(contentsOf: retainedAudio), original)
        let retainedEventsValue = try await relaunchedLibrary.validatedEventSidecarURL(for: sessionID)
        let retainedEvents = try XCTUnwrap(retainedEventsValue)
        XCTAssertEqual(try Data(contentsOf: retainedEvents), expectedEvents)
    }

    func testLegacyLibraryOnlyRecordWithoutFirstSendProofStaysLocalOnly() async throws {
        let root = try root()
        defer { try? FileManager.default.removeItem(at: root) }
        let libraryDirectory = root.appendingPathComponent("Library")
        let assetDirectory = libraryDirectory.appendingPathComponent("Assets", isDirectory: true)
            .appendingPathComponent(sessionID, isDirectory: true)
        try FileManager.default.createDirectory(at: assetDirectory, withIntermediateDirectories: true)
        let original = Data("synthetic legacy library audio".utf8)
        try original.write(to: assetDirectory.appendingPathComponent("audio.wav"))
        let legacyRecord = ScarecrowRecordingLibraryRecord(
            sessionID: sessionID,
            createdAt: Date(timeIntervalSince1970: 1_700_000_000),
            audioByteCount: Int64(original.count),
            audioSHA256: ScarecrowRecordingLibrary.sha256(original),
            hasVerifiedIPhoneAsset: true)
        let encoder = JSONEncoder()
        encoder.dateEncodingStrategy = .iso8601
        let encoded = try encoder.encode([legacyRecord])
        var rows = try XCTUnwrap(JSONSerialization.jsonObject(with: encoded) as? [[String: Any]])
        rows[0].removeValue(forKey: "firstSendEligible")
        try JSONSerialization.data(withJSONObject: rows, options: [.sortedKeys]).write(
            to: libraryDirectory.appendingPathComponent("recording_library.json"))

        let library = ScarecrowRecordingLibrary(libraryDirectory: libraryDirectory)
        let sender = ResultSender(pairID: pairA)
        let outbox = makeOutbox(root: root, sender: sender, library: library)
        let uploader = LiveScarecrowiOSUploader(
            recordingLibrary: library, outbox: outbox, hasPairedMac: { true })
        try await uploader.prepare()
        let localOnly = await uploader.recordingLocalOnlyReasons()
        XCTAssertTrue(localOnly[sessionID]?.contains("Share Audio") == true)
        let loadedValue = await library.record(for: sessionID)
        let loaded = try XCTUnwrap(loadedValue)
        XCTAssertFalse(loaded.firstSendEligible)
        let item = ScarecrowRecordingCatalogItem(record: loaded, localOnlyReason: localOnly[sessionID])
        XCTAssertTrue(item.enabledActions.contains(.shareAudio))
        XCTAssertFalse(item.enabledActions.contains(.sendToMac))
        XCTAssertFalse(item.enabledActions.contains(.retryToMac))

        do {
            _ = try await uploader.retryPersistedUpload(sessionID: sessionID, onProgress: { _ in })
            XCTFail("a legacy library row cannot authorize a first send")
        } catch {
            XCTAssertEqual(error as? ScarecrowOutboxError, .ambiguousLegacyPackage)
        }
        XCTAssertTrue(sender.records.isEmpty)
        let pending = await outbox.pendingPackages()
        XCTAssertTrue(pending.isEmpty)
        let retained = try await library.validatedAssetURL(for: sessionID)
        XCTAssertEqual(try Data(contentsOf: retained), original)
    }

    func testRevisionReconciliationKeepsLastGoodAndPublishesWithdrawals() async throws {
        let root = try root()
        defer { try? FileManager.default.removeItem(at: root) }
        let sender = ResultSender(pairID: pairA)
        let (outbox, library, libraryAudio, original) = try await deliveredPackage(root: root, sender: sender)
        let package = await outbox.package(for: sessionID)
        let manifestDigest = try XCTUnwrap(package?.manifestDigest)

        sender.setSnapshot(try snapshot(
            revision: 3,
            summary: "Mac summary",
            labels: [("line_1", .confirmed(name: "Avery"))],
            manifestDigest: manifestDigest))
        let first = try await outbox.queryResults(sessionID: sessionID)
        XCTAssertEqual(first.revision, 3)
        XCTAssertEqual(first.content.summary?.text, "Mac summary")
        XCTAssertEqual(try Data(contentsOf: libraryAudio), original, "results never replace audio")

        // Equal revision with different content fails closed and keeps the old result.
        sender.setSnapshot(try snapshot(
            revision: 3, summary: "Different", labels: [], manifestDigest: manifestDigest))
        do {
            _ = try await outbox.queryResults(sessionID: sessionID)
            XCTFail("conflicting duplicate revision must fail closed")
        } catch {
            XCTAssertEqual(error as? ScarecrowNearbyResultError, .revisionConflict(3))
        }
        let kept = try await outbox.storedResults(sessionID: sessionID)
        XCTAssertEqual(kept?.revision, 3)
        XCTAssertEqual(kept?.content.summary?.text, "Mac summary")

        // A stale revision is ignored without replacing the last good result.
        sender.setSnapshot(try snapshot(
            revision: 2, summary: "Older", labels: [], manifestDigest: manifestDigest))
        let stale = try await outbox.queryResults(sessionID: sessionID)
        XCTAssertEqual(stale.revision, 3)
        XCTAssertEqual(stale.content.summary?.text, "Mac summary")

        // Newer empty content is the withdrawal signal.
        sender.setSnapshot(try snapshot(
            revision: 4, summary: nil, labels: [], manifestDigest: manifestDigest))
        let withdrawn = try await outbox.queryResults(sessionID: sessionID)
        XCTAssertEqual(withdrawn.revision, 4)
        XCTAssertNil(withdrawn.content.summary)
        XCTAssertTrue(withdrawn.content.labels.isEmpty)

        let relaunched = makeOutbox(root: root, sender: ResultSender(pairID: pairA), library: library)
        _ = try await relaunched.relaunch()
        let restored = try await relaunched.storedResults(sessionID: sessionID)
        XCTAssertEqual(restored?.revision, 4)
        XCTAssertNil(restored?.content.summary)
        XCTAssertEqual(try Data(contentsOf: libraryAudio), original)
    }

    func testDisconnectAndValidationFailureKeepTheLastGoodResult() async throws {
        let root = try root()
        defer { try? FileManager.default.removeItem(at: root) }
        let sender = ResultSender(pairID: pairA)
        let (outbox, _, _, _) = try await deliveredPackage(root: root, sender: sender)
        let package = await outbox.package(for: sessionID)
        let manifestDigest = try XCTUnwrap(package?.manifestDigest)
        sender.setSnapshot(try snapshot(
            revision: 5,
            summary: "Saved summary",
            labels: [("line_9", .recordingLocal(id: "Speaker 9"))],
            manifestDigest: manifestDigest))
        _ = try await outbox.queryResults(sessionID: sessionID)

        sender.setQueryFailure(ScarecrowNearbyResultError.retry)
        do {
            _ = try await outbox.queryResults(sessionID: sessionID)
            XCTFail("a transport failure must surface")
        } catch {
            XCTAssertEqual(error as? ScarecrowNearbyResultError, .retry)
        }
        let kept = try await outbox.storedResults(sessionID: sessionID)
        XCTAssertEqual(kept?.revision, 5)
        XCTAssertEqual(kept?.content.summary?.text, "Saved summary")
        XCTAssertEqual(kept?.content.labels.first?.speaker, .recordingLocal(id: "Speaker 9"))
    }

    func testAnUnpairedPhoneWithoutPairEvidenceHasNoResultOwner() async throws {
        let root = try root()
        defer { try? FileManager.default.removeItem(at: root) }
        let sender = ResultSender(pairID: nil)
        let audio = root.appendingPathComponent("capture.wav")
        try Data("synthetic closed recording".utf8).write(to: audio)
        let outbox = makeOutbox(root: root, sender: sender, library: nil)
        try await outbox.start()
        _ = try await outbox.journalPackage(
            sessionID: sessionID, createdAt: Date(), audioSourceURL: audio)
        do {
            _ = try await outbox.deliver(sessionID: sessionID)
            XCTFail("a sender without pair evidence must not start an upload")
        } catch {
            XCTAssertEqual(error as? ScarecrowOutboxError, .pairingRequired)
        }
        XCTAssertTrue(sender.records.isEmpty, "zero package attempts are made without a pair")
        let record = await outbox.package(for: sessionID)
        XCTAssertNil(record?.destinationPairID)
        XCTAssertEqual(record?.deliveryAttempted, false)

        // A historical acknowledged row without an owner cannot gain result
        // access merely because a sender happens to be present later.
        var legacy = try XCTUnwrap(record)
        legacy.state = .acknowledged
        legacy.manifestDigest = String(repeating: "a", count: 64)
        legacy.deliveryAttempted = nil
        let outboxDirectory = root.appendingPathComponent("Outbox")
        let encoder = JSONEncoder()
        encoder.dateEncodingStrategy = .iso8601
        try encoder.encode([legacy]).write(to: outboxDirectory.appendingPathComponent("outbox_journal.json"))
        let legacyOutbox = makeOutbox(root: root, sender: sender, library: nil)
        try await legacyOutbox.start()
        do {
            _ = try await legacyOutbox.queryResults(sessionID: sessionID)
            XCTFail("no pair evidence cannot grant results")
        } catch {
            XCTAssertEqual(error as? ScarecrowNearbyResultError, .notFound)
        }
    }
}
