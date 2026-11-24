import CryptoKit
import Darwin
import Foundation
import XCTest
@_spi(Testing) import ScarecrowShared
@testable import ScarecrowMac

@MainActor
final class ScarecrowNearbyResultDeliveryTests: XCTestCase {
    private let pairID = "11111111-1111-4111-8111-111111111111"
    private let sessionID = "00000000-0000-4000-8000-0000000000e2"
    private let manifestDigest = String(repeating: "a", count: 64)
    private let sourceDigest = String(repeating: "b", count: 64)

    private struct Fixture {
        let root: URL
        let source: ScarecrowNearbyResultSource
        let directory: URL
    }

    private final class FakePages: ScarecrowNearbyResultPageProviding {
        let responses: [ScarecrowNearbyResultPage]

        init(_ responses: [ScarecrowNearbyResultPage]) {
            self.responses = responses
        }

        func page(
            sessionID: String,
            pairID: String,
            manifestDigest: String,
            cursor: Int,
            summaryCursor: Int,
            byteBudget: Int,
            expectedRevision: Int?,
            expectedSourceDigest: String?
        ) async throws -> ScarecrowNearbyResultPage {
            guard cursor >= 0, cursor < responses.count else {
                throw ScarecrowNearbyResultsProviderError.notReady
            }
            let response = responses[cursor]
            if let expectedRevision, response.revision != expectedRevision {
                throw ScarecrowNearbyResultsProviderError.archiveChanged
            }
            if let expectedSourceDigest, response.sourceDigest != expectedSourceDigest {
                throw ScarecrowNearbyResultsProviderError.archiveChanged
            }
            return response
        }
    }

    private func sha256(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }

