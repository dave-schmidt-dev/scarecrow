import Foundation
import XCTest
@testable import ScarecrowMac

/// Readers stay permissive: legacy recording folders that no longer match the strict creation
/// name still list in the Library, and the session-id validator keeps accepting their shapes.
final class ScarecrowMacLegacyCatalogTests: XCTestCase {
    private func makeRoot() throws -> URL {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        return root
    }

    private func makeSession(_ name: String, in root: URL) throws {
        let directory = root.appendingPathComponent(name)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        try Data("{}\n".utf8).write(to: directory.appendingPathComponent("transcript.jsonl"))
        try Data("RIFF".utf8).write(to: directory.appendingPathComponent("audio.wav"))
    }

    func testAFolderWithoutATimestampPrefixIsListedByItsCreationDate() throws {
        let root = try makeRoot()
        defer { try? FileManager.default.removeItem(at: root) }
        try makeSession("Standup", in: root)
        try makeSession("2020-01-02_03-04-05", in: root)

        let rows = try ScarecrowMacRecordingCatalog(recordingsDirectory: root).load()

        XCTAssertEqual(Set(rows.map(\.canonicalDirectoryName)), ["Standup", "2020-01-02_03-04-05"])
        let legacy = try XCTUnwrap(rows.first { $0.canonicalDirectoryName == "Standup" })
        XCTAssertGreaterThan(legacy.recordedAt, Date().addingTimeInterval(-3_600),
                             "The directory creation date stands in for the missing timestamp")
        XCTAssertEqual(rows.first?.canonicalDirectoryName, "Standup", "Newest first")
    }

    func testTheSessionIDValidatorStillAcceptsEveryLegacyReaderShape() {
        for shape in [
            "2026-01-01_00-00-00", "2026-01-01_00-00-00_Mixed", "2026-01-01_00-00-02_meeting-2-renamed",
            "Standup", "Release.2026", String(repeating: "a", count: 128),
        ] {
            XCTAssertTrue(ScarecrowMacSessionIDValidator.isValidSessionID(shape), shape)
        }
        for shape in ["", "has space", "../escape", String(repeating: "a", count: 129)] {
            XCTAssertFalse(ScarecrowMacSessionIDValidator.isValidSessionID(shape), shape)
        }
    }
}
