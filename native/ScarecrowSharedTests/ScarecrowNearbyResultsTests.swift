import Foundation
import XCTest
@testable import ScarecrowShared

extension ScarecrowSharedTests {
    private var pairID: String { "11111111-1111-4111-8111-111111111111" }
    private var sessionID: String { "00000000-0000-4000-8000-0000000000e2" }
    private var manifestDigest: String { String(repeating: "a", count: 64) }

    private func source() throws -> ScarecrowNearbyResultSource {
        try ScarecrowNearbyResultSource(
            pairID: pairID,
            sessionID: sessionID,
            manifestDigest: manifestDigest)
    }

    private func snapshot(
        summary: String? = "A short fictional summary.",
        labels: [ScarecrowNearbyResultLabel] = []
    ) throws -> ScarecrowNearbyResultContent {
        try ScarecrowNearbyResultContent(
            source: source(),
            summary: summary.map {
                ScarecrowNearbyResultSummary(text: $0, currency: .current)
            },
            labels: labels)
    }

    func testCanonicalSnapshotRoundTripsAndSpeakersStayDistinct() throws {
        let content = try snapshot(labels: [
            try .init(entryID: "line_1", speaker: .confirmed(name: "Avery")),
            try .init(entryID: "line_2", speaker: .recordingLocal(id: "Speaker 2")),
        ])
        let data = try content.canonicalData()
        XCTAssertEqual(try ScarecrowNearbyResultContent.decodeCanonical(data), content)
        XCTAssertEqual(try content.contentDigest(), ScarecrowNearbyResultContent.sha256(data))
        let json = try XCTUnwrap(
            try JSONSerialization.jsonObject(with: data) as? [String: Any])
        let labels = try XCTUnwrap(json["labels"] as? [[String: Any]])
        XCTAssertEqual(labels[0]["entry_id"] as? String, "line_1")
        XCTAssertEqual((labels[0]["speaker"] as? [String: Any])?["kind"] as? String, "confirmed")
        XCTAssertEqual((labels[0]["speaker"] as? [String: Any])?["name"] as? String, "Avery")
        XCTAssertEqual(labels[1]["entry_id"] as? String, "line_2")
        XCTAssertEqual((labels[1]["speaker"] as? [String: Any])?["kind"] as? String, "recording-local")
        XCTAssertEqual((labels[1]["speaker"] as? [String: Any])?["id"] as? String, "Speaker 2")
        XCTAssertNil((labels[1]["speaker"] as? [String: Any])?["name"])
    }

    func testLabelsRequireCanonicalSortedUniqueIdentity() throws {
        XCTAssertThrowsError(try snapshot(labels: [
            try .init(entryID: "line_2", speaker: .confirmed(name: "Avery")),
            try .init(entryID: "line_1", speaker: .confirmed(name: "Blake")),
        ]))
        XCTAssertThrowsError(try snapshot(labels: [
            try .init(entryID: "line_1", speaker: .confirmed(name: "Avery")),
            try .init(entryID: "line_1", speaker: .confirmed(name: "Blake")),
        ]))
    }

    func testRevisionPolicyIgnoresStaleDuplicatesAndFailsOnEqualConflict() throws {
        let content = try snapshot()
        let first = ScarecrowNearbyResultSnapshot(
            revision: 2,
            contentDigest: try content.contentDigest(),
            content: content)
        XCTAssertEqual(
            try ScarecrowNearbyResultRevisionPolicy.decide(
                storedRevision: nil, storedContentDigest: nil, incoming: first),
            .accept)
        XCTAssertEqual(
            try ScarecrowNearbyResultRevisionPolicy.decide(
                storedRevision: 3, storedContentDigest: first.contentDigest, incoming: first),
            .stale)
        XCTAssertEqual(
            try ScarecrowNearbyResultRevisionPolicy.decide(
                storedRevision: 2, storedContentDigest: first.contentDigest, incoming: first),
            .duplicate)
        XCTAssertThrowsError(try ScarecrowNearbyResultRevisionPolicy.decide(
            storedRevision: 2,
            storedContentDigest: String(repeating: "b", count: 64),
            incoming: first)) { error in
            XCTAssertEqual(error as? ScarecrowNearbyResultError, .revisionConflict(2))
        }
    }

    private func multiFrameContent() throws -> ScarecrowNearbyResultContent {
        let labels = try (0 ..< 4_000).map { index in
            try ScarecrowNearbyResultLabel(
                entryID: String(format: "line_%04d", index),
                speaker: .confirmed(name: String(repeating: "n", count: 100) + "\(index)"))
        }
        return try snapshot(
            summary: String(repeating: "s", count: ScarecrowNearbyResultsVersion.maximumSummaryBytes),
            labels: labels)
    }