    private func makeFixture() throws -> Fixture {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent("nearby-delivery-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        let directory = root.appendingPathComponent("2026-01-02_03-04-05_phone", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let audio = Data(repeating: 1, count: 64)
        let events = Data(#"{"type":"transcript","text":"hello","elapsed":1}"#.utf8)
        try audio.write(to: directory.appendingPathComponent("audio.wav"))
        try events.write(to: directory.appendingPathComponent("iphone_events.jsonl"))
        let receipt = PhoneImportReceipt(
            sessionID: sessionID,
            manifestDigest: manifestDigest,
            audioSHA256: sha256(audio),
            eventsSHA256: sha256(events),
            audioByteCount: Int64(audio.count),
            eventsByteCount: Int64(events.count),
            importedAt: Date(timeIntervalSince1970: 0),
            eventCounts: [:])
        let receiptData = try receipt.canonicalData()
        try receiptData.write(to: directory.appendingPathComponent("phone_import.json"))
        let index: [String: Any] = [
            sessionID: [
                "audio_sha256": sha256(audio),
                "audio_bytes": audio.count,
                "directory": directory.lastPathComponent,
                "events_sha256": sha256(events),
                "events_bytes": events.count,
                "manifest_digest": manifestDigest,
            ],
        ]
        try JSONSerialization.data(withJSONObject: index, options: [.sortedKeys])
            .write(to: root.appendingPathComponent(".native-import-index.json"))
        let admission: [String: Any] = [
            "v": 1,
            "pair_id": pairID,
            "session_id": sessionID,
            "manifest_digest": manifestDigest,
            "receipt_sha256": sha256(receiptData),
            "directory": directory.lastPathComponent,
            "intent_id": sessionID,
            "intent_digest": sha256(receiptData),
            "bound_at": "2026-11-24T17:30:00Z",
            "state": "bound",
            "defer_reason": NSNull(),
            "updated_at": 1_795_544_400.0,
        ]
        try JSONSerialization.data(withJSONObject: admission, options: [.sortedKeys])
            .write(to: directory.appendingPathComponent("phone_processing_admission.json"))
        return Fixture(
            root: root,
            source: try ScarecrowNearbyResultSource(
                pairID: pairID, sessionID: sessionID, manifestDigest: manifestDigest),
            directory: directory)
    }

    private func page(
        revision: Int,
        summary: String,
        labelTotal: Int = 0,
        currency: ScarecrowNearbyResultSummaryCurrency = .current,
        next: Int? = nil
    ) -> ScarecrowNearbyResultPage {
        .init(
            revision: revision,
            sourceDigest: sourceDigest,
            extractionDigest: String(repeating: "d", count: 64),
            summaryChunk: summary,
            summaryComplete: true,
            summaryCursor: summary.utf8.count,
            summaryCurrency: currency,
            labels: [],
            labelTotal: labelTotal,
            nextCursor: next)
    }

    private func provider(
        _ fixture: Fixture,
        pages: [ScarecrowNearbyResultPage],
        fence: @escaping @MainActor () -> Bool = { true }
    ) -> ScarecrowNearbyResultsProvider {
        ScarecrowNearbyResultsProvider(
            recordingsDirectory: fixture.root,
            pairID: pairID,
            pages: FakePages(pages),
            fence: fence)
    }

    private func trashLockURL(root: URL, address: String) -> URL {
        root.appendingPathComponent(".trash-intents", isDirectory: true)
            .appendingPathComponent(sha256(Data(address.utf8)) + ".lock")
    }

    func testLabelTotalMismatchAcrossPagesIsRejected() async throws {
        let fixture = try makeFixture()
        defer { try? FileManager.default.removeItem(at: fixture.root) }
        let first = page(revision: 4, summary: "", labelTotal: 2, next: 1)
        let second = page(revision: 4, summary: "", labelTotal: 3)
        do {
            _ = try await provider(fixture, pages: [first, second]).payload(for: fixture.source)
            XCTFail("a paged snapshot with changing label totals must not publish")
        } catch {
            XCTAssertEqual(error as? ScarecrowNearbyResultsProviderError, .archiveChanged)
        }
    }

    func testSummaryCurrencyMismatchAcrossPagesIsRejected() async throws {
        let fixture = try makeFixture()
        defer { try? FileManager.default.removeItem(at: fixture.root) }
        let first = page(revision: 4, summary: "", labelTotal: 0, next: 1)
        let second = page(revision: 4, summary: "", labelTotal: 0, currency: .stale)
        do {
            _ = try await provider(fixture, pages: [first, second]).payload(for: fixture.source)
            XCTFail("summary pages with different currency must not publish")
        } catch {
            XCTAssertEqual(error as? ScarecrowNearbyResultsProviderError, .archiveChanged)
        }
    }

    func testConcurrentDuplicateSnapshotsKeepOneDurableRevision() async throws {
        let fixture = try makeFixture()
        defer { try? FileManager.default.removeItem(at: fixture.root) }
        let results = provider(fixture, pages: [page(revision: 9, summary: "same")])
        async let first = results.payload(for: fixture.source)
        async let second = results.payload(for: fixture.source)
        let (left, right) = try await (first, second)
        XCTAssertEqual(left.header.revision, 1)
        XCTAssertEqual(right.header.revision, 1)
        XCTAssertEqual(left.header.contentDigest, right.header.contentDigest)

        let ledgerURL = fixture.root.appendingPathComponent(".nearby-results/\(sessionID).json")
        let ledger = try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(contentsOf: ledgerURL)) as? [String: Any])
        XCTAssertEqual(ledger["revision"] as? Int, 1)
        XCTAssertEqual(ledger["content_digest"] as? String, left.header.contentDigest)
        let attributes = try FileManager.default.attributesOfItem(atPath: ledgerURL.path)
        XCTAssertEqual((attributes[.posixPermissions] as? NSNumber)?.intValue, 0o600)
    }

