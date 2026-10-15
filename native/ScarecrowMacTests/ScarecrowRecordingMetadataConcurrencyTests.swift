import Foundation
import XCTest
@testable import ScarecrowMac

final class ScarecrowRecordingMetadataConcurrencyTests: XCTestCase {
    private let left = "2026-10-15_10-00-00"
    private let right = "2026-10-15_11-00-00"
    private func fixture() throws -> (URL, ScarecrowMacRecordingMetadataStore) {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("scarecrow-title-cas-\(UUID().uuidString)")
        for address in [left, right] {
            let directory = root.appendingPathComponent(address)
            try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
            try Data("synthetic immutable source".utf8).write(to: directory.appendingPathComponent("transcript.jsonl"))
        }
        addTeardownBlock { try? FileManager.default.removeItem(at: root) }
        return (root, .init(recordingsDirectory: root))
    }
    func testHeldPerEntryGuardsAllowConcurrentDifferentRowsAndPreserveDetails() async throws {
        let (root, store) = try fixture()
        try store.update(sessionID: left, displayTitle: nil, details: "Left details", manualTitle: false)
        try store.update(sessionID: right, displayTitle: nil, details: "Right details", manualTitle: false)
        let leftGuard = try store.captureTitleGuard(sessionID: left)
        let rightGuard = try store.captureTitleGuard(sessionID: right)
        let left = left; let right = right
        async let first = Task.detached {
            try store.applyGenerated(sessionID: left, title: "Left Project Discussion · 2026-10-15", intentID: UUID().uuidString,
                                     projectionDigest: String(repeating: "a", count: 64), guard: leftGuard)
        }.value
        async let second = Task.detached {
            try store.applyGenerated(sessionID: right, title: "Right Project Discussion · 2026-10-15", intentID: UUID().uuidString,
                                     projectionDigest: String(repeating: "b", count: 64), guard: rightGuard)
        }.value
        _ = try await (first, second)
        let entries = try store.load()
        XCTAssertEqual(entries[left]?.details, "Left details"); XCTAssertEqual(entries[right]?.details, "Right details")
        XCTAssertEqual(entries[left]?.displayTitle, "Left Project Discussion · 2026-10-15")
        XCTAssertEqual(entries[right]?.displayTitle, "Right Project Discussion · 2026-10-15")
        XCTAssertTrue(FileManager.default.fileExists(atPath: root.appendingPathComponent(left).path))
        XCTAssertTrue(FileManager.default.fileExists(atPath: root.appendingPathComponent(right).path))
    }
    func testManualSameEntryWinsAndManualAfterGenerationMakesUndoRefuse() throws {
        let (_, store) = try fixture()
        let original = try store.captureTitleGuard(sessionID: left)
        try store.update(sessionID: left, displayTitle: "Owner manual title", details: "Owner details")
        XCTAssertThrowsError(try store.applyGenerated(sessionID: left, title: "Generated Title Proposal", intentID: UUID().uuidString,
                                                      projectionDigest: String(repeating: "a", count: 64), guard: original))
        let rightGuard = try store.captureTitleGuard(sessionID: right)
        let receipt = try store.applyGenerated(sessionID: right, title: "First Generated Title", intentID: UUID().uuidString,
                                                projectionDigest: String(repeating: "a", count: 64), guard: rightGuard)
        try store.update(sessionID: right, displayTitle: "Later manual name", details: "Later details")
        XCTAssertThrowsError(try store.undoGenerated(sessionID: right, intentID: receipt.intentID))
        XCTAssertEqual(try store.load()[right]?.displayTitle, "Later manual name")
        XCTAssertEqual(try store.load()[right]?.titleOrigin, "manual")
        XCTAssertEqual(try store.load()[left]?.details, "Owner details")
    }
    func testUndoRestoresPriorGeneratedTitleAndJournalOnlyDriftBeforeCASRefuses() throws {
        let (root, store) = try fixture()
        let first = try store.captureTitleGuard(sessionID: left)
        _ = try store.applyGenerated(sessionID: left, title: "Prior Generated Title", intentID: UUID().uuidString,
                                     projectionDigest: String(repeating: "a", count: 64), guard: first)
        let next = try store.captureTitleGuard(sessionID: left)
        let receipt = try store.applyGenerated(sessionID: left, title: "Later Generated Title", intentID: UUID().uuidString,
                                                projectionDigest: String(repeating: "b", count: 64), guard: next)
        try store.undoGenerated(sessionID: left, intentID: receipt.intentID)
        XCTAssertEqual(try store.load()[left]?.displayTitle, "Prior Generated Title")
        XCTAssertEqual(try store.load()[left]?.titleOrigin, "generated")
        // Simulate a journal edit after runtime revalidation and immediately before native CAS.
        let held = try store.captureTitleGuard(sessionID: right)
        try Data("journal-only mutation".utf8).write(to: root.appendingPathComponent(right + "/speaker_ops.jsonl"))
        XCTAssertThrowsError(try store.applyGenerated(sessionID: right, title: "Stale Generated Title", intentID: UUID().uuidString,
                                                      projectionDigest: String(repeating: "a", count: 64), guard: held))
        XCTAssertNil(try store.load()[right])
    }
    func testManualTitleEditPreservesConcurrentDetailsAndDetailEditPreservesTitle() throws {
        let (_, store) = try fixture()
        try store.update(sessionID: left, displayTitle: "First manual title", details: "Newest details")
        try store.update(sessionID: left, displayTitle: "New manual title", details: "Stale editor details", preserveDetails: true)
        XCTAssertEqual(try store.load()[left]?.details, "Newest details")
        try store.update(sessionID: left, displayTitle: "Stale editor title", details: "New detail edit", manualTitle: false)
        XCTAssertEqual(try store.load()[left]?.displayTitle, "New manual title")
        XCTAssertEqual(try store.load()[left]?.details, "New detail edit")
    }
}
