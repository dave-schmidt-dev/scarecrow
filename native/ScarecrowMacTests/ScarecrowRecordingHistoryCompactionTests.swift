import AppKit
import Foundation
import SwiftUI
import XCTest
import ScarecrowShared
@testable import ScarecrowMac

@MainActor
private final class HistoryBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var pages: [[String: Any]] = []
    var sent: [[String: Any]] = []
    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {}
    func subscribeDocumentEvents(_ handler: @escaping @Sendable (ScarecrowRecordingDocumentResponse) -> Void) -> ScarecrowBridgeCancellable {
        ScarecrowBridgeAnyCancellable {}
    }
    func sendDocumentCommand(name: String, payload: [String: Any], requestID: String) async throws -> ScarecrowRecordingDocumentResponse {
        sent.append(payload)
        return .init(requestID: requestID, command: name, ok: true, state: "idle", payload: pages.removeFirst())
    }
}

final class ScarecrowRecordingHistoryCompactionTests: XCTestCase {
    private func metadata(base: Int = 500, count: Int = 2) -> [String: Any] {
        ["version": 2, "base_revision": base, "earliest_undoable_revision": base,
         "retained_count": count, "retained_bytes": 4096, "horizon_shortened": true,
         "older_history_compacted": base > 0]
    }
    private func payload() -> [String: Any] {
        ["session_id": "synthetic", "source_sha256": "source", "revision": 502,
         "entries": [], "history": [
            ["revision": 501, "timestamp": 1.0, "mutation_id": "edit", "action": "edit"],
            ["revision": 502, "timestamp": 2.0, "mutation_id": "undo", "action": "undo", "reverted_revision": 500]],
         "receipts": [], "retained_corrections": [], "summary_chunks": [],
         "summary_available": false, "has_more": false, "has_conflict": false,
         "is_read_only": false, "history_version": 2, "history_metadata": metadata()]
    }

    func testBoundedVersionTwoMetadataAndDisplayableOperations() throws {
        let doc = try XCTUnwrap(ScarecrowRecordingDocument.fromPayload(payload()))
        let horizon = try XCTUnwrap(doc.historyMetadata)
        XCTAssertEqual(horizon.baseRevision, 500)
        XCTAssertEqual(horizon.earliestUndoableRevision, 500)
        XCTAssertEqual(horizon.retainedCount, 2)
        XCTAssertTrue(horizon.horizonShortened)
        XCTAssertTrue(doc.historyComplete)
        XCTAssertFalse(doc.isReadOnly)
        XCTAssertEqual(doc.history.map(\.revision), [501, 502])
        XCTAssertTrue(horizon.statusText.contains("Older history compacted"))
        XCTAssertTrue(horizon.statusText.contains("Undo horizon shortened"))
    }

