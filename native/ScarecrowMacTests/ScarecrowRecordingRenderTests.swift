import AppKit
import SwiftUI
import XCTest
import ScarecrowShared
@testable import ScarecrowMac

@MainActor
private final class RenderDocumentBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {}
}

@MainActor
final class ScarecrowRecordingRenderTests: XCTestCase {
    func testNormalAndNarrowSyntheticLibraryAndDetailPNGs() async throws {
        let supplied = ProcessInfo.processInfo.environment["SCARECROW_RECORDINGS_RENDER_DIR"]
        let directory = supplied.map { URL(fileURLWithPath: $0, isDirectory: true) }
            ?? FileManager.default.temporaryDirectory.appendingPathComponent("scarecrow-render-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        defer { if supplied == nil { try? FileManager.default.removeItem(at: directory) } }
        let row = ScarecrowRecordingDetailTests.row()
        let library = ScarecrowMacRecordingsViewModel(recordingsDirectory: URL(fileURLWithPath: "/synthetic"),
            initialRows: [row, ScarecrowRecordingDetailTests.row("interrupted", state: .interrupted),
                          ScarecrowRecordingDetailTests.row("active", state: .active)])
        let client = ScarecrowRecordingDocumentClient(bridge: RenderDocumentBridge(), recordingsDirectory: library.recordingsDirectory)
        let libraryView = ScarecrowRecordingLibraryView(library: library, client: client, autoRefresh: false,
            rename: { _ in }, editDetails: { _ in }, share: { _ in }, recover: { _ in })
        let mic = ScarecrowRecordingDetailTests.entry("We should confirm the delivery window before Friday.")
        let system = ScarecrowRecordingEntry(id: "line_2", lineIndex: 2, sourceDigest: "system-digest",
            entryType: "transcript", source: "sys", elapsed: 26, timestamp: "2026-10-01T09:00:26-04:00",
            text: "The revised schedule is Thursday afternoon.", originalText: "The revised schedule is Thursday afternoon.",
            speaker: "Speaker 2")
        let note = ScarecrowRecordingDetailTests.entry("Confirm the delivery window", id: "archived-note", type: "note", tag: "TASK")
        let populated = ScarecrowRecordingDetailTests.document(entries: [mic, system, note])
        let detail = ScarecrowRecordingDetailTests.model(populated)
        await detail.select(row)
        let detailView = ScarecrowRecordingDetailView(detail: detail, back: {}, recover: { _ in })
        for width in [900, 380] {
            try render(libraryView, width: width, to: directory.appendingPathComponent("library-\(width).png"))
            try render(detailView, width: width, to: directory.appendingPathComponent("detail-\(width).png"))
        }
        let editing = ScarecrowRecordingDetailTests.model(populated)
        await editing.select(row)
        editing.setText("Confirm the delivery window before Thursday.", entry: mic)
        editing.setNote("Send the agreed schedule to the team."); editing.setTag("TASK")
        for width in [900, 380] {
            try render(ScarecrowRecordingDetailView(detail: editing, back: {}, recover: { _ in }, editing: true),
                       width: width, to: directory.appendingPathComponent("edit-draft-\(width).png"))
        }
        let summaryDoc = ScarecrowRecordingDocument(sessionID: row.canonicalDirectoryName,
            sourceSHA256: String(repeating: "a", count: 64), revision: 1,
            entries: [ScarecrowRecordingDetailTests.entry(), ScarecrowRecordingDetailTests.entry("Synthetic task", id: "task", type: "note", tag: "TASK")],
            summaryText: "# Synthetic summary\n\n- An original-source snapshot.")
        let summary = ScarecrowRecordingDetailTests.model(summaryDoc)
        await summary.select(row)
        summary.selectedTab = "Summary"
        try render(ScarecrowRecordingDetailView(detail: summary, back: {}, recover: { _ in }), width: 380,
                   to: directory.appendingPathComponent("summary-380.png"))
        summary.selectedTab = "Transcript"
        try render(ScarecrowRecordingDetailView(detail: summary, back: {}, recover: { _ in }), width: 380,
                   to: directory.appendingPathComponent("task-380.png"))
        let conflict = ScarecrowRecordingDetailTests.model(ScarecrowRecordingDetailTests.document(conflict: true))
        await conflict.select(row)
        try render(ScarecrowRecordingDetailView(detail: conflict, back: {}, recover: { _ in }), width: 380,
                   to: directory.appendingPathComponent("conflict-380.png"))
        detail.setText("Retained synthetic correction", entry: ScarecrowRecordingDetailTests.entry())
        await detail.save()
        try render(detailView, width: 380, to: directory.appendingPathComponent("save-failure-380.png"))
        try render(ScarecrowRecordingDetailView(detail: detail, back: {}, recover: { _ in }, editing: true),
                   width: 380, to: directory.appendingPathComponent("retained-draft-editing-380.png"))
    }

    private func render<V: View>(_ view: V, width: Int, to url: URL) throws {
        let host = NSHostingView(rootView: ScrollView { view.padding(20) }
            .foregroundStyle(Color.scarecrowTextPrimary)
            .background(Color.scarecrowBackground).environment(\.colorScheme, .dark))
        host.frame = NSRect(x: 0, y: 0, width: CGFloat(width), height: 900)
        host.layoutSubtreeIfNeeded()
        let bitmap = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
        host.cacheDisplay(in: host.bounds, to: bitmap)
        XCTAssertGreaterThanOrEqual(bitmap.pixelsWide, width)
        XCTAssertGreaterThanOrEqual(bitmap.pixelsHigh, 900)
        let data = try XCTUnwrap(bitmap.representation(using: .png, properties: [:]))
        XCTAssertGreaterThan(data.count, 1000)
        // Require foreground pixels, not just a successful empty image allocation.
        var colors = Set<String>()
        for x in stride(from: 0, to: bitmap.pixelsWide, by: 8) {
            for y in stride(from: 0, to: bitmap.pixelsHigh, by: 8) {
                if let color = bitmap.colorAt(x: x, y: y) { colors.insert(color.description) }
            }
        }
        XCTAssertGreaterThan(colors.count, 4)
        try data.write(to: url, options: .atomic)
    }
}
