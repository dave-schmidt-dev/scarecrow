import Foundation
import CryptoKit
import XCTest
import ScarecrowShared
@testable import ScarecrowMac

@MainActor
private final class SummaryVersionBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var responses: [String: [ScarecrowRecordingDocumentResponse]] = [:]
    var handler: (@MainActor (String, [String: Any], String) throws -> ScarecrowRecordingDocumentResponse)?
    var calls: [(String, [String: Any])] = []

    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {}

    func sendDocumentCommand(name: String, payload: [String: Any], requestID: String) async throws -> ScarecrowRecordingDocumentResponse {
        calls.append((name, payload))
        if let handler { return try handler(name, payload, requestID) }
        guard var queue = responses[name], !queue.isEmpty else { throw ScarecrowBridgeClientError.invalidFrame }
        let response = queue.removeFirst()
        responses[name] = queue
        return ScarecrowRecordingDocumentResponse(requestID: requestID, command: name, ok: response.ok,
            state: response.state, payload: response.payloadDictionary,
            errorCode: response.errorCode, error: response.error)
    }
}

@MainActor
final class ScarecrowSummaryVersionTests: XCTestCase {
    private let input = String(repeating: "a", count: 64)
    private let listHash = String(repeating: "b", count: 64)
    private let manifest = String(repeating: "c", count: 64)
    private let summary = String(repeating: "d", count: 64)

    private func wireVersion(_ id: String = "v1", selected: Bool,
                             inputDigest: String? = nil, summaryDigest: String? = nil,
                             stale: Bool = false) -> [String: Any] {
        ["version_id": id, "manifest_digest": manifest, "summary_digest": summaryDigest ?? summary,
         "input_digest": inputDigest ?? input, "origin": "model", "parent": NSNull(),
         "selected": selected, "stale": stale, "derivatives": [:],
         "qualification": ["loaded": true, "synthetic": NSNull()]]
    }

    private func page(recording: String, cursor: Int, rows: [[String: Any]], more: Bool,
                      selectedID: Any = "v1", digest: String? = nil,
                      revision: Int = 3, inputDigest: String? = nil,
                      legacy: Any = NSNull()) -> ScarecrowRecordingDocumentResponse {
        .init(requestID: "ignored", command: "recording_summary_list", ok: true, state: "idle",
              payload: ["recording_id": recording, "revision": revision,
                       "input_digest": inputDigest ?? input, "list_digest": digest ?? listHash,
                       "selected_version_id": selectedID, "versions": rows, "has_more": more,
                       "next_cursor": cursor + rows.count, "legacy_provenance": legacy])
    }

    private func readPage(recording: String, revision: Int = 3, inputDigest: String? = nil,
                          selectedID: Any = "v1", versionID: String = "v1",
                          summaryDigest: String, chunk: String, cursor: Int, more: Bool,
                          addressOverride: String? = nil, stale: Any = false) -> ScarecrowRecordingDocumentResponse {
        .init(requestID: "ignored", command: "recording_summary_read", ok: true, state: "idle",
              payload: ["recording_id": addressOverride ?? recording, "revision": revision,
                       "input_digest": inputDigest ?? input, "selected_version_id": selectedID,
                       "version_id": versionID, "manifest_digest": manifest,
                       "summary_digest": summaryDigest, "version_input_digest": input,
                       "stale": stale, "summary_chunk": chunk, "has_more": more,
                       "next_cursor": cursor + chunk.unicodeScalars.count])
    }

    private func version(_ selected: Bool, summaryDigest: String? = nil) -> ScarecrowSummaryVersion {
        .init(versionID: "v1", manifestDigest: manifest,
              summaryDigest: summaryDigest ?? summary, inputDigest: input,
              origin: "model", parent: nil, selected: selected, stale: false,
              derivatives: [], qualification: .init(synthetic: nil, loaded: true))
    }

    private func versionList(_ address: String, revision: Int, selectedID: String? = nil,
                             summaryDigest: String? = nil) -> ScarecrowSummaryVersionList {
        .init(recordingID: address, revision: revision, inputDigest: input,
              selectedVersionID: selectedID, listDigest: listHash,
              versions: [version(selectedID == "v1", summaryDigest: summaryDigest)],
              legacyProvenanceUnknown: false)
    }