    @MainActor
    func testHistoryButtonShowsAndHidesEmptyHistoryBesideRecordingControls() async throws {
        let row = ScarecrowRecordingDetailTests.row()
        let model = ScarecrowRecordingDetailTests.model(ScarecrowRecordingDetailTests.document(row))
        await model.select(row)
        let host = NSHostingView(rootView: ScarecrowRecordingDetailView(detail: model, back: {}, recover: { _ in }))
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 900, height: 600),
                              styleMask: [.titled], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        defer {
            window.contentView = nil
            window.close()
        }
        ScarecrowHostingAccessibility.enable(for: self)
        let element = await ScarecrowHostingAccessibility.element("scarecrow.recording.history.open", in: host)
        XCTAssertEqual(ScarecrowHostingAccessibility.performPress(try XCTUnwrap(element)), true)
        await ScarecrowHostingAccessibility.drain(host)
        XCTAssertTrue(ScarecrowHostingAccessibility.text(in: host).contains("No saved changes."))
        let button = await ScarecrowHostingAccessibility.element("scarecrow.recording.history.open", in: host)
        XCTAssertEqual(ScarecrowHostingAccessibility.performPress(try XCTUnwrap(button)), true)
        await ScarecrowHostingAccessibility.drain(host)
        XCTAssertFalse(ScarecrowHostingAccessibility.text(in: host).contains("No saved changes."))
    }

    func testMalformedRecognizedMetadataIsRejected() {
        for (field, value) in [("base_revision", true), ("retained_count", 101),
                               ("retained_bytes", 2 * 1024 * 1024 + 1),
                               ("earliest_undoable_revision", 499),
                               ("horizon_shortened", 1), ("older_history_compacted", false)] as [(String, Any)] {
            var input = payload(), horizon = metadata()
            horizon[field] = value; input["history_metadata"] = horizon
            XCTAssertNil(ScarecrowRecordingDocument.fromPayload(input), field)
        }
    }

    func testUnknownWireVersionRemainsReadOnlyAndIncomplete() throws {
        var input = payload()
        input["history_version"] = 3
        let doc = try XCTUnwrap(ScarecrowRecordingDocument.fromPayload(input))
        XCTAssertTrue(doc.isReadOnly)
        XCTAssertFalse(doc.historyComplete)
        XCTAssertTrue(doc.history.isEmpty)
        XCTAssertNil(doc.historyMetadata)
    }

    @MainActor
    func testClientKeepsMetadataAndRejectsChangingHorizonBetweenPages() async throws {
        let bridge = HistoryBridge()
        var first = payload(), second = payload()
        first["history"] = [["revision": 501, "timestamp": 1.0, "mutation_id": "edit", "action": "edit"]]
        first["has_more"] = true; first["next_cursor"] = 1
        second["history"] = [["revision": 502, "timestamp": 2.0, "mutation_id": "undo", "action": "undo"]]
        bridge.pages = [first, second]
        let client = ScarecrowRecordingDocumentClient(bridge: bridge, recordingsDirectory: URL(fileURLWithPath: "/synthetic"))
        let doc = try await client.loadDocument(sessionID: "synthetic")
        XCTAssertEqual(doc.historyMetadata?.retainedCount, doc.history.count)
        XCTAssertEqual(doc.historyMetadata?.baseRevision, 500)
        var altered = metadata(); altered["retained_bytes"] = 8000
        second["history_metadata"] = altered
        bridge.pages = [first, second]
        do {
            _ = try await client.loadDocument(sessionID: "synthetic")
            XCTFail("changing history horizon accepted")
        } catch { XCTAssertTrue(error is ScarecrowBridgeClientError) }
    }

    @MainActor
    func testNonundoableAcknowledgementIsExplicitOnTheWire() async throws {
        let expected = try ScarecrowRecordingIntent.edit([], revision: 0, source: "source", acknowledge: true)
        let wrongAcknowledgement = try ScarecrowRecordingIntent.edit([], revision: 0, source: "source")
        XCTAssertNotEqual(expected, wrongAcknowledgement)
        for digest in [expected, nil, wrongAcknowledgement] as [String?] {
            let bridge = HistoryBridge()
            var payload: [String: Any] = ["mutation_id": "save", "session_id": "synthetic", "revision": 1,
                                         "source_sha256": "source", "timestamp": 1.0, "ok": true]
            if let digest { payload["request_digest"] = digest }
            bridge.pages = [payload]
            let client = ScarecrowRecordingDocumentClient(bridge: bridge, recordingsDirectory: URL(fileURLWithPath: "/synthetic"))
            do {
                let receipt = try await client.applyEdits(sessionID: "synthetic", mutationID: "save",
                    expectedRevision: 0, expectedSourceSHA256: "source", edits: [], acknowledgeNonundoable: true)
                XCTAssertEqual(digest, expected, "Only the exact acknowledged intent may succeed")
                XCTAssertEqual(receipt.requestDigest, expected)
            } catch ScarecrowBridgeClientError.invalidFrame {
                XCTAssertNotEqual(digest, expected, "The exact acknowledged intent must be accepted")
            } catch {
                XCTFail("Unexpected receipt rejection: \(error)")
            }
            XCTAssertEqual(bridge.sent.count, 1, "Direct invalid receipts must not trigger reconciliation")
            XCTAssertEqual(bridge.sent.first?["acknowledge_nonundoable"] as? Bool, true)
        }
    }

    @MainActor
    func testHorizonLabelRendersAtNormalAndNarrowWidths() throws {
        let horizon = try XCTUnwrap(ScarecrowRecordingDocument.fromPayload(payload())?.historyMetadata)
        func height(_ width: CGFloat) -> CGFloat {
            let label = ScarecrowRecordingHistoryHorizonView(metadata: horizon)
                .frame(width: width, alignment: .leading)
            let host = NSHostingView(rootView: label)
            host.frame = NSRect(x: 0, y: 0, width: width, height: 200)
            host.layoutSubtreeIfNeeded()
            return host.fittingSize.height
        }
        let normal = height(640), narrow = height(180)
        XCTAssertGreaterThan(normal, 0)
        XCTAssertGreaterThan(narrow, normal)
    }
    @MainActor
    func testClientPreservesFeatureMetadataAndRejectsPageDisagreement() async throws {
        let bridge = HistoryBridge()
        var first = payload(), second = payload()
        let participant = ScarecrowParticipantMetadata(participantID: UUID(), memberID: "ls:1", name: "Alice", home: "mic", organization: "Synthetic")
        let metadata = ScarecrowParticipantMetadataEnvelope(noteSHA256: String(repeating: "a", count: 64), rosterRevision: "roster", participants: [participant])
        let features: [String: Any] = ["__human_drafts_v1__": ["text": "", "is_deleted": false, "line_index": -1, "source_digest": "", "metadata_version": 1,
                                                            "value": ["version": 1, "drafts": [:]]]]
        for key in ["document_version", "participant_metadata", "feature_metadata"] {
            let value: Any = key == "document_version" ? 3 : key == "participant_metadata" ? metadata.dictionary : features
            first[key] = value; second[key] = value
        }
        first["history"] = [["revision": 501, "timestamp": 1.0, "mutation_id": "edit", "action": "edit"]]
        first["has_more"] = true; first["next_cursor"] = 1
        second["history"] = [["revision": 502, "timestamp": 2.0, "mutation_id": "undo", "action": "undo"]]
        bridge.pages = [first, second]
        let client = ScarecrowRecordingDocumentClient(bridge: bridge, recordingsDirectory: URL(fileURLWithPath: "/synthetic"))
        let document = try await client.loadDocument(sessionID: "synthetic")
        XCTAssertEqual(document.documentVersion, 3); XCTAssertEqual(document.participantMetadata, metadata)
        XCTAssertFalse(document.featureMetadataData.isEmpty)
        var changed = participant; changed.organization = "Changed"
        second["participant_metadata"] = ScarecrowParticipantMetadataEnvelope(noteSHA256: metadata.noteSHA256, rosterRevision: "roster", participants: [changed]).dictionary
        bridge.pages = [first, second]
        do { _ = try await client.loadDocument(sessionID: "synthetic"); XCTFail("metadata page disagreement accepted") }
        catch { XCTAssertTrue(error is ScarecrowBridgeClientError) }
        second["participant_metadata"] = metadata.dictionary
        second["feature_metadata"] = [:]
        bridge.pages = [first, second]
        do { _ = try await client.loadDocument(sessionID: "synthetic"); XCTFail("feature page disagreement accepted") }
        catch { XCTAssertTrue(error is ScarecrowBridgeClientError) }
    }

}
