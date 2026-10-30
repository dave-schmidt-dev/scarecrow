import XCTest
@testable import ScarecrowMac

final class ScarecrowRecordingDocumentNegotiationTests: XCTestCase {
    func testHelloAdvertisesBoundedDocumentVersionsIndependently() throws {
        let hello = try XCTUnwrap(JSONSerialization.jsonObject(with: ScarecrowBridgeFrameParser.hello()) as? [String: Any])
        XCTAssertEqual(hello["versions"] as? [Int], [1])
        XCTAssertEqual(hello["recording_document_versions"] as? [Int], [1, 2, 3, 4])
    }
    func testAcknowledgementRequiresTypedVersionAndConnectionEpoch() throws {
        var value: [String: Any] = ["protocol": ScarecrowBridgeFrameParser.protocolName, "version": 1, "type": "hello_ack",
                                   "recording_document_version": 3, "recording_document_epoch": String(repeating: "a", count: 32)]
        XCTAssertEqual(ScarecrowBridgeFrameParser.documentNegotiation(from: try JSONSerialization.data(withJSONObject: value))?.version, 3)
        value["recording_document_version"] = true
        XCTAssertNil(ScarecrowBridgeFrameParser.documentNegotiation(from: try JSONSerialization.data(withJSONObject: value)))
        value["recording_document_version"] = 4
        XCTAssertEqual(ScarecrowBridgeFrameParser.documentNegotiation(from: try JSONSerialization.data(withJSONObject: value))?.version, 4)
        value["recording_document_version"] = 5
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

    func testDocumentCommandsCarryEpochAndEnforceFeatureVersions() throws {
        let epoch = String(repeating: "b", count: 32)
        let participantPayload: [String: Any] = ["session_id": "synthetic", "participant_metadata": ["version": 1]]
        let participantData = try ScarecrowBridgeFrameParser.documentCommand("recording_edit",
            payload: participantPayload, requestID: "participant-v4", negotiation: (version: 4, epoch: epoch))
        let participantFrame = try XCTUnwrap(JSONSerialization.jsonObject(with: participantData) as? [String: Any])
        XCTAssertEqual(participantFrame["recording_document_epoch"] as? String, epoch)
        XCTAssertEqual((participantFrame["payload"] as? [String: Any])?["session_id"] as? String, "synthetic")

        let splitPayload: [String: Any] = ["session_id": "synthetic", "expected_revision": 9,
            "expected_source_sha256": String(repeating: "a", count: 64), "mutation_id": "mutation",
            "speaker_split": ["items": [["entry_id": "entry1", "expected_digest": "digest",
                "at_words": [1], "speakers": ["Avery", "Riley"]]]]]
        let splitData = try ScarecrowBridgeFrameParser.documentCommand("recording_edit",
            payload: splitPayload, requestID: "split-v4", negotiation: (version: 4, epoch: epoch))
        let splitFrame = try XCTUnwrap(JSONSerialization.jsonObject(with: splitData) as? [String: Any])
        XCTAssertEqual(splitFrame["recording_document_epoch"] as? String, epoch)
        XCTAssertNotNil((splitFrame["payload"] as? [String: Any])?["speaker_split"])

        let participantV3 = try ScarecrowBridgeFrameParser.documentCommand("recording_edit",
            payload: participantPayload, requestID: "participant-v3", negotiation: (version: 3, epoch: epoch))
        XCTAssertEqual((try XCTUnwrap(JSONSerialization.jsonObject(with: participantV3) as? [String: Any]))[
            "recording_document_epoch"] as? String, epoch)
        XCTAssertThrowsError(try ScarecrowBridgeFrameParser.documentCommand("recording_edit",
            payload: participantPayload, requestID: "participant-v2", negotiation: (version: 2, epoch: epoch))) {
            guard case ScarecrowBridgeClientError.unsupportedDocuments = $0 else {
                return XCTFail("Expected old-peer participant metadata rejection")
            }
        }
        XCTAssertThrowsError(try ScarecrowBridgeFrameParser.documentCommand("recording_edit",
            payload: splitPayload, requestID: "split-v3", negotiation: (version: 3, epoch: epoch))) {
            guard case ScarecrowBridgeClientError.unsupportedDocuments = $0 else {
                return XCTFail("Expected pre-v4 speaker split rejection")
            }
        }
    }

    func testV4RetainsParticipantAndSpeakerFeatureMetadata() throws {
        let source = String(repeating: "a", count: 64)
        let participant: [String: Any] = ["version": 1, "note_sha256": source, "roster_revision": "roster1", "participants": []]
        let split: [String: Any] = ["text": "", "is_deleted": false, "line_index": -1, "source_digest": "",
            "metadata_version": 1, "value": ["version": 1, "splits": ["entry1": ["source_digest": source,
                "parts": [["start": 0, "end": 1, "speaker": "Avery"],
                          ["start": 1, "end": 7, "speaker": "Riley"]]]], "mixed_exclusions": []]]
        let payload: [String: Any] = ["session_id": "synthetic", "source_sha256": source, "revision": 2,
            "document_version": 4, "has_conflict": false, "is_read_only": false, "has_more": false,
            "entries": [["entry_id": "entry1", "line_index": 0, "source_digest": source,
                "text": "🌾 hello", "original_text": "🌾 hello", "is_modified": false, "is_deleted": false]],
            "history": [], "receipts": [], "retained_corrections": [], "summary_chunks": [],
            "summary_available": false, "participant_metadata": participant,
            "feature_metadata": ["__human_speaker_splits_v1__": split]]
        let document = try XCTUnwrap(ScarecrowRecordingDocument.fromPayload(payload))
        XCTAssertEqual(document.documentVersion, 4)
        XCTAssertNotNil(document.participantMetadata)
        XCTAssertEqual(document.speakerSplitParts(for: document.entries[0]).map(\.text), ["🌾", " hello"])
        let savedFeatures = try XCTUnwrap(JSONSerialization.jsonObject(with: document.featureMetadataData) as? [String: Any])
        XCTAssertNotNil(savedFeatures["__human_speaker_splits_v1__"])

        var missingParticipant = payload
        missingParticipant.removeValue(forKey: "participant_metadata")
        let splitOnly = try XCTUnwrap(ScarecrowRecordingDocument.fromPayload(missingParticipant))
        XCTAssertNil(splitOnly.participantMetadata)
        XCTAssertEqual(splitOnly.speakerSplitParts(for: splitOnly.entries[0]).map(\.text), ["🌾", " hello"])

        missingParticipant["participant_metadata"] = [:]
        XCTAssertNil(try XCTUnwrap(ScarecrowRecordingDocument.fromPayload(missingParticipant)).participantMetadata)
        missingParticipant["participant_metadata"] = ["version": 1]
        XCTAssertNil(ScarecrowRecordingDocument.fromPayload(missingParticipant), "Malformed non-empty metadata still fails closed")
    }
}