    func testListUsesUnicodeRecordingAddressAndRejectsForeignSecondPage() async throws {
        let bridge = SummaryVersionBridge()
        let address = "Renamed Café 2026.10"
        bridge.responses["recording_summary_list"] = [
            page(recording: address, cursor: 0, rows: [wireVersion("v1", selected: true)], more: true),
            page(recording: "other-recording", cursor: 1,
                 rows: [wireVersion("v2", selected: false)], more: false),
        ]
        let client = ScarecrowRecordingDocumentClient(bridge: bridge, recordingsDirectory: URL(fileURLWithPath: "/synthetic"))
        do {
            _ = try await client.listSummaryVersions(sessionID: address, expectedRevision: 3, expectedInputDigest: input)
            XCTFail("A foreign second page must reject the complete list")
        } catch { XCTAssertEqual(error as? ScarecrowBridgeClientError, .invalidFrame) }
        XCTAssertEqual(bridge.calls.map(\.0), ["recording_summary_list", "recording_summary_list"])
        XCTAssertEqual(bridge.calls[1].1["list_digest"] as? String, listHash)
        XCTAssertEqual(bridge.calls[1].1["cursor"] as? Int, 1)
    }

    func testValidPagedListPublishesAllVersionsOnlyAfterBothPages() async throws {
        let bridge = SummaryVersionBridge()
        let address = "Archive Café.2026"
        bridge.responses["recording_summary_list"] = [
            page(recording: address, cursor: 0, rows: [wireVersion("v1", selected: true)], more: true),
            page(recording: address, cursor: 1,
                 rows: [wireVersion("v2", selected: false)], more: false),
        ]
        let client = ScarecrowRecordingDocumentClient(bridge: bridge, recordingsDirectory: URL(fileURLWithPath: "/synthetic"))
        let list = try await client.listSummaryVersions(sessionID: address, expectedRevision: 3, expectedInputDigest: input)
        XCTAssertEqual(list.recordingID, address)
        XCTAssertEqual(list.versions.map(\.versionID), ["v1", "v2"])
        XCTAssertEqual(list.selectedVersionID, "v1")
        XCTAssertEqual(bridge.calls.count, 2)
    }

    func testListPreservesOriginParentDerivativeAndRuntimeEvidence() async throws {
        let bridge = SummaryVersionBridge()
        let address = "evidence-recording"
        var row = wireVersion(selected: true)
        row["origin"] = "targeted"
        row["parent"] = ["origin": "version", "version_id": "v0",
                         "manifest_digest": manifest, "summary_digest": summary]
        row["derivatives"] = [
            "summary.md": ["available": true, "sha256": summary] as [String: Any],
            "summary.html": ["available": false, "code": "unavailable"] as [String: Any],
        ]
        row["qualification"] = ["loaded": true, "synthetic": true]
        bridge.responses["recording_summary_list"] = [
            page(recording: address, cursor: 0, rows: [row], more: false, legacy: "unknown"),
        ]
        let client = ScarecrowRecordingDocumentClient(bridge: bridge, recordingsDirectory: URL(fileURLWithPath: "/synthetic"))
        let list = try await client.listSummaryVersions(sessionID: address, expectedRevision: 3, expectedInputDigest: input)
        let version = try XCTUnwrap(list.versions.first)
        XCTAssertTrue(list.legacyProvenanceUnknown)
        XCTAssertEqual(version.origin, "targeted")
        XCTAssertEqual(version.parent?.versionID, "v0")
        XCTAssertEqual(version.derivatives.first(where: { $0.name == "summary.md" })?.available, true)
        XCTAssertEqual(version.derivatives.first(where: { $0.name == "summary.html" })?.failureCode, "unavailable")
        XCTAssertEqual(version.qualification.synthetic, true)
        XCTAssertTrue(version.qualification.loaded)
    }

