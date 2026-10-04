import Foundation
import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowShipmentBlockerTests: XCTestCase {
    func testPairingRemovalCancelHasNoEffectsAndConfirmationInvokesOnce() {
        for action in [ScarecrowPairingRemoval.rePair, .forget] {
            var pending: ScarecrowPairingRemoval? = action
            var calls: [String] = []
            let rePair = { calls.append("forget"); calls.append("startPairing") }
            let forget = { calls.append("forget") }
            ScarecrowPairingRemoval.resolve(&pending, confirmed: false, rePair: rePair, forget: forget)
            XCTAssertNil(pending)
            XCTAssertEqual(calls, [])
            // A stale confirmation after Cancel must remain effect-free.
            ScarecrowPairingRemoval.resolve(&pending, confirmed: true, rePair: rePair, forget: forget)
            XCTAssertEqual(calls, [])
            pending = action
            ScarecrowPairingRemoval.resolve(&pending, confirmed: true, rePair: rePair, forget: forget)
            XCTAssertNil(pending)
            XCTAssertEqual(calls, action == .rePair ? ["forget", "startPairing"] : ["forget"])
            ScarecrowPairingRemoval.resolve(&pending, confirmed: true, rePair: rePair, forget: forget)
            XCTAssertEqual(calls, action == .rePair ? ["forget", "startPairing"] : ["forget"])
        }
    }

    func testPythonCanonicalGoldenUnicodeEditAndUndoDigests() throws {
        let edit = ScarecrowRecordingEntryEdit(entryID: "note_é", text: "Café e\u{0301} 😀 / \\\"",
            tag: "TASK", entryType: "note", elapsed: 0.1, source: "sidecar")
        XCTAssertEqual(try ScarecrowRecordingIntent.edit([edit], revision: 7, source: String(repeating: "a", count: 64), acknowledge: true),
            "3c31e9c854486f86b2d5c544b62747d99fb15711b84d78fb13ef1fbccdb82088")
        XCTAssertEqual(try ScarecrowRecordingIntent.undo(revision: 7, source: String(repeating: "a", count: 64)),
            "6238cf4fa42c0ca3c5f52879a74366f4654e98a366d5305e6b4129bb57af3d7d")
    }

    func testIntentChangesWithOperationGuardWordingAndAcknowledgement() throws {
        let edit = ScarecrowRecordingEntryEdit(entryID: "a", text: "one")
        let source = String(repeating: "a", count: 64)
        let base = try ScarecrowRecordingIntent.edit([edit], revision: 1, source: source)
        XCTAssertNotEqual(base, try ScarecrowRecordingIntent.edit([.init(entryID: "a", text: "two")], revision: 1, source: source))
        XCTAssertNotEqual(base, try ScarecrowRecordingIntent.edit([edit], revision: 2, source: source))
        XCTAssertNotEqual(base, try ScarecrowRecordingIntent.edit([edit], revision: 1, source: String(repeating: "b", count: 64)))
        XCTAssertNotEqual(base, try ScarecrowRecordingIntent.edit([edit], revision: 1, source: source, acknowledge: true))
        XCTAssertNotEqual(base, try ScarecrowRecordingIntent.undo(revision: 1, source: source))
    }

    func testLegacyOrWrongIntentCannotClearUnknownDraft() async {
        let row = ScarecrowRecordingDetailTests.row(), entry = ScarecrowRecordingDetailTests.entry()
        for intent in [nil, String(repeating: "b", count: 64)] as [String?] {
            var stored = ScarecrowRecordingDetailTests.document()
            var mutation = ""
            let model = ScarecrowRecordingDetailViewModel(load: { _ in stored }, edit: { _, id, _, _, _ in
                mutation = id
                throw ScarecrowBridgeClientError.unavailable("unknown")
            }, undo: { _, _, _ in throw ScarecrowBridgeClientError.invalidFrame })
            await model.select(row)
            model.setText("retained wording", entry: entry)
            await model.save()
            let receipt = ScarecrowRecordingMutationReceipt(mutationID: mutation, revision: 1,
                sourceSHA256: stored.sourceSHA256, timestamp: Date(), requestDigest: intent,
                sessionID: row.canonicalDirectoryName)
            stored = ScarecrowRecordingDetailTests.document(revision: 1, receipts: [receipt])
            await model.select(row)
            XCTAssertEqual(model.draft.texts[entry.id], "retained wording")
            XCTAssertEqual(model.draft.mutationID, mutation)
            XCTAssertFalse(model.canExport)
        }
    }

    func testClientUnknownOutcomeRequiresExactIntentDigest() async throws {
        let edit = ScarecrowRecordingEntryEdit(entryID: "e", expectedDigest: "d", text: "intended wording")
        let source = String(repeating: "a", count: 64)
        let expected = try ScarecrowRecordingIntent.edit([edit], revision: 0, source: source)
        let foreign = try ScarecrowRecordingIntent.undo(revision: 1, source: source)
        for digest in [nil, foreign, expected] as [String?] {
            let bridge = ShipmentReceiptBridge(source: source, receiptDigest: digest)
            let client = ScarecrowRecordingDocumentClient(bridge: bridge, recordingsDirectory: URL(fileURLWithPath: "/synthetic"))
            do {
                let receipt = try await client.applyEdits(sessionID: "synthetic", mutationID: "m",
                    expectedRevision: 0, expectedSourceSHA256: source, edits: [edit])
                XCTAssertEqual(digest, expected)
                XCTAssertEqual(receipt.requestDigest, expected)
            } catch { XCTAssertNotEqual(digest, expected) }
            XCTAssertEqual(bridge.commands, ["recording_edit", "recording_document"])
        }
    }

    func testReceiptDecoderPreservesOnlyValidOptionalDigest() throws {
        var payload: [String: Any] = ["mutation_id": "m", "session_id": "s", "revision": 1,
            "source_sha256": String(repeating: "a", count: 64), "ok": true, "timestamp": 1.0]
        XCTAssertNil(try XCTUnwrap(ScarecrowRecordingMutationReceipt.fromPayload(payload)).requestDigest)
        payload["request_digest"] = String(repeating: "b", count: 64)
        XCTAssertEqual(ScarecrowRecordingMutationReceipt.fromPayload(payload)?.requestDigest, String(repeating: "b", count: 64))
        payload["request_digest"] = "invalid"
        XCTAssertNil(ScarecrowRecordingMutationReceipt.fromPayload(payload))
    }
}

@MainActor
private final class ShipmentReceiptBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var commands: [String] = []
    let source: String
    let receiptDigest: String?
    init(source: String, receiptDigest: String?) { self.source = source; self.receiptDigest = receiptDigest }
    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {}
    func sendDocumentCommand(name: String, payload: [String: Any], requestID: String) async throws -> ScarecrowRecordingDocumentResponse {
        commands.append(name)
        if name != "recording_document" { throw ScarecrowBridgeClientError.unavailable("synthetic uncertain transport") }
        var receipt: [String: Any] = ["session_id": "synthetic", "mutation_id": "m", "revision": 1,
            "source_sha256": source, "timestamp": 1.0, "ok": true]
        if let receiptDigest { receipt["request_digest"] = receiptDigest }
        return .init(requestID: requestID, command: name, ok: true, state: "idle", payload: [
            "session_id": "synthetic", "source_sha256": source, "revision": 1,
            "has_conflict": false, "is_read_only": false, "has_more": false,
            "entries": [], "history": [], "receipts": [receipt], "summary_chunks": [],
            "retained_corrections": [], "summary_available": false])
    }
}
