import Foundation
import XCTest
import ScarecrowShared
@testable import ScarecrowMac

@MainActor
private final class MockDocumentBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var commandResponses: [String: ScarecrowRecordingDocumentResponse] = [:]
    var multiResponses: [String: [ScarecrowRecordingDocumentResponse]] = [:]
    var sentCommands: [(name: String, payload: [String: Any])] = []
    var isUnsupported: Bool = false
    var sendError: ScarecrowBridgeClientError?
    var timeoutCommands: Set<String> = []

    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {}

    func subscribeDocumentEvents(_ handler: @escaping @Sendable (ScarecrowRecordingDocumentResponse) -> Void) -> ScarecrowBridgeCancellable {
        return ScarecrowBridgeAnyCancellable {}
    }

    private func correlated(_ response: ScarecrowRecordingDocumentResponse, requestID: String) -> ScarecrowRecordingDocumentResponse {
        var payload = response.payloadDictionary
        if response.command == "recording_document" {
            for (key, value) in ["has_conflict": false, "is_read_only": false, "has_more": false,
                                 "entries": [], "history": [], "receipts": [], "summary_chunks": [],
                                 "retained_corrections": [], "summary_available": false] as [String: Any] {
                if payload[key] == nil { payload[key] = value }
            }
        }
        if response.command == "recording_edit" || response.command == "recording_undo" {
            payload["ok"] = payload["ok"] ?? true
            payload["timestamp"] = payload["timestamp"] ?? 1700001000.0
        }
        return ScarecrowRecordingDocumentResponse(requestID: requestID, command: response.command,
            ok: response.ok, state: response.state, payload: payload,
            errorCode: response.errorCode, error: response.error)
    }

    func sendDocumentCommand(name: String, payload: [String: Any], requestID: String) async throws -> ScarecrowRecordingDocumentResponse {
        if isUnsupported {
            throw ScarecrowBridgeClientError.unsupportedDocuments
        }
        sentCommands.append((name, payload))
        if let sendError { throw sendError }
        if timeoutCommands.contains(name) {
            return try await ScarecrowBridgeDocumentResponseAwaiter().wait(requestID: requestID, command: name, timeout: 0.01) {}
        }
        if var list = multiResponses[name], !list.isEmpty {
            let next = list.removeFirst()
            multiResponses[name] = list
            return correlated(next, requestID: requestID)
        }
        if let response = commandResponses[name] {
            return correlated(response, requestID: requestID)
        }
        return ScarecrowRecordingDocumentResponse(
            requestID: requestID,
            command: name,
            ok: true,
            state: "idle",
            payload: [:]
        )
    }
}

