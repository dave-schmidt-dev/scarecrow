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

        init(pairID: String?) {
            self.pairID = pairID
        }

        var records: [ScarecrowOutboxRecord] { lock.withLock { sentRecords } }
        func setSnapshot(_ value: ScarecrowNearbyResultSnapshot?) { lock.withLock { snapshot = value } }
        func setQueryFailure(_ value: Error?) { lock.withLock { queryFailure = value } }

        func destinationPairID() throws -> String? { pairID }

        func send(
            record: ScarecrowOutboxRecord,
            packageDirectory: URL,
            onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
        ) async throws -> ScarecrowNearbyReceiptEnvelope {
            lock.withLock { sentRecords.append(record) }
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
        library: ScarecrowRecordingLibrary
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
        let (outbox, _, _, _) = try await deliveredPackage(root: root, sender: sender)
        let record = await outbox.package(for: sessionID)
        XCTAssertNil(record?.destinationPairID)
        do {
            _ = try await outbox.queryResults(sessionID: sessionID)
            XCTFail("no pair evidence cannot grant results")
        } catch {
            XCTAssertEqual(error as? ScarecrowNearbyResultError, .notFound)
        }
    }
}
