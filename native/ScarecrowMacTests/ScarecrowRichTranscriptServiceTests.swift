import Foundation
import XCTest
import ScarecrowShared
@testable import ScarecrowMac

@MainActor
final class RichTestBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var calls: [[String: Any]] = []
    var handler: (([String: Any]) throws -> [String: Any])!
    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {}
    func sendDocumentCommand(name: String, payload: [String: Any], requestID: String) async throws -> ScarecrowRecordingDocumentResponse {
        calls.append(payload)
        return .init(requestID: requestID, command: name, ok: true, state: "idle", payload: try handler(payload))
    }
}

@MainActor
enum RichTestFixture {
    static let hash = String(repeating: "a", count: 64)
    static let source = String(repeating: "b", count: 64)
    static let text = "A😀e\u{301}👩‍💻Z"
    static let summary = "## Summary\n\nFact.\n\n## Key Points\n- \\> \\*quoted\\*\n\n## Action Items\n- [ ] (Ada) Do it"
    static var input: [String: Any] { ["recording_key": "rk:"+hash, "admission_digest": hash,
        "input_digest": hash, "source_digest": hash, "projection_digest": hash, "revision": 0] }
    static var reference: [String: Any] { ["origin": "transcript", "input": input, "entry_id": "line_1",
        "projection": "original", "start": 1, "end": 2, "quote": "😀", "provenance": "original", "original_span": NSNull()] }
    static var rows: [[String: Any]] {
        let values: [(String, String, String, String, String?)] = [("fact", "claim", "summary", "Fact.", nil), ("point", "claim", "key_points", "> *quoted*", nil),
         ("task", "task", "action_items", "Do it", "Ada")]
        return values.map { id, kind, section, text, owner in
            ["item_id": id, "kind": kind, "section": section, "text": text, "owner": owner as Any? ?? NSNull(),
             "done": false, "source_refs": [reference]]
        }
    }
    static func artifactData(rows: [[String: Any]] = rows) throws -> Data {
        try JSONSerialization.data(withJSONObject: ["schema_version": 1, "version": ["input": input,
            "version_id": "v1", "summary_digest": ScarecrowRichWire.sha(Data(summary.utf8))], "items": rows], options: [.sortedKeys, .withoutEscapingSlashes])
    }
    static func document(revision: Int = 0, text: String = text, version: String = "v1", entries: [ScarecrowRecordingEntry]? = nil) -> ScarecrowRecordingDocument {
        .init(sessionID: "synthetic", sourceSHA256: hash, revision: revision,
              entries: entries ?? [.init(id: "line_1", lineIndex: 1, sourceDigest: source, entryType: "transcript", source: "mic",
                              elapsed: 0, timestamp: "", text: text, originalText: text)], summaryText: summary,
              projectionDigest: hash, mappingDigest: hash, inputDigest: hash,
              selectedSummaryVersionID: version, selectedSummaryInputDigest: hash)
    }
    static var version: ScarecrowSummaryVersion {
        .init(versionID: "v1", manifestDigest: hash, summaryDigest: ScarecrowRichWire.sha(Data(summary.utf8)),
              inputDigest: hash, origin: "model", parent: nil, selected: true, stale: false,
              derivatives: [], qualification: .init(synthetic: nil, loaded: true))
    }
    static func context(namespace: String = "library", bridge: String = "bridge", connection: Int = 0, selection: Int = 0) throws -> ScarecrowRichRequest {
        try .init(namespace: namespace, bridgeID: bridge, connectionRevision: connection,
                  selectionGeneration: selection, document: document(), version: version)
    }
    static func locations(state: String = "exact") -> [[String: Any]] {
        rows.map { ["item_id": $0["item_id"]!, "ref_index": 0, "origin": "transcript", "entry_id": "line_1", "provenance": "original",
                    "state": state, "effective_start": state == "exact" || state == "shifted" ? 1 : NSNull(),
                    "effective_end": state == "exact" || state == "shifted" ? 2 : NSNull(),
                    "original_span": NSNull(), "entry_source_digest": source] }
    }
    static func envelope(view: String = "citation_status") throws -> [String: Any] {
        ["schema_version": 1, "view": view, "recording_id": "synthetic", "recording_key": "rk:"+hash,
         "revision": 0, "source_digest": hash, "projection_digest": hash, "mapping_digest": hash,
         "input_digest": hash, "selected_version_id": "v1", "version_id": "v1", "manifest_digest": hash,
         "summary_digest": ScarecrowRichWire.sha(Data(summary.utf8)), "version_input_digest": hash,
         "admission_digest": hash, "citation_digest": ScarecrowRichWire.sha(try artifactData()),
         "citation_status_digest": NSNull(), "item_count": 3, "ref_count": 3, "status": "cited", "reason": "verified",
         "origin": "model", "stale": false, "cursor": 0, "next_cursor": 0, "has_more": false]
    }
    static func response(_ request: [String: Any]) throws -> [String: Any] {
        let view = request["view"] as! String
        var raw = try envelope(view: view)
        if view == "citations" {
            let text = String(decoding: try artifactData(), as: UTF8.self)
            let scalars = Array(text.unicodeScalars), cursor = request["cursor"] as! Int
            let next = min(cursor+4096, scalars.count)
            raw["cursor"] = cursor; raw["next_cursor"] = next; raw["has_more"] = next < scalars.count
            raw["citation_chunk"] = String(String.UnicodeScalarView(scalars[cursor..<next]))
        } else if view == "citation_locations" {
            raw["locations"] = locations(); raw["locations_digest"] = hash; raw["next_cursor"] = 3
        }
        return raw
    }
    static func snapshot(context: ScarecrowRichRequest? = nil, state: String = "exact") throws -> ScarecrowRichSnapshot {
        let context = try context ?? self.context(), artifact = try ScarecrowRichArtifact(artifactData())
        return .init(context: context, envelope: try .init(envelope(), context: context, view: "citation_status"), artifact: artifact,
                     locations: try locations(state: state).map { try .init($0, artifact: artifact) })
    }
}