final class ScarecrowRecordingDocumentTests: XCTestCase {
    func testMalformedCapabilitiesAreNotOldPeerAbsence() {
        XCTAssertFalse(ScarecrowBridgeFrameParser.validatesHelloAcknowledgement(
            Data(#"{"protocol":"scarecrow.native.bridge","version":1,"type":"hello_ack","capabilities":"recording_documents"}"#.utf8)))
    }

    func testOutboundFrameLimitIncludesUTF8AndNewline() throws {
        let payload: [String: Any] = ["edits": [["text": String(repeating: "é", count: 140_000)]]]
        XCTAssertThrowsError(try ScarecrowBridgeFrameParser.documentCommand(
            "recording_edit", payload: payload, requestID: "oversized")) { error in
            XCTAssertEqual(error as? ScarecrowBridgeClientError,
                .commandFailed("Command exceeds the bridge frame capacity.", code: "document_capacity"))
        }
        let heartbeat = try ScarecrowBridgeFrameParser.heartbeat(requestID: "still-alive")
        XCTAssertLessThanOrEqual(heartbeat.count, 256 * 1024)
    }

    @MainActor
    func testDocumentAwaiterResolvesImmediateBusyAndShutdownByOriginalRequest() async throws {
        let awaiter = ScarecrowBridgeDocumentResponseAwaiter()
        for code in ["busy", "shutting_down"] {
            let requestID = "transport-\(code)"
            let frame = try JSONSerialization.data(withJSONObject: [
                "protocol": "scarecrow.native.bridge", "version": 1, "type": "response",
                "request_id": requestID, "command": "recording_edit", "state": "recording",
                "ok": false, "error_code": code, "error": "rejected", "payload": [:] as [String: Any],
            ])
            let response = try XCTUnwrap(ScarecrowBridgeFrameParser.parseDocumentResponse(frame))
            let resolved = try await awaiter.wait(requestID: requestID, command: "recording_edit", timeout: 0.1) {
                XCTAssertTrue(awaiter.resolve(response))
                XCTAssertFalse(awaiter.resolve(response), "terminal response must resolve only once")
            }
            XCTAssertEqual(resolved.errorCode, code)
            XCTAssertEqual(resolved.requestID, requestID)
        }
    }

    @MainActor
    func testOversizedDocumentEditNeverWritesAndHeartbeatRemainsConnected() async throws {
        let rig = BridgeLifecycleRig()
        let ack = Data(#"{"protocol":"scarecrow.native.bridge","version":1,"type":"hello_ack","owner_token":"bridge-test-owner","capabilities":["recording_documents"]}"#.utf8)
        let capture = Data(#"{"type":"event","event":"status","state":"recording","payload":{}}"#.utf8)
        let transport = BridgeTestTransport(clock: rig.clock, frames: [ack, capture], automaticHeartbeatResponses: 10_000)
        transport.yieldReads = true
        rig.transports = [transport]
        let client = rig.makeClient(heartbeatTimeout: 10)
        var connected = false
        var recording = false
        client.onConnectionState = { if $0 == .connected { connected = true } }
        client.onEvent = { if $0.state == .recording { recording = true } }
        await client.connect()
        defer { client.disconnect() }
        for _ in 0..<100 where !connected || !recording { await Task.yield() }
        XCTAssertTrue(connected)
        XCTAssertTrue(recording)
        let before = transport.writeCount
        do {
            _ = try await client.sendDocumentCommand(name: "recording_edit",
                payload: ["edits": [["text": String(repeating: "x", count: 300_000)]]], requestID: "oversized")
            XCTFail("oversized edit should reject locally")
        } catch let error as ScarecrowBridgeClientError {
            XCTAssertEqual(error, .commandFailed("Command exceeds the bridge frame capacity.", code: "document_capacity"))
        }
        XCTAssertEqual(transport.writeCount, before)
        for _ in 0..<100 where transport.writeCount == before { await Task.yield() }
        XCTAssertGreaterThan(transport.writeCount, before, "subsequent heartbeat remains writable")
        XCTAssertFalse(transport.isClosed)
        XCTAssertTrue(rig.children[0].isRunning)
        XCTAssertFalse(transport.writes.contains { data in
            (try? JSONSerialization.jsonObject(with: data) as? [String: Any])?["request_id"] as? String == "oversized"
        })
    }

    @MainActor
    func testConfirmedCapabilityAbsenceRejectsWithoutDocumentWrite() async throws {
        let rig = BridgeLifecycleRig()
        let transport = BridgeTestTransport(clock: rig.clock, frames: [BridgeLifecycleRig.ack], automaticHeartbeatResponses: 10_000)
        transport.yieldReads = true
        rig.transports = [transport]
        let client = rig.makeClient(heartbeatTimeout: 10)
        var connected = false
        client.onConnectionState = { if $0 == .connected { connected = true } }
        await client.connect()
        defer { client.disconnect() }
        for _ in 0..<100 where !connected { await Task.yield() }
        XCTAssertTrue(connected)
        let before = transport.writeCount
        do {
            _ = try await client.sendDocumentCommand(name: "recording_document", payload: ["session_id": "old-peer"], requestID: "unsupported")
            XCTFail("missing capability must reject without probing old runtime")
        } catch let error as ScarecrowBridgeClientError {
            XCTAssertEqual(error, .unsupportedDocuments)
        }
        XCTAssertEqual(transport.writeCount, before)
    }

    func testDocumentResponseParsingAndRoutingOutsideCaptureEvents() throws {
        let docFrame = try JSONSerialization.data(withJSONObject: [
            "protocol": ScarecrowBridgeFrameParser.protocolName,
            "version": ScarecrowBridgeFrameParser.version,
            "type": "response", "command": "recording_document",
            "request_id": "req_doc_1", "ok": true, "state": "idle",
            "payload": ["session_id": "s1", "revision": 0],
        ])
        XCTAssertTrue(ScarecrowBridgeFrameParser.isDocumentReply(["type": "response", "command": "recording_document"]))
        let docResp = try XCTUnwrap(ScarecrowBridgeFrameParser.parseDocumentResponse(docFrame))
        XCTAssertEqual(docResp.command, "recording_document")
        XCTAssertEqual(docResp.requestID, "req_doc_1")
        XCTAssertTrue(docResp.ok)

        let event = try ScarecrowBridgeFrameParser.parse(docFrame)
        XCTAssertNil(event)
    }

    @MainActor
    func testTimedOutMutationReconcilesExactDurableReceiptForEditAndUndo() async throws {
        for command in ["recording_edit", "recording_undo"] {
            let bridge = MockDocumentBridge()
            bridge.timeoutCommands = [command]
            let action = command == "recording_edit" ? "edit" : "undo"
            let intent = command == "recording_edit"
                ? try ScarecrowRecordingIntent.edit([], revision: 0, source: "sha")
                : try ScarecrowRecordingIntent.undo(revision: 0, source: "sha")
            bridge.commandResponses["recording_document"] = .init(
                requestID: "read", command: "recording_document", ok: true,
                state: "idle", payload: [
                    "session_id": "session", "source_sha256": "sha", "revision": 1,
                    "receipts": [["session_id": "session", "source_sha256": "sha",
                                  "mutation_id": "same-mutation", "revision": 1,
                                  "action": action, "request_digest": intent, "ok": true, "timestamp": 1700001000.0]],
                ])
            let client = ScarecrowRecordingDocumentClient(bridge: bridge,
                recordingsDirectory: FileManager.default.temporaryDirectory)
            let receipt: ScarecrowRecordingMutationReceipt
            if command == "recording_edit" {
                receipt = try await client.applyEdits(sessionID: "session", mutationID: "same-mutation",
                    expectedRevision: 0, expectedSourceSHA256: "sha", edits: [])
            } else {
                receipt = try await client.undo(sessionID: "session", mutationID: "same-mutation",
                    expectedRevision: 0, expectedSourceSHA256: "sha")
            }
            XCTAssertEqual(receipt.mutationID, "same-mutation")
            XCTAssertEqual(receipt.revision, 1)
            XCTAssertEqual(bridge.sentCommands.map(\.name), [command, "recording_document"])
        }
    }

    @MainActor
    func testNewPeerCapacityValidationAndUnknownCommandStayCodedFailures() async {
        for code in ["document_capacity", "document_validation", "invalid_command"] {
            let bridge = MockDocumentBridge()
            bridge.commandResponses["recording_document"] = .init(
                requestID: "correlated", command: "recording_document", ok: false,
                state: "recording", payload: [:], errorCode: code, error: "rejected")
            let client = ScarecrowRecordingDocumentClient(bridge: bridge,
                recordingsDirectory: FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString))
            do {
                _ = try await client.loadDocument(sessionID: "session")
                XCTFail("new-peer errors must be surfaced")
            } catch let error as ScarecrowBridgeClientError {
                XCTAssertEqual(error, .commandFailed("rejected", code: code))
            } catch { XCTFail("unexpected fallback or error: \(error)") }
            XCTAssertEqual(bridge.sentCommands.count, 1)
        }
    }

    @MainActor
    func testDisconnectedPeerDoesNotSelectLegacyFallback() async {
        let bridge = MockDocumentBridge()
        bridge.sendError = .unavailable("connection lost")
        let client = ScarecrowRecordingDocumentClient(bridge: bridge,
            recordingsDirectory: FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString))
        do {
            _ = try await client.loadDocument(sessionID: "session")
            XCTFail("disconnection should remain unavailable")
        } catch let error as ScarecrowBridgeClientError {
            XCTAssertEqual(error, .unavailable("connection lost"))
        } catch { XCTFail("unexpected local fallback: \(error)") }
    }

    @MainActor
    func testDefinitiveLocalCapacityRejectionDoesNotReconcileMutation() async {
        let bridge = MockDocumentBridge()
        bridge.sendError = .commandFailed("frame too large", code: "document_capacity")
        let client = ScarecrowRecordingDocumentClient(bridge: bridge,
            recordingsDirectory: FileManager.default.temporaryDirectory)
        do {
            _ = try await client.applyEdits(sessionID: "session", mutationID: "mutation",
                expectedRevision: 0, expectedSourceSHA256: "sha", edits: [])
            XCTFail("local rejection must surface directly")
        } catch let error as ScarecrowBridgeClientError {
            XCTAssertEqual(error, .commandFailed("frame too large", code: "document_capacity"))
        } catch { XCTFail("unexpected error: \(error)") }
        XCTAssertEqual(bridge.sentCommands.map(\.name), ["recording_edit"])
    }

    func testDocumentDecodingFromPayload() throws {
        let payload: [String: Any] = [
            "session_id": "session_123",
            "revision": 2,
            "source_sha256": "abc123sha",
            "has_more": false,
            "has_conflict": false, "is_read_only": false, "receipts": [],
            "summary_chunks": [], "retained_corrections": [], "summary_available": false,
            "entries": [
                [
                    "entry_id": "e_0",
                    "line_number": 0,
                    "entry_digest": "dig_0",
                    "text": "Corrected line text.",
                    "speaker": "SPEAKER_01",
                    "start": 0.0,
                    "end": 2.5,
                    "is_corrected": true,
                    "original_text": "Original raw line text.",
                ],
            ],
            "history": [
                [
                    "mutation_id": "mut_1",
                    "action": "edit",
                    "revision": 1,
                    "timestamp": 1700000000.0,
                    "edits_count": 1,
                ],
            ],
        ]

        let doc = try XCTUnwrap(ScarecrowRecordingDocument.fromPayload(payload))
        XCTAssertEqual(doc.sessionID, "session_123")
        XCTAssertEqual(doc.revision, 2)
        XCTAssertEqual(doc.sourceSHA256, "abc123sha")
        XCTAssertFalse(doc.hasMore)
        XCTAssertEqual(doc.entries.count, 1)
        XCTAssertNil(doc.entries[0].words) // Legacy documents remain valid without word timing.

        let entry = doc.entries[0]
        XCTAssertEqual(entry.entryID, "e_0")
        XCTAssertEqual(entry.lineNumber, 0)
        XCTAssertEqual(entry.entryDigest, "dig_0")
        XCTAssertEqual(entry.text, "Corrected line text.")
        XCTAssertEqual(entry.speaker, "SPEAKER_01")
        XCTAssertTrue(entry.isCorrected)
        XCTAssertEqual(entry.originalText, "Original raw line text.")

        XCTAssertEqual(doc.history.count, 1)
        XCTAssertEqual(doc.history[0].mutationID, "mut_1")
        XCTAssertEqual(doc.history[0].action, "edit")
    }

    @MainActor
    func testCompatibilityMarkerSurvivesClientAggregationAndDisablesMutations() async throws {
        let bridge = MockDocumentBridge()
        let marker = "correction-state-unavailable: unsupported document schema 3; history incomplete; unverified imported recording"
        bridge.commandResponses["recording_document"] = ScarecrowRecordingDocumentResponse(
            requestID: "synthetic", command: "recording_document", ok: true, state: "idle",
            payload: ["session_id": "synthetic", "source_sha256": "sha", "revision": 7,
                "is_read_only": true, "conflict_reason": marker,
                "entries": [["entry_id": "raw", "line_index": 0, "source_digest": "digest",
                    "text": "Immutable original", "original_text": "Immutable original"]],
                "summary_available": true, "summary_chunks": ["Original summary"]])
        let client = ScarecrowRecordingDocumentClient(bridge: bridge,
            recordingsDirectory: URL(fileURLWithPath: "/synthetic"))
        let doc = try await client.loadDocument(sessionID: "synthetic")
        XCTAssertFalse(doc.correctionStateAvailable)
        XCTAssertFalse(doc.historyComplete)
        XCTAssertTrue(doc.isReadOnly)
        XCTAssertEqual(doc.entries.first?.text, "Immutable original")
        XCTAssertEqual(doc.summaryText, "Original summary")
        XCTAssertFalse(doc.hasConflict)
        XCTAssertEqual(ScarecrowRecordingDetailView.protectionReason(doc), marker)
        XCTAssertEqual(doc.correctedText, "")
        var mutations = 0
        let model = ScarecrowRecordingDetailViewModel(load: { _ in doc },
            edit: { _, _, _, _, _ in mutations += 1; throw ScarecrowBridgeClientError.invalidFrame },
            undo: { _, _, _ in mutations += 1; throw ScarecrowBridgeClientError.invalidFrame })
        let row = ScarecrowMacRecordingRow(id: "synthetic", canonicalDirectoryName: "synthetic",
            recordedAt: Date(timeIntervalSince1970: 0), source: .local, byteCount: 120,
            location: .mac, transferBadge: nil, enabledActions: [],
            audioURL: URL(fileURLWithPath: "/synthetic/audio.wav"), processingState: .complete)
        await model.select(row)
        XCTAssertFalse(model.canEdit)
        XCTAssertFalse(model.canExport)
        XCTAssertFalse(model.canRetrySave)
        model.setText("Never apply", entry: try XCTUnwrap(doc.entries.first))
        model.setNote("Never add")
        await model.save()
        await model.undo()
        XCTAssertFalse(model.hasDraft)
        XCTAssertEqual(mutations, 0)

        // A pending save must also lose its retry action after compatibility reload.
        let editable = ScarecrowRecordingDocument(sessionID: "synthetic", sourceSHA256: "sha",
            revision: 7, entries: doc.entries)
        var compatibilityReload = false
        let pending = ScarecrowRecordingDetailViewModel(load: { _ in compatibilityReload ? doc : editable },
            edit: { _, _, _, _, _ in mutations += 1; throw ScarecrowBridgeClientError.invalidFrame },
            undo: { _, _, _ in mutations += 1; throw ScarecrowBridgeClientError.invalidFrame })
        await pending.select(row)
        pending.setText("Retained draft", entry: try XCTUnwrap(doc.entries.first))
        await pending.save()
        XCTAssertTrue(pending.canRetrySave)
        compatibilityReload = true
        await pending.select(row)
        XCTAssertTrue(pending.hasDraft)
        XCTAssertFalse(pending.canRetrySave)
        await pending.retrySave()
        XCTAssertEqual(mutations, 1)
    }

    @MainActor
    func testUnknownHistoryWireVersionIsIncompleteReadOnly() async throws {
        let rows: [[String: Any]] = [
            ["entry_id": "edited", "line_index": 0, "source_digest": "a", "text": "Correction",
             "original_text": "Original", "is_modified": true, "speaker": "Effective speaker"],
            ["entry_id": "deleted", "line_index": 1, "source_digest": "b", "text": "Deleted correction",
             "original_text": "Deleted original", "is_deleted": true, "tag": "TASK", "annotation_id": "effective"],
            ["entry_id": "added", "line_index": -1, "source_digest": "", "text": "Addition",
             "original_text": "", "is_sidecar_addition": true],
            ["entry_id": "unproven", "line_index": 2, "source_digest": "c", "text": "Unproven correction"]]
        XCTAssertEqual(ScarecrowRecordingEntry.fromDictionary(rows[3])?.originalText, "Unproven correction")
        let protection = "correction-state-unavailable: prior marker; unverified imported recording"
        var payload: [String: Any] = ["session_id": "synthetic", "source_sha256": "sha",
            "revision": 7, "has_conflict": false, "is_read_only": false, "has_more": false,
            "entries": rows, "history": [], "receipts": [], "retained_corrections": [],
            "summary_chunks": ["Original summary"], "summary_available": true]
        let supported = try XCTUnwrap(ScarecrowRecordingDocument.fromPayload(payload))
        XCTAssertEqual(supported.entries.map(\.text), rows.map { $0["text"] as! String })
        XCTAssertTrue(supported.entries[0].isModified)
        XCTAssertTrue(supported.entries[1].isDeleted)
        XCTAssertTrue(supported.entries[2].isSidecarAddition)
        XCTAssertEqual(supported.entries[0].speaker, "Effective speaker")
        XCTAssertTrue(supported.historyComplete)
        payload["conflict_reason"] = protection
        for entryVersion in [false, true] {
            payload["history_version"] = entryVersion ? 1 : 3
            payload["history"] = entryVersion ? [["version": 2, "opaque": "future"]] : []
            let doc = try XCTUnwrap(ScarecrowRecordingDocument.fromPayload(payload))
            XCTAssertTrue(doc.isReadOnly)
            XCTAssertFalse(doc.historyComplete)
            XCTAssertEqual(doc.history, [])
            XCTAssertEqual(doc.entries.map(\.text), ["Original", "Deleted original"])
            XCTAssertTrue(doc.entries.allSatisfy { !$0.isModified && !$0.isDeleted && !$0.isSidecarAddition })
            XCTAssertTrue(doc.entries.allSatisfy { $0.speaker == nil && $0.annotationID == nil && $0.tag == nil })
            XCTAssertEqual(doc.correctedText, "")
            XCTAssertFalse(doc.hasConflict)
            let banner = try XCTUnwrap(ScarecrowRecordingDetailView.protectionReason(doc))
            XCTAssertTrue(banner.hasPrefix(protection))
            XCTAssertTrue(banner.contains("original source unavailable"))
        }
        payload["conflict_reason"] = "unverified imported recording"
        let protected = try XCTUnwrap(ScarecrowRecordingDocument.fromPayload(payload))
        XCTAssertTrue(protected.conflictReason?.hasSuffix("unverified imported recording") == true)
        payload["conflict_reason"] = protection
        // Both pages carry the same history envelope; filtering must not alter cursors/reasons.
        payload["history_version"] = 3; payload["history"] = []
        payload["entries"] = Array(rows.prefix(2)); payload["has_more"] = true; payload["next_cursor"] = 2
        let bridge = MockDocumentBridge()
        let first = ScarecrowRecordingDocumentResponse(requestID: "first", command: "recording_document", ok: true, state: "idle", payload: payload)
        payload["entries"] = Array(rows.suffix(2)); payload["has_more"] = false; payload["next_cursor"] = NSNull()
        payload["summary_chunks"] = []
        bridge.multiResponses["recording_document"] = [first, .init(requestID: "last", command: "recording_document", ok: true, state: "idle", payload: payload)]
        let client = ScarecrowRecordingDocumentClient(bridge: bridge, recordingsDirectory: URL(fileURLWithPath: "/synthetic"))
        let aggregated = try await client.loadDocument(sessionID: "synthetic")
        XCTAssertEqual(aggregated.entries.map(\.text), ["Original", "Deleted original"])
        XCTAssertEqual(aggregated.summaryText, "Original summary")
        XCTAssertEqual(bridge.sentCommands.count, 2)
        let model = ScarecrowRecordingDetailViewModel(load: { _ in aggregated },
            edit: { _, _, _, _, _ in XCTFail("Unexpected edit"); throw ScarecrowBridgeClientError.invalidFrame },
            undo: { _, _, _ in XCTFail("Unexpected undo"); throw ScarecrowBridgeClientError.invalidFrame })
        let row = ScarecrowMacRecordingRow(id: "synthetic", canonicalDirectoryName: "synthetic",
            recordedAt: Date(), source: .local, byteCount: 0, location: .mac, transferBadge: nil,
            enabledActions: [], audioURL: URL(fileURLWithPath: "/synthetic/audio.wav"), processingState: .complete)
        await model.select(row)
        XCTAssertFalse(model.canEdit); XCTAssertFalse(model.canExport); XCTAssertFalse(model.canRetrySave)
        model.setText("Never apply", entry: aggregated.entries[0]); model.setNote("Never add")
        await model.save(); await model.undo(); await model.retrySave()
        XCTAssertFalse(model.hasDraft)
        XCTAssertThrowsError(try model.exportText(to: URL(fileURLWithPath: "/synthetic/forbidden.txt")))
        payload["history_version"] = true
        XCTAssertNil(ScarecrowRecordingDocument.fromPayload(payload))
        payload["history_version"] = "2"
        XCTAssertNil(ScarecrowRecordingDocument.fromPayload(payload))
    }

    func testMutationReceiptDecoding() throws {
        let payload: [String: Any] = [
            "session_id": "session_456",
            "mutation_id": "mut_abc",
            "revision": 3,
            "action": "edit",
            "source_sha256": "sha_456",
            "timestamp": 1700001000.0, "ok": true,
        ]
        let receipt = try XCTUnwrap(ScarecrowRecordingMutationReceipt.fromPayload(payload))
        XCTAssertEqual(receipt.sessionID, "session_456")
        XCTAssertEqual(receipt.mutationID, "mut_abc")
        XCTAssertEqual(receipt.revision, 3)
        XCTAssertEqual(receipt.action, "edit")
        XCTAssertEqual(receipt.sourceSHA256, "sha_456")
    }

    func testSearchPageDecoding() throws {
        let payload: [String: Any] = [
            "results": [
                [
                    "address": "session_s1", "session_id": "session_s1",
                    "snippet": "found matching snippet here",
                    "match_count": 1,
                    "revision": 0,
                ],
            ],
            "next_cursor": "cursor_token_123",
            "has_more": true,
            "incomplete": false,
        ]
        let page = try XCTUnwrap(ScarecrowRecordingSearchPage.fromPayload(payload))
        XCTAssertEqual(page.results.count, 1)
        XCTAssertEqual(page.results[0].sessionID, "session_s1")
        XCTAssertEqual(page.results[0].snippet, "found matching snippet here")
        XCTAssertEqual(page.nextCursor, "cursor_token_123")
        XCTAssertTrue(page.isComplete)
    }

    // These JSON fields match RecordingSearchPage.to_dict and RecordingSearchResult.to_dict.
    private func searchPayload(_ json: String) throws -> [String: Any] {
        try XCTUnwrap(JSONSerialization.jsonObject(with: Data(json.utf8)) as? [String: Any])
    }

    func testSearchValidEmptyAndIncompletePages() throws {
        let empty = try searchPayload(#"{"results":[],"next_cursor":null,"has_more":false,"incomplete":false}"#)
        let page = try XCTUnwrap(ScarecrowRecordingSearchPage.fromPayload(empty))
        XCTAssertTrue(page.results.isEmpty)
        XCTAssertTrue(page.isComplete)
        XCTAssertNil(page.nextCursor)
        var incomplete = empty
        incomplete["incomplete"] = true
        XCTAssertFalse(try XCTUnwrap(ScarecrowRecordingSearchPage.fromPayload(incomplete)).isComplete)
    }

    func testSearchRejectsMalformedRowsWithoutDroppingMatches() throws {
        let good = try searchPayload(#"{"address":"s1","session_id":"s1","snippet":"match","match_count":2,"revision":1}"#)
        let base = try searchPayload(#"{"results":[],"next_cursor":null,"has_more":false,"incomplete":false}"#)
        var payload = base
        payload["results"] = [good, ["address": "malformed"]]
        XCTAssertNil(ScarecrowRecordingSearchPage.fromPayload(payload))
        for field in ["address", "session_id", "snippet", "match_count", "revision"] {
            var row = good
            row.removeValue(forKey: field)
            payload["results"] = [row]
            XCTAssertNil(ScarecrowRecordingSearchPage.fromPayload(payload), field)
        }
        for field in ["revision", "match_count"] {
            for value in [1.5, true, "1", NSNull()] as [Any] {
                var row = good
                row[field] = value
                payload["results"] = [row]
                XCTAssertNil(ScarecrowRecordingSearchPage.fromPayload(payload), field)
            }
        }
        var mismatch = good
        mismatch["session_id"] = "other"
        payload["results"] = [mismatch]
        XCTAssertNil(ScarecrowRecordingSearchPage.fromPayload(payload))
    }

    func testSearchRejectsMissingOrMalformedPageMetadata() throws {
        let base = try searchPayload(#"{"results":[],"next_cursor":null,"has_more":false,"incomplete":false}"#)
        for field in ["results", "has_more", "incomplete", "next_cursor"] {
            var payload = base
            payload.removeValue(forKey: field)
            XCTAssertNil(ScarecrowRecordingSearchPage.fromPayload(payload), field)
        }
        for field in ["has_more", "incomplete"] {
            for value in [0, 1.5, "false", NSNull()] as [Any] {
                var payload = base
                payload[field] = value
                XCTAssertNil(ScarecrowRecordingSearchPage.fromPayload(payload), field)
            }
        }
        var alias = base
        alias.removeValue(forKey: "incomplete")
        alias["is_complete"] = true
        XCTAssertNil(ScarecrowRecordingSearchPage.fromPayload(alias))
        var wrongResults = base
        wrongResults["results"] = ["malformed"]
        XCTAssertNil(ScarecrowRecordingSearchPage.fromPayload(wrongResults))
    }

    func testSearchCursorTypesAndContinuationConsistency() throws {
        let base = try searchPayload(#"{"results":[],"next_cursor":null,"has_more":false,"incomplete":false}"#)
        for value in ["cursor", "", 1, 1.5, true] as [Any] {
            var payload = base
            payload["next_cursor"] = value
            XCTAssertNil(ScarecrowRecordingSearchPage.fromPayload(payload))
        }
        for value in [NSNull(), "", 1, 1.5, true] as [Any] {
            var payload = base
            payload["has_more"] = true
            payload["next_cursor"] = value
            XCTAssertNil(ScarecrowRecordingSearchPage.fromPayload(payload))
        }
        var continuation = base
        continuation["has_more"] = true
        continuation["incomplete"] = true
        continuation["next_cursor"] = "opaque-cursor"
        let page = try XCTUnwrap(ScarecrowRecordingSearchPage.fromPayload(continuation))
        XCTAssertTrue(page.hasMore)
        XCTAssertFalse(page.isComplete)
    }

    @MainActor
    func testSearchClientSurfacesMalformedSuccessAsInvalidFrame() async throws {
        let bridge = MockDocumentBridge()
        bridge.commandResponses["recording_search"] = .init(requestID: "fixture",
            command: "recording_search", ok: true, state: "idle",
            payload: ["results": [], "next_cursor": NSNull(), "has_more": false])
        let client = ScarecrowRecordingDocumentClient(bridge: bridge,
            recordingsDirectory: FileManager.default.temporaryDirectory)
        do {
            _ = try await client.search(query: "term")
            XCTFail("Missing completeness metadata must not become a successful no-match result")
        } catch let error as ScarecrowBridgeClientError {
            XCTAssertEqual(error, .invalidFrame)
        }
        bridge.commandResponses["recording_search"] = .init(requestID: "fixture",
            command: "recording_search", ok: true, state: "idle",
            payload: ["results": [], "next_cursor": NSNull(), "has_more": false, "incomplete": false])
        let page = try await client.search(query: "term")
        XCTAssertTrue(page.results.isEmpty)
        XCTAssertTrue(page.isComplete)
    }

    @MainActor
    func testLoadDocumentClientOperation() async throws {
        let bridge = MockDocumentBridge()
        bridge.commandResponses["recording_document"] = ScarecrowRecordingDocumentResponse(
            requestID: "r1",
            command: "recording_document",
            ok: true,
            state: "idle",
            payload: [
                "session_id": "sess_test",
                "revision": 0,
                "source_sha256": "sha0",
                "entries": [
                    [
                        "entry_id": "e0",
                        "line_number": 0,
                        "entry_digest": "d0",
                        "text": "Hello test.",
                        "is_corrected": false,
                    ],
                ],
                "history": [],
            ]
        )

        let client = ScarecrowRecordingDocumentClient(bridge: bridge, recordingsDirectory: URL(fileURLWithPath: "/tmp"))
        let doc = try await client.loadDocument(sessionID: "sess_test")

        XCTAssertEqual(doc.sessionID, "sess_test")
        XCTAssertEqual(doc.entries.count, 1)
        XCTAssertEqual(bridge.sentCommands.count, 1)
        XCTAssertEqual(bridge.sentCommands[0].name, "recording_document")
    }

    @MainActor
    func testMultiPageAggregation() async throws {
        let bridge = MockDocumentBridge()
        let page1 = ScarecrowRecordingDocumentResponse(
            requestID: "p1",
            command: "recording_document",
            ok: true,
            state: "idle",
            payload: [
                "session_id": "sess_multi",
                "revision": 1,
                "source_sha256": "sha_multi",
                "entries": [
                    ["entry_id": "e0", "line_index": 0, "source_digest": "d0", "text": "Sentence 0."],
                ],
                "has_more": true,
                "next_cursor": 1,
            ]
        )
        let page2 = ScarecrowRecordingDocumentResponse(
            requestID: "p2",
            command: "recording_document",
            ok: true,
            state: "idle",
            payload: [
                "session_id": "sess_multi",
                "revision": 1,
                "source_sha256": "sha_multi",
                "entries": [
                    ["entry_id": "e1", "line_index": 1, "source_digest": "d1", "text": "Sentence 1."],
                ],
                "has_more": false,
                "next_cursor": NSNull(),
            ]
        )
        bridge.multiResponses["recording_document"] = [page1, page2]

        let client = ScarecrowRecordingDocumentClient(bridge: bridge, recordingsDirectory: URL(fileURLWithPath: "/tmp"))
        let doc = try await client.loadDocument(sessionID: "sess_multi")

        XCTAssertEqual(doc.sessionID, "sess_multi")
        XCTAssertEqual(doc.entries.count, 2)
        XCTAssertEqual(doc.entries[0].text, "Sentence 0.")
        XCTAssertEqual(doc.entries[1].text, "Sentence 1.")
        XCTAssertEqual(bridge.sentCommands.count, 2)
    }

    @MainActor
    func testApplyEditsAndUndoClientOperations() async throws {
        let bridge = MockDocumentBridge()
        bridge.commandResponses["recording_edit"] = ScarecrowRecordingDocumentResponse(
            requestID: "r_edit",
            command: "recording_edit",
            ok: true,
            state: "idle",
            payload: [
                "session_id": "sess_edit",
                "mutation_id": "m1",
                "revision": 1,
                "source_sha256": "sha_expected",
                "action": "edit",
                "request_digest": try ScarecrowRecordingIntent.edit([
                    .init(entryID: "e0", expectedDigest: "d0", text: "New text")], revision: 0, source: "sha_expected"),
            ]
        )
        bridge.commandResponses["recording_undo"] = ScarecrowRecordingDocumentResponse(
            requestID: "r_undo",
            command: "recording_undo",
            ok: true,
            state: "idle",
            payload: [
                "session_id": "sess_edit",
                "mutation_id": "m2",
                "revision": 2,
                "source_sha256": "sha_expected",
                "action": "undo",
                "request_digest": try ScarecrowRecordingIntent.undo(revision: 1, source: "sha_expected"),
            ]
        )

        let client = ScarecrowRecordingDocumentClient(bridge: bridge, recordingsDirectory: URL(fileURLWithPath: "/tmp"))
        let receipt = try await client.applyEdits(
            sessionID: "sess_edit",
            mutationID: "m1",
            expectedRevision: 0,
            expectedSourceSHA256: "sha_expected",
            edits: [
                ScarecrowRecordingEntryEdit(entryID: "e0", expectedDigest: "d0", text: "New text")
            ]
        )
        XCTAssertEqual(receipt.revision, 1)

        let undoReceipt = try await client.undo(
            sessionID: "sess_edit",
            mutationID: "m2",
            expectedRevision: 1,
            expectedSourceSHA256: "sha_expected"
        )
        XCTAssertEqual(undoReceipt.revision, 2)
    }

    @MainActor
    func testUnsupportedPeerFallsBackToReadOnlyDocument() async throws {
        let tmpDir = FileManager.default.temporaryDirectory.appendingPathComponent("scarecrow_test_\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: tmpDir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: tmpDir) }

        let sessDir = tmpDir.appendingPathComponent("session_fallback")
        try FileManager.default.createDirectory(at: sessDir, withIntermediateDirectories: true)

        let transcriptLine = #"{"type":"transcript","text":"Fallback raw line.","speaker":"SPEAKER_00","source":"mic","elapsed":0.0}"# + "\n"
        try transcriptLine.write(to: sessDir.appendingPathComponent("transcript.jsonl"), atomically: true, encoding: .utf8)
        try "Fallback summary.".write(to: sessDir.appendingPathComponent("summary.md"), atomically: true, encoding: .utf8)

        let bridge = MockDocumentBridge()
        bridge.isUnsupported = true

        let client = ScarecrowRecordingDocumentClient(bridge: bridge, recordingsDirectory: tmpDir)
        let doc = try await client.loadDocument(sessionID: "session_fallback")

        XCTAssertEqual(doc.sessionID, "session_fallback")
        XCTAssertEqual(doc.revision, 0)
        XCTAssertEqual(doc.entries.count, 1)
        let entry = try XCTUnwrap(doc.entries.first)
        XCTAssertEqual(entry.text, "Fallback raw line.")
        XCTAssertFalse(entry.isCorrected)
        XCTAssertTrue(doc.isReadOnly)
    }

    @MainActor
    func testUnsupportedPeerRejectsFallbackWhenSidecarExists() async throws {
        let tmpDir = FileManager.default.temporaryDirectory.appendingPathComponent("scarecrow_test_\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: tmpDir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: tmpDir) }

        let sessDir = tmpDir.appendingPathComponent("session_with_sidecar")
        try FileManager.default.createDirectory(at: sessDir, withIntermediateDirectories: true)

        let transcriptLine = #"{"type":"transcript","text":"Fallback raw line.","speaker":"SPEAKER_00","source":"mic","elapsed":0.0}"# + "\n"
        try transcriptLine.write(to: sessDir.appendingPathComponent("transcript.jsonl"), atomically: true, encoding: .utf8)
        try "{}".write(to: sessDir.appendingPathComponent("recording_document.json"), atomically: true, encoding: .utf8)

        let bridge = MockDocumentBridge()
        bridge.isUnsupported = true

        let client = ScarecrowRecordingDocumentClient(bridge: bridge, recordingsDirectory: tmpDir)
        do {
            _ = try await client.loadDocument(sessionID: "session_with_sidecar")
            XCTFail("Expected loadDocument to throw unavailable when sidecar exists")
        } catch let error as ScarecrowBridgeClientError {
            if case .unavailable = error {
                // Expected rejection
            } else {
                XCTFail("Unexpected error type: \(error)")
            }
        }
    }
}