    func testListRejectsDriftingListDigestAndMalformedVersionMetadata() async throws {
        let address = "Café recording"
        let clientBridge = SummaryVersionBridge()
        clientBridge.responses["recording_summary_list"] = [
            page(recording: address, cursor: 0, rows: [wireVersion(selected: true)], more: true),
            page(recording: address, cursor: 1,
                 rows: [wireVersion("v2", selected: false)], more: false,
                 digest: String(repeating: "f", count: 64)),
        ]
        let client = ScarecrowRecordingDocumentClient(bridge: clientBridge, recordingsDirectory: URL(fileURLWithPath: "/synthetic"))
        do {
            _ = try await client.listSummaryVersions(sessionID: address, expectedRevision: 3, expectedInputDigest: input)
            XCTFail("A changed list digest must reject the list")
        } catch { XCTAssertEqual(error as? ScarecrowBridgeClientError, .invalidFrame) }
        XCTAssertEqual(clientBridge.calls.count, 2)

        let malformedBridge = SummaryVersionBridge()
        malformedBridge.responses["recording_summary_list"] = [
            page(recording: address, cursor: 0,
                 rows: [wireVersion(selected: true, inputDigest: String(repeating: "f", count: 64), stale: false)], more: false),
        ]
        let malformedClient = ScarecrowRecordingDocumentClient(bridge: malformedBridge, recordingsDirectory: URL(fileURLWithPath: "/synthetic"))
        do {
            _ = try await malformedClient.listSummaryVersions(sessionID: address, expectedRevision: 3, expectedInputDigest: input)
            XCTFail("Stale state inconsistent with the input digest must reject the row")
        } catch { XCTAssertEqual(error as? ScarecrowBridgeClientError, .invalidFrame) }
    }

    func testReadVerifiesMultiPageUnicodeScalarCursorAndDigest() async throws {
        let bridge = SummaryVersionBridge()
        let address = "Renamed café"
        let text = String(repeating: "é", count: 8192) + "終"
        let digest = SHA256Digest(text)
        let verified = versionList(address, revision: 3, selectedID: "v1", summaryDigest: digest)
        bridge.responses["recording_summary_read"] = [
            readPage(recording: address, summaryDigest: digest,
                     chunk: String(repeating: "é", count: 8192), cursor: 0, more: true),
            readPage(recording: address, summaryDigest: digest, chunk: "終", cursor: 8192, more: false),
        ]
        let client = ScarecrowRecordingDocumentClient(bridge: bridge, recordingsDirectory: URL(fileURLWithPath: "/synthetic"))
        let preview = try await client.readSummaryVersion(from: verified, versionID: "v1")
        XCTAssertEqual(preview.text, text)
        XCTAssertEqual(bridge.calls.map(\.0), ["recording_summary_read", "recording_summary_read"])
        XCTAssertEqual(bridge.calls[1].1["cursor"] as? Int, 8192)
    }

    func testReadRejectsScalarCursorDriftForeignIdentityAndDigestMismatch() async throws {
        let address = "Renamed café"
        let text = "Verified summary 🐦"
        let digest = SHA256Digest(text)
        let verified = versionList(address, revision: 3, selectedID: "v1", summaryDigest: digest)
        let faults: [(ScarecrowRecordingDocumentResponse, String)] = [
            (readPage(recording: address, summaryDigest: digest, chunk: text,
                      cursor: 1, more: false), "cursor"),
            (readPage(recording: address, summaryDigest: digest, chunk: text,
                      cursor: 0, more: false, addressOverride: "foreign"), "recording identity"),
            (readPage(recording: address, summaryDigest: digest, chunk: "different",
                      cursor: 0, more: false), "summary digest"),
            (readPage(recording: address, summaryDigest: digest, chunk: text,
                      cursor: 0, more: false, stale: 1), "malformed stale field"),
        ]
        for (response, label) in faults {
            let bridge = SummaryVersionBridge()
            bridge.responses["recording_summary_read"] = [response]
            let client = ScarecrowRecordingDocumentClient(bridge: bridge, recordingsDirectory: URL(fileURLWithPath: "/synthetic"))
            do {
                _ = try await client.readSummaryVersion(from: verified, versionID: "v1")
                XCTFail("Invalid \(label) must fail closed")
            } catch { XCTAssertEqual(error as? ScarecrowBridgeClientError, .invalidFrame) }
        }

        let midstreamBridge = SummaryVersionBridge()
        let firstChunk = String(repeating: "x", count: 8192)
        midstreamBridge.responses["recording_summary_read"] = [
            readPage(recording: address, summaryDigest: digest, chunk: firstChunk, cursor: 0, more: true),
            readPage(recording: address, revision: 4, summaryDigest: digest,
                     chunk: "tail", cursor: 8192, more: false),
        ]
        let midstreamClient = ScarecrowRecordingDocumentClient(bridge: midstreamBridge, recordingsDirectory: URL(fileURLWithPath: "/synthetic"))
        do {
            _ = try await midstreamClient.readSummaryVersion(from: verified, versionID: "v1")
            XCTFail("Revision drift on a later read page must reject all accumulated text")
        } catch { XCTAssertEqual(error as? ScarecrowBridgeClientError, .invalidFrame) }
        XCTAssertEqual(midstreamBridge.calls.count, 2)
    }