@MainActor
final class ScarecrowRichTranscriptServiceTests: XCTestCase {
    func testVerifiedJoinPinsAndStableItemIDs() async throws {
        let bridge = RichTestBridge(); bridge.handler = RichTestFixture.response
        let client = ScarecrowRecordingDocumentClient(bridge: bridge, recordingsDirectory: URL(fileURLWithPath: "/synthetic"))
        let result = try await client.readRichTranscript(RichTestFixture.context())
        XCTAssertEqual(result.artifact?.items.map(\.id), ["fact", "point", "task"])
        XCTAssertEqual(result.artifact?.rendered.text, RichTestFixture.summary)
        XCTAssertEqual(result.locations.count, 3)
        XCTAssertGreaterThanOrEqual(bridge.calls.count, 3)
        for call in bridge.calls.dropFirst() {
            for key in ScarecrowRichEnvelope.pinKeys { XCTAssertNotNil(call[key], key) }
            XCTAssertTrue(call["citation_status_digest"] is NSNull)
        }
    }
    func testMultipleUnicodeChunksJoinExactlyAndEchoEveryPin() async throws {
        let bridge = RichTestBridge()
        let bytes = try RichTestFixture.artifactData() + Data(repeating: 32, count: 4200)
        let scalars = Array(String(decoding: bytes, as: UTF8.self).unicodeScalars)
        bridge.handler = { request in
            var raw: [String: Any]
            if request["view"] as? String == "citations" { raw = try RichTestFixture.envelope(view: "citations") }
            else { raw = try RichTestFixture.response(request) }
            raw["citation_digest"] = ScarecrowRichWire.sha(bytes)
            if request["view"] as? String == "citations" {
                let cursor = request["cursor"] as! Int, end = min(cursor+4096, scalars.count)
                raw["citation_chunk"] = String(String.UnicodeScalarView(scalars[cursor..<end]))
                raw["cursor"] = cursor; raw["next_cursor"] = end; raw["has_more"] = end < scalars.count
            }
            return raw
        }
        let client = ScarecrowRecordingDocumentClient(bridge: bridge, recordingsDirectory: URL(fileURLWithPath: "/synthetic"))
        let result = try await client.readRichTranscript(RichTestFixture.context())
        XCTAssertEqual(result.locations.count, 3)
        let chunks = bridge.calls.filter { $0["view"] as? String == "citations" }
        XCTAssertGreaterThan(chunks.count, 1)
        XCTAssertEqual(chunks[1]["cursor"] as? Int, 4096)
    }
    func testPriorSummaryStaysFrozenAndNeverBecomesTranscriptJump() throws {
        var row = RichTestFixture.rows[0]
        row["source_refs"] = [["origin": "prior_summary", "recording_key": "rk:"+RichTestFixture.hash,
            "title": "Frozen recording", "version_id": "prior", "manifest_digest": RichTestFixture.hash,
            "summary_digest": RichTestFixture.hash, "input_digest": RichTestFixture.hash, "admission_digest": RichTestFixture.hash,
            "start": 0, "end": 4, "quote": "Old.", "stale_at_admission": true]]
        let artifact = try ScarecrowRichArtifact(RichTestFixture.artifactData(rows: [row]))
        let raw: [String: Any] = ["item_id": "fact", "ref_index": 0, "origin": "prior_summary",
            "recording_key": "rk:"+RichTestFixture.hash, "title": "Frozen recording", "version_id": "prior", "state": "exact",
            "address": "prior-recording", "stale_at_admission": true, "summary_start": 0, "summary_end": 4]
        let location = try ScarecrowRichLocation(raw, artifact: artifact)
        XCTAssertFalse(location.canJump)
        XCTAssertEqual(artifact.items[0].references[0].quote, "Old.")
        XCTAssertEqual(artifact.items[0].references[0].title, "Frozen recording")
        var changed = raw; changed["title"] = "Renamed current title"
        XCTAssertThrowsError(try ScarecrowRichLocation(changed, artifact: artifact))
    }
    func testChangedPageIdentityAndDigestAndDuplicateRefsRejectWholeRead() async throws {
        for attack in 0..<8 {
            let bridge = RichTestBridge()
            bridge.handler = { request in
                var raw = try RichTestFixture.response(request)
                if request["view"] as? String == "citations" {
                    if attack == 0 { raw["mapping_digest"] = String(repeating: "c", count: 64) }
                    if attack == 1 { raw["citation_chunk"] = (raw["citation_chunk"] as! String)+" " }
                    if attack == 2 { raw["next_cursor"] = true }
                }
                if attack == 3, request["view"] as? String == "citation_locations" {
                    raw["locations"] = [RichTestFixture.locations()[0], RichTestFixture.locations()[0], RichTestFixture.locations()[2]]
                }
                if request["view"] as? String == "citation_locations" {
                    if attack == 4 { raw["has_more"] = true }
                    if attack == 5 { var rows = RichTestFixture.locations(); rows[0]["state"] = "guess"; raw["locations"] = rows }
                }
                if attack == 6 { raw["status"] = "complete" }
                if attack == 7, request["view"] as? String == "citations" { raw["citation_chunk"] = String(repeating: " ", count: 5000) }
                return raw
            }
            do {
                _ = try await ScarecrowRecordingDocumentClient(bridge: bridge, recordingsDirectory: URL(fileURLWithPath: "/synthetic"))
                    .readRichTranscript(RichTestFixture.context())
                XCTFail("Invalid page must not produce a snapshot: \(attack)")
            } catch {}
        }
    }
    func testQuoteKindRequiresByteIdenticalSourceText() throws {
        let quote = "e\u{301}\u{323}"
        var reference = RichTestFixture.reference
        reference["start"] = 0; reference["end"] = 3; reference["quote"] = quote
        var row = RichTestFixture.rows[0]
        row["kind"] = "quote"; row["text"] = "e\u{323}\u{301}"; row["source_refs"] = [reference]
        let input = try ScarecrowRichInput(RichTestFixture.input)
        XCTAssertThrowsError(try ScarecrowRichItem(row, input: input))
        row["text"] = quote
        XCTAssertNoThrow(try ScarecrowRichItem(row, input: input))
    }
    func testUnicodeCanonicalEquivalenceIsNotExactEvidence() {
        let first = "e\u{301}\u{323}", second = "e\u{323}\u{301}"
        XCTAssertEqual(first, second)
        XCTAssertFalse(ScarecrowRichWire.exact(first, second))
    }
    func testEqualWordsKeepDistinctIDsAndDeterministicRanges() throws {
        var second = RichTestFixture.rows[0]; second["item_id"] = "another_fact"
        let artifact = try ScarecrowRichArtifact(RichTestFixture.artifactData(rows: [RichTestFixture.rows[0], second]))
        XCTAssertEqual(artifact.items.map(\.id), ["fact", "another_fact"])
        XCTAssertNotEqual(artifact.rendered.ranges["fact"], artifact.rendered.ranges["another_fact"])
        for item in artifact.items {
            let range = try XCTUnwrap(artifact.rendered.ranges[item.id])
            XCTAssertEqual(String(String.UnicodeScalarView(Array(artifact.rendered.text.unicodeScalars)[range])), "Fact.")
        }
    }
    func testDuplicateJSONKeysIDsAndNumericBooleansReject() throws {
        XCTAssertThrowsError(try ScarecrowRichWire.integer(1.0))
        XCTAssertThrowsError(try ScarecrowRichWire.json(Data(#"{"a":1,"\u0061":2}"#.utf8)))
        XCTAssertThrowsError(try ScarecrowRichArtifact(RichTestFixture.artifactData(rows: [RichTestFixture.rows[0], RichTestFixture.rows[0]])))
        var row = RichTestFixture.rows[0]; row["done"] = 0
        XCTAssertThrowsError(try ScarecrowRichArtifact(RichTestFixture.artifactData(rows: [row])))
    }
    func testCancellationAndContextFenceStopBeforeNextPage() async throws {
        let bridge = RichTestBridge(); var current = true
        bridge.handler = { request in current = false; return try RichTestFixture.response(request) }
        do {
            _ = try await ScarecrowRecordingDocumentClient(bridge: bridge, recordingsDirectory: URL(fileURLWithPath: "/synthetic"))
                .readRichTranscript(RichTestFixture.context(), isCurrent: { current })
            XCTFail("Stale context")
        } catch { XCTAssertTrue(error is CancellationError) }
        XCTAssertEqual(bridge.calls.count, 1)
    }
    func testCancelledRequestSendsNothing() async throws {
        let bridge = RichTestBridge(); bridge.handler = RichTestFixture.response
        let client = ScarecrowRecordingDocumentClient(bridge: bridge, recordingsDirectory: URL(fileURLWithPath: "/synthetic"))
        let context = try RichTestFixture.context()
        let task = Task<Void, Error> { _ = try await client.readRichTranscript(context) }
        task.cancel()
        do { _ = try await task.value; XCTFail("Cancelled read") }
        catch { XCTAssertTrue(error is CancellationError) }
        XCTAssertTrue(bridge.calls.isEmpty)
    }
    func testLegacyUncitedPublishesNoArtifact() async throws {
        let bridge = RichTestBridge(); bridge.handler = { _ in
            var raw = try RichTestFixture.envelope(); raw["citation_digest"] = NSNull()
            raw["admission_digest"] = NSNull()
            raw["status"] = "uncited"; raw["origin"] = "human"; raw["item_count"] = 0; raw["ref_count"] = 0
            return raw
        }
        let result = try await ScarecrowRecordingDocumentClient(bridge: bridge, recordingsDirectory: URL(fileURLWithPath: "/synthetic"))
            .readRichTranscript(RichTestFixture.context())
        XCTAssertNil(result.artifact); XCTAssertTrue(result.locations.isEmpty)
    }
}