    func testLedgerLockContentionReturnsRetryAndPreservesRevision() async throws {
        let fixture = try makeFixture()
        defer { try? FileManager.default.removeItem(at: fixture.root) }
        let results = provider(fixture, pages: [page(revision: 9, summary: "same")])
        let lockURL = fixture.root.appendingPathComponent(".nearby-results/\(sessionID).lock")
        XCTAssertEqual(mkdir(lockURL.deletingLastPathComponent().path, 0o700), 0)
        let lockFD = open(lockURL.path, O_CREAT | O_RDWR | O_NOFOLLOW | O_NONBLOCK, 0o600)
        XCTAssertGreaterThanOrEqual(lockFD, 0)
        defer { _ = close(lockFD) }
        XCTAssertEqual(flock(lockFD, LOCK_EX | LOCK_NB), 0)
        do {
            _ = try await results.payload(for: fixture.source)
            XCTFail("a competing process must not allocate over the locked ledger")
        } catch {
            XCTAssertEqual(error as? ScarecrowNearbyResultsProviderError, .busy)
        }
        XCTAssertNil(try? Data(contentsOf: fixture.root.appendingPathComponent(
            ".nearby-results/\(sessionID).json")))
        XCTAssertEqual(flock(lockFD, LOCK_UN), 0)
        let retry = try await results.payload(for: fixture.source)
        XCTAssertEqual(retry.header.revision, 1)
    }

    func testDeliveryKeepsTrashLeaseAndRechecksPairBeforeSend() async throws {
        let fixture = try makeFixture()
        defer { try? FileManager.default.removeItem(at: fixture.root) }
        var pairIsCurrent = true
        let results = provider(
            fixture,
            pages: [page(revision: 3, summary: "ready")],
            fence: { pairIsCurrent })
        let delivery = try await results.beginDelivery(for: fixture.source)
        defer { delivery.release() }
        let lockFD = open(
            trashLockURL(root: fixture.root, address: fixture.directory.lastPathComponent).path,
            O_RDWR | O_NOFOLLOW | O_NONBLOCK)
        XCTAssertGreaterThanOrEqual(lockFD, 0)
        defer { _ = close(lockFD) }
        XCTAssertNotEqual(flock(lockFD, LOCK_EX | LOCK_NB), 0)
        try delivery.validateBeforeSend()

        let hash = sha256(Data(fixture.directory.lastPathComponent.utf8))
        let pendingIntent = fixture.root.appendingPathComponent(".trash-intents/\(hash).json")
        let intent: [String: Any] = [
            "schema": 1,
            "address": fixture.directory.lastPathComponent,
            "recording_id": "recording-1",
            "generation": "generation-1",
            "state": "preparing",
        ]
        try JSONSerialization.data(withJSONObject: intent).write(to: pendingIntent)
        XCTAssertThrowsError(try delivery.validateBeforeSend())
        try FileManager.default.removeItem(at: pendingIntent)

        pairIsCurrent = false
        do {
            try delivery.validateBeforeSend()
            XCTFail("a revoked pair must be fenced before another result frame")
        } catch {
            XCTAssertEqual(error as? ScarecrowNearbyResultsProviderError, .fenced)
        }
        delivery.release()
        XCTAssertEqual(flock(lockFD, LOCK_EX | LOCK_NB), 0)
        XCTAssertEqual(flock(lockFD, LOCK_UN), 0)
    }

    func testDeliveryRejectsArchiveRenameBeforeFinalSend() async throws {
        let fixture = try makeFixture()
        defer { try? FileManager.default.removeItem(at: fixture.root) }
        let delivery = try await provider(
            fixture, pages: [page(revision: 3, summary: "ready")])
            .beginDelivery(for: fixture.source)
        defer { delivery.release() }
        let renamed = fixture.root.appendingPathComponent("renamed-phone-import", isDirectory: true)
        try FileManager.default.moveItem(at: fixture.directory, to: renamed)
        XCTAssertThrowsError(try delivery.validateBeforeSend())
    }
}