    func testSummaryListAndReadAreCausallyRoutedAsDocumentReplies() throws {
        for command in ["recording_summary_list", "recording_summary_read"] {
            XCTAssertTrue(ScarecrowBridgeFrameParser.documentCommands.contains(command))
            let data = try JSONSerialization.data(withJSONObject: ["protocol": ScarecrowBridgeFrameParser.protocolName,
                "version": ScarecrowBridgeFrameParser.version, "type": "response", "command": command,
                "request_id": "causal", "state": "idle", "ok": true, "payload": [:] as [String: Any]])
            let object = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
            XCTAssertTrue(ScarecrowBridgeFrameParser.isDocumentReply(object))
            XCTAssertEqual(try ScarecrowBridgeFrameParser.parseDocumentResponse(data)?.command, command)
            XCTAssertNil(try ScarecrowBridgeFrameParser.parse(data))
        }
    }

    func testClientRejectsLateOrForeignRequestIDRepliesForListReadAndSelect() async throws {
        let bridge = SummaryVersionBridge()
        bridge.handler = { name, _, _ in
            ScarecrowRecordingDocumentResponse(requestID: "late-" + name, command: name, ok: true,
                state: "idle", payload: [:], errorCode: nil, error: nil)
        }
        let client = ScarecrowRecordingDocumentClient(bridge: bridge, recordingsDirectory: URL(fileURLWithPath: "/synthetic"))
        do {
            _ = try await client.listSummaryVersions(sessionID: "r", expectedRevision: 3, expectedInputDigest: input)
            XCTFail("A reply with a different request id must be discarded")
        } catch { XCTAssertEqual(error as? ScarecrowBridgeClientError, .invalidFrame) }
        do {
            _ = try await client.readSummaryVersion(from: versionList("r", revision: 3, selectedID: "v1"), versionID: "v1")
            XCTFail("A late read reply must be discarded")
        } catch { XCTAssertEqual(error as? ScarecrowBridgeClientError, .invalidFrame) }
        do {
            _ = try await client.selectSummaryVersion(sessionID: "r", versionID: "v1", expectedRevision: 3,
                                                         expectedSourceSHA256: String(repeating: "a", count: 64), mutationID: "m")
            XCTFail("A late select reply must be discarded")
        } catch { XCTAssertNotNil(error as? ScarecrowBridgeClientError) }
    }

