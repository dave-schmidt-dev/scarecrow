import Foundation
import XCTest
@testable import ScarecrowMac

final class ScarecrowRecordingVoiceAssignmentTests: XCTestCase {
    func testCanonicalWireCommandsAndOpaqueMappingDecode() throws {
        for name in ["recording_voice_read", "recording_voice_assign", "recording_snapshot", "recording_summary_select"] {
            XCTAssertTrue(ScarecrowBridgeFrameParser.documentCommands.contains(name))
        }
        let digest = String(repeating: "a", count: 64)
        let payload: [String: Any] = ["schema": "recording_voices_v1", "recording_id": "synthetic",
            "revision": 7, "source_sha256": digest, "mapping_digest": digest,
            "projection_digest": digest, "effective_mapping": ["opaque": ["name": "Human", "library_person_id": "future-id"]]]
        let voices = try XCTUnwrap(ScarecrowRecordingVoices.fromPayload(payload))
        XCTAssertEqual(voices.recordingID, "synthetic")
        XCTAssertEqual(voices.revision, 7)
        XCTAssertEqual(voices.projectionDigest, digest)
        var invalid = payload
        invalid["revision"] = true
        XCTAssertNil(ScarecrowRecordingVoices.fromPayload(invalid))
        invalid = payload
        invalid["schema"] = "unknown"
        XCTAssertNil(ScarecrowRecordingVoices.fromPayload(invalid))
    }

    func testSelectionStateIsDecodedWithoutClaimingRegeneration() throws {
        let digest = String(repeating: "a", count: 64)
        let payload: [String: Any] = ["session_id": "synthetic", "source_sha256": digest,
            "revision": 2, "has_conflict": false, "is_read_only": false, "has_more": false,
            "next_cursor": NSNull(), "entries": [], "history": [], "receipts": [],
            "retained_corrections": [], "summary_chunks": [], "summary_available": false,
            "projection_digest": digest, "mapping_digest": digest, "input_digest": digest,
            "selected_summary_version_id": "v1", "selected_summary_input_digest": digest,
            "selected_summary_stale": true]
        let document = try XCTUnwrap(ScarecrowRecordingDocument.fromPayload(payload))
        XCTAssertEqual(document.selectedSummaryVersionID, "v1")
        XCTAssertEqual(document.selectedSummaryInputDigest, digest)
        XCTAssertTrue(document.selectedSummaryStale)
        XCTAssertEqual(document.inputDigest, digest)
    }
}