    func testAssemblerRejectsIncompleteOversizedAndCorruptChunks() throws {
        let content = try multiFrameContent()
        let payload = try ScarecrowNearbyResultPayload(content: content, revision: 4)
        XCTAssertGreaterThan(payload.chunks.count, 1)
        var assembler = ScarecrowNearbyResultAssembler(header: payload.header)
        XCTAssertThrowsError(try assembler.finish())
        for chunk in payload.chunks {
            // Every chunk fits one nearby payload frame.
            XCTAssertNoThrow(try ScarecrowNearbyFrame(kind: .resultChunk, sequence: 3, payload: chunk))
            try assembler.append(chunk)
        }
        XCTAssertEqual(try assembler.finish(), content)
        XCTAssertThrowsError(try assembler.append(Data([0])))

        var truncated = ScarecrowNearbyResultAssembler(header: payload.header)
        try truncated.append(payload.chunks[0])
        XCTAssertThrowsError(try truncated.finish())

        var corrupt = ScarecrowNearbyResultAssembler(header: payload.header)
        for (index, chunk) in payload.chunks.enumerated() {
            if index == 0 {
                var changed = chunk
                changed[changed.startIndex] ^= 0xFF
                try corrupt.append(changed)
            } else {
                try corrupt.append(chunk)
            }
        }
        XCTAssertThrowsError(try corrupt.finish())
    }

    func testLargeSyntheticResultCrossesTheSingleFrameLimitAndDecodesOverFrames() throws {
        let content = try multiFrameContent()
        let payload = try ScarecrowNearbyResultPayload(content: content, revision: 9)
        XCTAssertGreaterThan(payload.chunks.count, 1)
        XCTAssertGreaterThan(try content.canonicalData().count, ScarecrowNearbyConstants.maximumPayloadBytes)

        var assembler = ScarecrowNearbyResultAssembler(header: payload.header)
        var sequence = 3
        for chunk in payload.chunks {
            let frame = try ScarecrowNearbyFrame(
                kind: .resultChunk, sequence: sequence, payload: chunk)
            let wire = try ScarecrowNearbyFrameCodec.encode(frame)
            let decoded = try ScarecrowNearbyFrameCodec.decode(wire)
            XCTAssertEqual(decoded.kind, .resultChunk)
            try assembler.append(decoded.payload)
            sequence += 1
        }
        let restored = try assembler.finish()
        XCTAssertEqual(restored, content)
        XCTAssertEqual(try restored.contentDigest(), payload.header.contentDigest)
    }

    func testEmptyResultIsAValidNewerWithdrawal() throws {
        let withdrawn = try snapshot(summary: nil)
        let data = try withdrawn.canonicalData()
        let decoded = try ScarecrowNearbyResultContent.decodeCanonical(data)
        XCTAssertNil(decoded.summary)
        XCTAssertTrue(decoded.labels.isEmpty)
        XCTAssertNotEqual(
            try decoded.contentDigest(),
            try snapshot().contentDigest(),
            "withdrawing evidence must change the digest so a newer revision is required")
    }

    func testResultFrameKindsExtendTheExistingOperationSet() {
        XCTAssertEqual(ScarecrowNearbyFrameKind.resultQuery.rawValue, "result_query")
        XCTAssertEqual(ScarecrowNearbyFrameKind.resultSnapshot.rawValue, "result_snapshot")
        XCTAssertEqual(ScarecrowNearbyFrameKind.resultChunk.rawValue, "result_chunk")
        XCTAssertEqual(ScarecrowNearbyFrameKind.resultUnavailable.rawValue, "result_unavailable")
        // Existing upload frames are unchanged for old peers.
        XCTAssertEqual(ScarecrowNearbyFrameKind.manifest.rawValue, "manifest")
        XCTAssertEqual(ScarecrowNearbyFrameKind.packageEnd.rawValue, "package_end")
        XCTAssertEqual(ScarecrowNearbyFrameKind.receipt.rawValue, "receipt")
    }

    func testResultFrameSequenceStartsAfterTheAuthenticatedQuery() throws {
        let content = try multiFrameContent()
        let payload = try ScarecrowNearbyResultPayload(content: content, revision: 6)
        let frames = try ScarecrowNearbyResultExchange.frames(for: payload)
        XCTAssertEqual(frames.first?.kind, .resultSnapshot)
        XCTAssertEqual(frames.first?.sequence, 2)
        XCTAssertEqual(frames.count, payload.chunks.count + 1)
        XCTAssertEqual(frames.dropFirst().map(\.sequence), Array(3 ..< (3 + payload.chunks.count)))
        XCTAssertTrue(frames.dropFirst().allSatisfy { $0.kind == .resultChunk })
        for frame in frames {
            XCTAssertEqual(try ScarecrowNearbyFrameCodec.decode(ScarecrowNearbyFrameCodec.encode(frame)), frame)
        }
        let unavailable = try ScarecrowNearbyResultExchange.unavailable(.notFound, message: "No results")
        XCTAssertEqual(unavailable.kind, .resultUnavailable)
        XCTAssertEqual(
            try JSONDecoder().decode(ScarecrowNearbyResultUnavailable.self, from: unavailable.payload).reason,
            .notFound)
    }

    func testResultQueryRejectsForeignSessionShapes() {
        XCTAssertThrowsError(try ScarecrowNearbyResultSource(
            pairID: pairID,
            sessionID: "NOT-A-SESSION",
            manifestDigest: manifestDigest))
        XCTAssertThrowsError(try ScarecrowNearbyResultSource(
            pairID: pairID,
            sessionID: sessionID,
            manifestDigest: "A" + String(repeating: "a", count: 63)))
        XCTAssertThrowsError(try ScarecrowNearbyResultSource(
            pairID: "../escape",
            sessionID: sessionID,
            manifestDigest: manifestDigest))
    }
}
