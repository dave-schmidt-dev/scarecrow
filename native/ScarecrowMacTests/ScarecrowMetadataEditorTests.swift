import Foundation
import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowMetadataEditorTests: XCTestCase {
    func testFailedMetadataSaveLeavesCanonicalAssetsUntouchedAndRetryPersists() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: root) }
        let blockedPath = root.appendingPathComponent("blocked")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        try Data("not a directory".utf8).write(to: blockedPath)

        let model = ScarecrowMacRecordingsViewModel(recordingsDirectory: blockedPath)
        let failed = await model.saveMetadata(sessionID: "2026-10-08_12-30-00",
                                              displayTitle: "  Review  ", details: " Keep this draft ")
        XCTAssertFalse(failed)
        XCTAssertEqual(model.metadataSaveError, "Recording details could not be saved.")
        XCTAssertEqual(try Data(contentsOf: blockedPath), Data("not a directory".utf8))

        model.reconfigure(recordingsDirectory: root)
        let sessionID = "2026-10-08_12-30-00"
        let session = root.appendingPathComponent(sessionID)
        try FileManager.default.createDirectory(at: session, withIntermediateDirectories: true)
        let canonicalURL = session.appendingPathComponent("manifest.json")
        let canonical = Data("canonical asset bytes".utf8)
        try canonical.write(to: canonicalURL)
        try Data("synthetic audio".utf8).write(to: session.appendingPathComponent("audio.wav"))
        try Data("{}\n".utf8).write(to: session.appendingPathComponent("transcript.jsonl"))
        let succeeded = await model.saveMetadata(sessionID: sessionID,
                                                displayTitle: "  Review  ", details: " Keep this draft ")
        XCTAssertTrue(succeeded)
        XCTAssertNil(model.metadataSaveError)
        XCTAssertEqual(try Data(contentsOf: canonicalURL), canonical)
        let row = try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: root).load()
            .first { $0.id == sessionID })
        XCTAssertEqual(row.displayTitle, "Review")
        XCTAssertEqual(row.details, "Keep this draft")
    }
}
