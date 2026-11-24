import CryptoKit
import Foundation
import XCTest
@_spi(Testing) import ScarecrowShared
@testable import ScarecrowMac

@MainActor
final class ScarecrowNearbyResultsProviderTests: XCTestCase {
    private let pairID = "11111111-1111-4111-8111-111111111111"
    private let foreignPairID = "22222222-2222-4222-8222-222222222222"
    private let sessionID = "00000000-0000-4000-8000-0000000000e2"
    private let manifestDigest = String(repeating: "a", count: 64)
    private let sourceDigest = String(repeating: "b", count: 64)

    private final class FakePages: ScarecrowNearbyResultPageProviding {
        var responses: [ScarecrowNearbyResultPage]
        var requests: [(cursor: Int, revision: Int?, source: String?)] = []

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
            requests.append((cursor, expectedRevision, expectedSourceDigest))
            guard cursor >= 0, cursor < responses.count else {
                throw ScarecrowNearbyResultsProviderError.notReady
            }
            let page = responses[cursor]
            if let expectedRevision, page.revision != expectedRevision {
                throw ScarecrowNearbyResultsProviderError.archiveChanged
            }
            if let expectedSourceDigest, page.sourceDigest != expectedSourceDigest {
                throw ScarecrowNearbyResultsProviderError.archiveChanged
            }
            return page
        }
    }

    private struct Fixture {
        let root: URL
        let source: ScarecrowNearbyResultSource
        let directory: URL
    }

    /// Serves summary evidence in fixed chunks before any label page, like the
    /// Python bridge leaf under a 120 KB page budget.
    private final class PagedSummaryPages: ScarecrowNearbyResultPageProviding {
        let summaryChunks: [String]
        let labels: [ScarecrowNearbyResultLabel]
        let revision: Int
        let labelBatchSize: Int

        init(
            summaryChunks: [String],
            labels: [ScarecrowNearbyResultLabel],
            revision: Int,
            labelBatchSize: Int = Int.max
        ) {
            self.summaryChunks = summaryChunks
            self.labels = labels
            self.revision = revision
            self.labelBatchSize = labelBatchSize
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
            let total = summaryChunks.reduce(0) { $0 + $1.utf8.count }
            if summaryCursor < total {
                var offset = 0
                for chunk in summaryChunks {
                    let size = chunk.utf8.count
                    if offset + size > summaryCursor {
                        if summaryCursor != offset {
                            throw ScarecrowNearbyResultsProviderError.archiveChanged
                        }
                        let isFinalSummaryPage = offset + size == total
                        let (labelRows, nextCursor) = isFinalSummaryPage
                            ? labelsPage(cursor: cursor)
                            : ([], nil)
                        return .init(
                            revision: revision,
                            sourceDigest: sourceDigest,
                            extractionDigest: extractionDigest,
                            summaryChunk: chunk,
                            summaryComplete: isFinalSummaryPage,
                            summaryCursor: offset + size,
                            summaryCurrency: .current,
                            labels: labelRows,
                            nextCursor: nextCursor)
                    }
                    offset += size
                }
            }
            let (labelRows, nextCursor) = labelsPage(cursor: cursor)
            return .init(
                revision: revision,
                sourceDigest: sourceDigest,
                extractionDigest: extractionDigest,
                summaryChunk: "",
                summaryComplete: true,
                summaryCursor: total,
                summaryCurrency: .current,
                labels: labelRows,
                nextCursor: nextCursor)
        }

        private func labelsPage(cursor: Int) -> ([ScarecrowNearbyResultLabel], Int?) {
            let start = min(cursor, labels.count)
            let end = start + min(labelBatchSize, labels.count - start)
            return (Array(labels[start ..< end]), end < labels.count ? end : nil)
        }

        private var sourceDigest: String { String(repeating: "b", count: 64) }
        private var extractionDigest: String { String(repeating: "d", count: 64) }
    }

    private func sha256(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }

    private func makeFixture(
        admissionPairID: String? = nil,
        includeAdmission: Bool = true
    ) throws -> Fixture {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent("nearby-results-\(UUID().uuidString)", isDirectory: true)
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
        if includeAdmission {
            let admission: [String: Any] = [
                "v": 1,
                "pair_id": admissionPairID ?? pairID,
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
        }
        return Fixture(
            root: root,
            source: try ScarecrowNearbyResultSource(
                pairID: pairID, sessionID: sessionID, manifestDigest: manifestDigest),
            directory: directory)
    }

    private func page(
        revision: Int,
        summary: String?,
        labels: [ScarecrowNearbyResultLabel],
        next: Int?,
        sourceDigest: String? = nil,
        extractionDigest: String? = nil
    ) -> ScarecrowNearbyResultPage {
        let chunk = summary ?? ""
        return .init(
            revision: revision,
            sourceDigest: sourceDigest ?? self.sourceDigest,
            extractionDigest: extractionDigest ?? String(repeating: "d", count: 64),
            summaryChunk: chunk,
            summaryComplete: true,
            summaryCursor: chunk.utf8.count,
            summaryCurrency: .current,
            labels: labels,
            nextCursor: next)
    }

    private func provider(
        _ fixture: Fixture,
        pages: any ScarecrowNearbyResultPageProviding,
        fence: @escaping @MainActor () -> Bool = { true }
    ) -> ScarecrowNearbyResultsProvider {
        ScarecrowNearbyResultsProvider(
            recordingsDirectory: fixture.root,
            pairID: pairID,
            pages: pages,
            fence: fence)
    }

    func testVerifiedAdmissionPublishesMonotonicRevisionsAndWithdrawal() async throws {
        let fixture = try makeFixture()
        defer { try? FileManager.default.removeItem(at: fixture.root) }
        let labels = [
            try ScarecrowNearbyResultLabel(entryID: "line_1", speaker: .confirmed(name: "Avery")),
            try ScarecrowNearbyResultLabel(entryID: "line_2", speaker: .recordingLocal(id: "Speaker 2")),
        ]
        let pages = FakePages([page(revision: 7, summary: "Summary", labels: labels, next: nil)])
        let results = provider(fixture, pages: pages)

        let first = try await results.payload(for: fixture.source)
        XCTAssertEqual(first.header.revision, 1)
        XCTAssertEqual(first.header.source, fixture.source)
        var assembler = ScarecrowNearbyResultAssembler(header: first.header)
        for chunk in first.chunks { try assembler.append(chunk) }
        let content = try assembler.finish()
        XCTAssertEqual(content.summary?.text, "Summary")
        XCTAssertEqual(content.labels.map(\.entryID), ["line_1", "line_2"])
        XCTAssertEqual(content.labels[0].speaker, .confirmed(name: "Avery"))
        XCTAssertEqual(content.labels[1].speaker, .recordingLocal(id: "Speaker 2"))

        let duplicate = try await results.payload(for: fixture.source)
        XCTAssertEqual(duplicate.header.revision, first.header.revision)
        XCTAssertEqual(duplicate.header.contentDigest, first.header.contentDigest)

        pages.responses = [page(revision: 8, summary: nil, labels: [], next: nil)]
        let withdrawn = try await results.payload(for: fixture.source)
        XCTAssertEqual(withdrawn.header.revision, 2)
        XCTAssertNotEqual(withdrawn.header.contentDigest, first.header.contentDigest)
        var emptyAssembler = ScarecrowNearbyResultAssembler(header: withdrawn.header)
        for chunk in withdrawn.chunks { try emptyAssembler.append(chunk) }
        let empty = try emptyAssembler.finish()
        XCTAssertNil(empty.summary)
        XCTAssertTrue(empty.labels.isEmpty)

        let repeated = try await results.payload(for: fixture.source)
        XCTAssertEqual(repeated.header.revision, 2, "identical withdrawals are harmless duplicates")
    }

    func testLegacyImportWithoutAdmissionCannotGrantResults() async throws {
        let fixture = try makeFixture(includeAdmission: false)
        defer { try? FileManager.default.removeItem(at: fixture.root) }
        let results = provider(
            fixture,
            pages: FakePages([page(revision: 1, summary: "Summary", labels: [], next: nil)]))
        do {
            _ = try await results.payload(for: fixture.source)
            XCTFail("legacy ownership must be unavailable")
        } catch {
            XCTAssertEqual(error as? ScarecrowNearbyResultsProviderError, .unavailable)
        }
    }

    func testForeignPairAdmissionIsUnavailableWithoutRevealingTheRecord() async throws {
        let fixture = try makeFixture(admissionPairID: foreignPairID)
        defer { try? FileManager.default.removeItem(at: fixture.root) }
        let results = provider(
            fixture,
            pages: FakePages([page(revision: 1, summary: "Summary", labels: [], next: nil)]))
        do {
            _ = try await results.payload(for: fixture.source)
            XCTFail("another pair's admission cannot grant results")
        } catch {
            XCTAssertEqual(error as? ScarecrowNearbyResultsProviderError, .unavailable)
        }
    }

    func testMixedPagesAfterArchiveMutationAreRejected() async throws {
        let fixture = try makeFixture()
        defer { try? FileManager.default.removeItem(at: fixture.root) }
        let pages = FakePages([
            page(revision: 4, summary: "Summary", labels: [], next: 1),
            page(revision: 5, summary: "Summary", labels: [], next: nil),
        ])
        let results = provider(fixture, pages: pages)
        do {
            _ = try await results.payload(for: fixture.source)
            XCTFail("mixed archive revisions must not publish")
        } catch {
            XCTAssertEqual(error as? ScarecrowNearbyResultsProviderError, .archiveChanged)
        }
        XCTAssertEqual(pages.requests.map(\.cursor), [0, 1])
        guard pages.requests.count >= 2 else { return }
        XCTAssertEqual(pages.requests[1].revision, 4)
        XCTAssertEqual(pages.requests[1].source, sourceDigest)
    }

    func testLargeResultPagesBeforeNearbyChunking() async throws {
        let fixture = try makeFixture()
        defer { try? FileManager.default.removeItem(at: fixture.root) }
        var labels: [ScarecrowNearbyResultLabel] = []
        labels.reserveCapacity(4_000)
        for index in 0 ..< 4_000 {
            labels.append(try .init(
                entryID: String(format: "line_%05d", index),
                speaker: .confirmed(name: String(repeating: "n", count: 100) + "\(index)")))
        }
        let summary = String(repeating: "s", count: ScarecrowNearbyResultsVersion.maximumSummaryBytes)
        let chunks = stride(from: 0, to: summary.count, by: 65_536).map { start in
            let lower = summary.index(summary.startIndex, offsetBy: start)
            let upper = summary.index(lower, offsetBy: min(65_536, summary.count - start))
            return String(summary[lower ..< upper])
        }
        let pages = PagedSummaryPages(
            summaryChunks: chunks,
            labels: labels,
            revision: 12,
            labelBatchSize: 300)
        let results = provider(fixture, pages: pages)
        let payload = try await results.payload(for: fixture.source)
        XCTAssertGreaterThan(payload.chunks.count, 1, "the result must cross the nearby single-frame limit")
        var assembler = ScarecrowNearbyResultAssembler(header: payload.header)
        for chunk in payload.chunks { try assembler.append(chunk) }
        let content = try assembler.finish()
        XCTAssertEqual(content.labels.count, 4_000)
        XCTAssertEqual(content.summary?.text.utf8.count, ScarecrowNearbyResultsVersion.maximumSummaryBytes)
    }

    func testSummaryEvidencePagesBeforeLabels() async throws {
        let fixture = try makeFixture()
        defer { try? FileManager.default.removeItem(at: fixture.root) }
        let summary = String(repeating: "summary ", count: 100)
        let labels = [try ScarecrowNearbyResultLabel(
            entryID: "line_1", speaker: .confirmed(name: "Avery"))]
        let pages = PagedSummaryPages(
            summaryChunks: [String(summary.prefix(200)), String(summary.dropFirst(200).prefix(200)),
                            String(summary.dropFirst(400))],
            labels: labels,
            revision: 3)
        let results = provider(fixture, pages: pages)
        let payload = try await results.payload(for: fixture.source)
        var assembler = ScarecrowNearbyResultAssembler(header: payload.header)
        for chunk in payload.chunks { try assembler.append(chunk) }
        let content = try assembler.finish()
        XCTAssertEqual(content.summary?.text, summary)
        XCTAssertEqual(content.labels, labels)
    }

    func testFenceRejectsAStalePairBeforeAndAfterExtraction() async throws {
        let fixture = try makeFixture()
        defer { try? FileManager.default.removeItem(at: fixture.root) }
        let pages = FakePages([page(revision: 1, summary: "Summary", labels: [], next: nil)])
        let results = provider(fixture, pages: pages, fence: { false })
        do {
            _ = try await results.payload(for: fixture.source)
            XCTFail("a fenced pair must not receive results")
        } catch {
            XCTAssertEqual(error as? ScarecrowNearbyResultsProviderError, .fenced)
        }
        XCTAssertTrue(pages.requests.isEmpty, "extraction must not start behind a stale fence")
    }
}