    func testOutOfOrderListRepliesOnSameRecordingLetLatestRequestWin() async {
        let address = "recording-latest"
        let row = ScarecrowMacRecordingRow(id: address, canonicalDirectoryName: address,
            recordedAt: Date(timeIntervalSince1970: 1), source: .local, byteCount: 100,
            location: .mac, transferBadge: nil, enabledActions: [.rename],
            audioURL: URL(fileURLWithPath: "/synthetic/audio.wav"), processingState: .complete)
        let doc = ScarecrowRecordingDocument(sessionID: address, sourceSHA256: String(repeating: "e", count: 64),
            revision: 3, entries: [], receipts: [], summaryText: "Original summary", inputDigest: input,
            selectedSummaryVersionID: nil, selectedSummaryInputDigest: input, selectedSummaryStale: false)
        var pending: [CheckedContinuation<ScarecrowSummaryVersionList, Error>] = []
        var calls = 0
        let model = ScarecrowRecordingDetailViewModel(
            load: { _ in doc },
            edit: { _, _, _, _, _ in throw ScarecrowBridgeClientError.invalidFrame },
            undo: { _, _, _ in throw ScarecrowBridgeClientError.invalidFrame },
            summaryList: { _, _, _ in
                calls += 1
                if calls == 1 { return self.versionList(address, revision: 3) }
                return try await withCheckedThrowingContinuation { pending.append($0) }
            })
        await model.select(row)
        let slow = Task { await model.reloadSummaryVersions() }
        for _ in 0..<200 where pending.count < 1 { await Task.yield() }
        let fast = Task { await model.reloadSummaryVersions() }
        for _ in 0..<200 where pending.count < 2 { await Task.yield() }
        XCTAssertEqual(pending.count, 2)
        let fresh = String(repeating: "1", count: 64), old = String(repeating: "2", count: 64)
        pending[1].resume(returning: versionList(address, revision: 3, summaryDigest: fresh))
        await fast.value
        pending[0].resume(returning: versionList(address, revision: 3, summaryDigest: old))
        await slow.value
        XCTAssertEqual(model.summaryVersionList?.versions.first?.summaryDigest, fresh)
        XCTAssertFalse(model.isLoadingSummaryVersions)
    }

    /// Python compute_entry_digest of the assign_voice intent below (name stripped, absent ids as null).
    private let assignDigest = "d93e0adc6dcd3f1f02194db98e8ff8094c0168111e0eacdc0e0d1d2cf2380ebb"

    private func assignVoice(receipt overrides: [String: Any?]) async throws -> ScarecrowRecordingMutationReceipt {
        let bridge = SummaryVersionBridge()
        var receipt: [String: Any] = ["mutation_id": "m-assign", "session_id": "synthetic", "revision": 4,
            "source_sha256": input, "timestamp": 1_700_000_000.0, "ok": true,
            "action": "assign_voice", "request_digest": assignDigest]
        for (key, value) in overrides { receipt[key] = value }
        bridge.handler = { name, _, requestID in
            ScarecrowRecordingDocumentResponse(requestID: requestID, command: name, ok: true,
                state: "idle", payload: receipt, errorCode: nil, error: nil)
        }
        let client = ScarecrowRecordingDocumentClient(bridge: bridge, recordingsDirectory: URL(fileURLWithPath: "/synthetic"))
        return try await client.assignVoice(sessionID: "synthetic", runID: "run-1", segmentID: "seg-1",
            source: "mic", cluster: "SPEAKER_00", name: " Zoë / Ana ", expectedRevision: 3,
            sourceSHA256: input, mutationID: "m-assign")
    }

    func testAssignVoiceAcceptsMatchingReceipt() async throws {
        let receipt = try await assignVoice(receipt: [:])
        XCTAssertEqual(receipt.revision, 4)
        XCTAssertEqual(receipt.requestDigest, assignDigest)
    }

    func testAssignVoiceRejectsEachMismatchedReceiptField() async {
        let mismatches: [(String, [String: Any?])] = [
            ("revision", ["revision": 5]),
            ("stale revision", ["revision": 3]),
            ("source", ["source_sha256": String(repeating: "f", count: 64)]),
            ("digest", ["request_digest": String(repeating: "0", count: 64)]),
            ("missing digest", ["request_digest": nil]),
            ("receipt not ok", ["ok": false]),
            ("mutation", ["mutation_id": "other"]),
            ("session", ["session_id": "other"]),
        ]
        for (label, override) in mismatches {
            do {
                _ = try await assignVoice(receipt: override)
                XCTFail("A receipt with a mismatched \(label) must be rejected")
            } catch { XCTAssertEqual(error as? ScarecrowBridgeClientError, .invalidFrame, label) }
        }
    }
}

private func SHA256Digest(_ text: String) -> String {
    SHA256.hash(data: Data(text.utf8)).map { String(format: "%02x", $0) }.joined()
}
