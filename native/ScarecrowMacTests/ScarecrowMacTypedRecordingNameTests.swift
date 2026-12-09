import Foundation
import XCTest
@testable import ScarecrowMac

final class ScarecrowMacTypedRecordingNameTests: XCTestCase {
    private func project(_ lines: [String]) -> String? {
        ScarecrowMacTypedRecordingName.project(Data((lines.joined(separator: "\n") + "\n").utf8))
    }

    func testLatestActiveNameWins() {
        XCTAssertEqual(project([
            #"{"type": "session_start", "timestamp": "2026-10-22T18:44:54"}"#,
            #"{"type": "transcript", "elapsed": 11, "text": "a note about the name"}"#,
            #"{"type": "note", "tag": "NAME", "text": "Draft", "annotation_id": "a"}"#,
            #"{"type": "note", "tag": "NOTE", "text": "not a name", "annotation_id": "b"}"#,
            #"{"type": "note", "tag": "NAME", "text": " CS540 ", "annotation_id": "c"}"#,
        ]), "CS540")
    }

    func testUpdatesAndDeletesFollowTheAnnotationHistory() {
        XCTAssertEqual(project([
            #"{"type": "note", "tag": "NAME", "text": "ITN54", "annotation_id": "a"}"#,
            #"{"type": "annotation_update", "annotation_id": "a", "operation_id": "op1", "text": "CS540"}"#,
        ]), "CS540")
        XCTAssertEqual(project([
            #"{"type": "note", "tag": "NAME", "text": "Kept", "annotation_id": "a"}"#,
            #"{"type": "note", "tag": "NAME", "text": "Removed", "annotation_id": "b"}"#,
            #"{"type": "annotation_delete", "annotation_id": "b", "operation_id": "op2"}"#,
        ]), "Kept")
        XCTAssertNil(project([
            #"{"type": "note", "tag": "NAME", "text": "Removed", "annotation_id": "a"}"#,
            #"{"type": "annotation_delete", "annotation_id": "a", "operation_id": "op"}"#,
        ]))
    }

    func testInvalidHistoryEventsAndDuplicatesAreIgnored() {
        XCTAssertEqual(project([
            #"{"type": "note", "tag": "NAME", "text": "First", "annotation_id": "a"}"#,
            #"{"type": "note", "tag": "NAME", "text": "Replayed", "annotation_id": "a"}"#,
            #"{"type": "annotation_update", "annotation_id": "a", "text": "No operation id"}"#,
            #"{"type": "annotation_update", "annotation_id": "a", "operation_id": "op", "text": "   "}"#,
            #"{"type": "annotation_delete", "annotation_id": "missing", "operation_id": "op"}"#,
            "not json note",
        ]), "First")
        XCTAssertNil(project([#"{"type": "note", "tag": "NAME", "text": "   "}"#]))
        XCTAssertNil(project([#"{"type": "note", "tag": "NAME", "text": "Bad id", "annotation_id": 7}"#]))
        XCTAssertEqual(project([#"{"type": "note", "tag": "name", "text": "Legacy"}"#]), "Legacy")
    }

    func testReadsTheTypedNameFromTheSessionTranscript() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: root) }
        let session = root.appendingPathComponent("2026-10-22_18-44-54")
        try FileManager.default.createDirectory(at: session, withIntermediateDirectories: true)
        try Data((#"{"type": "note", "tag": "NAME", "text": "CS540", "annotation_id": "a"}"# + "\n").utf8)
            .write(to: session.appendingPathComponent("transcript.jsonl"))
        XCTAssertEqual(ScarecrowMacTypedRecordingName.read(session: session), "CS540")
        XCTAssertNil(ScarecrowMacTypedRecordingName.read(session: root.appendingPathComponent("missing")))
    }

    func testDuplicateOperationIDsAreSkippedAndTheLastNameWins() {
        XCTAssertEqual(project([
            #"{"type": "note", "tag": "NAME", "text": "One", "annotation_id": "a"}"#,
            #"{"type": "note", "tag": "NAME", "text": "Two", "annotation_id": "b"}"#,
            #"{"type": "annotation_update", "annotation_id": "a", "operation_id": "op", "text": "One edited"}"#,
            #"{"type": "annotation_update", "annotation_id": "b", "operation_id": "op", "text": "Two edited"}"#,
        ]), "Two")
        XCTAssertEqual(project([
            #"{"type": "note", "tag": "NAME", "text": "Draft", "annotation_id": "a"}"#,
            #"{"type": "annotation_update", "annotation_id": "a", "operation_id": "op", "text": "Edited"}"#,
            #"{"type": "annotation_update", "annotation_id": "a", "operation_id": "op", "text": "Replayed"}"#,
        ]), "Edited")
    }

    /// Every case in `tests/fixtures/name_projection_cases.json` also runs through
    /// `annotations.project_annotations` in `tests/test_name_projection_fixture.py`.
    func testTheSharedNameProjectionFixtureMatchesPython() throws {
        let url = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
            .appendingPathComponent("tests/fixtures/name_projection_cases.json")
        let cases = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(contentsOf: url)) as? [[String: Any]])
        XCTAssertFalse(cases.isEmpty)
        for fixture in cases {
            let label = fixture["name"] as? String ?? "unnamed"
            let events = try XCTUnwrap(fixture["events"] as? [[String: Any]], label)
            var lines = Data()
            for event in events {
                lines.append(try JSONSerialization.data(withJSONObject: event))
                lines.append(UInt8(ascii: "\n"))
            }
            XCTAssertEqual(
                ScarecrowMacTypedRecordingName.project(lines), fixture["expected_name"] as? String, label)
        }
    }
}
