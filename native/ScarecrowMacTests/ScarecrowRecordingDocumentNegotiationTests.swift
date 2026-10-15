import XCTest
@testable import ScarecrowMac

final class ScarecrowRecordingDocumentNegotiationTests: XCTestCase {
    func testHelloAdvertisesBoundedDocumentVersionsIndependently() throws {
        let hello = try XCTUnwrap(JSONSerialization.jsonObject(with: ScarecrowBridgeFrameParser.hello()) as? [String: Any])
        XCTAssertEqual(hello["versions"] as? [Int], [1])
        XCTAssertEqual(hello["recording_document_versions"] as? [Int], [1, 2, 3])
    }
    func testAcknowledgementRequiresTypedVersionAndConnectionEpoch() throws {
        var value: [String: Any] = ["protocol": ScarecrowBridgeFrameParser.protocolName, "version": 1, "type": "hello_ack",
                                   "recording_document_version": 3, "recording_document_epoch": String(repeating: "a", count: 32)]
        XCTAssertEqual(ScarecrowBridgeFrameParser.documentNegotiation(from: try JSONSerialization.data(withJSONObject: value))?.version, 3)
        value["recording_document_version"] = true
        XCTAssertNil(ScarecrowBridgeFrameParser.documentNegotiation(from: try JSONSerialization.data(withJSONObject: value)))
        value["recording_document_version"] = 4
        XCTAssertNil(ScarecrowBridgeFrameParser.documentNegotiation(from: try JSONSerialization.data(withJSONObject: value)))
        value["recording_document_version"] = 3; value["recording_document_epoch"] = "old"
        XCTAssertNil(ScarecrowBridgeFrameParser.documentNegotiation(from: try JSONSerialization.data(withJSONObject: value)))
    }
    func testOriginalOnlyV3FallbackDisplaysReadOnly() throws {
        let payload: [String: Any] = ["session_id": "synthetic", "source_sha256": String(repeating: "a", count: 64), "revision": 1,
            "document_version": 3, "has_conflict": false, "is_read_only": true, "has_more": false,
            "conflict_reason": "correction-state-unavailable: unsupported document schema 3; original source only",
            "entries": [["entry_id": "entry1", "line_index": 0, "source_digest": "anchor", "text": "source", "original_text": "source"]],
            "history": [], "receipts": [], "retained_corrections": [], "summary_chunks": [], "summary_available": false]
        let document = try XCTUnwrap(ScarecrowRecordingDocument.fromPayload(payload))
        XCTAssertEqual(document.entries[0].text, "source")
        XCTAssertTrue(document.isReadOnly); XCTAssertFalse(document.correctionStateAvailable)
        XCTAssertEqual(document.correctedText, "")
    }
}
