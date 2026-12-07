import AppKit
import SwiftUI
import UniformTypeIdentifiers
import XCTest
@testable import ScarecrowMac

@MainActor
private final class MarkdownTestBridge: ScarecrowBridgeServing {
    struct DocumentCall {
        let name: String
        let payload: [String: Any]
    }

    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var documentCalls: [DocumentCall] = []

    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(
        _ request: ScarecrowBridgeDecisionRequest,
        value: String,
        accepted: Bool,
        note: String?
    ) async throws {}

    func sendDocumentCommand(
        name: String,
        payload: [String: Any],
        requestID: String
    ) async throws -> ScarecrowRecordingDocumentResponse {
        documentCalls.append(DocumentCall(name: name, payload: payload))
        return ScarecrowRecordingDocumentResponse(
            requestID: requestID,
            command: name,
            ok: true,
            state: "recording",
            payloadData: Data()
        )
    }
}

private final class MarkdownTestPermission: ScarecrowMacMicrophonePermissionProviding {
    var recordingPermission: ScarecrowMacMicrophonePermissionState { .allowed }
    func requestRecordingPermission() async -> Bool { true }
}

@MainActor
final class ScarecrowAgendaMarkdownTests: XCTestCase {
    private func makeModel(recording: Bool = false) -> (ScarecrowLocalRecorderViewModel, MarkdownTestBridge) {
        let bridge = MarkdownTestBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: MarkdownTestPermission(),
            agendaStagingDirectory: nil
        )
        model.connectionState = .connected
        if recording {
            model.runtimeState = .recording
            model.annotationSessionID = "sess_md"
            model.apply(event: ScarecrowBridgeEvent(
                name: "capabilities", state: nil, text: nil, source: nil,
                micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
                capabilities: [ScarecrowBridgeFrameParser.agendaCapability]
            ))
        }
        return (model, bridge)
    }

    // MARK: - Done-When Parser Cases

    func testDoneWhenCheckedPriorityAndBoldEmphasis() {
        let result = ScarecrowAgendaMarkdown.parse("- [x] !Budget **approval**")
        XCTAssertEqual(result.skipped, 0)
        XCTAssertEqual(result.items.count, 1)
        XCTAssertEqual(result.items[0].text, "Budget approval")
        XCTAssertTrue(result.items[0].priority)
        XCTAssertEqual(result.items[0].manual, .done)
    }

    func testDoneWhenNumberedParenAndCaseInsensitivePrioritySuffix() {
        let result = ScarecrowAgendaMarkdown.parse("3) Hiring plan (Priority)")
        XCTAssertEqual(result.skipped, 0)
        XCTAssertEqual(result.items.count, 1)
        XCTAssertEqual(result.items[0].text, "Hiring plan")
        XCTAssertTrue(result.items[0].priority)
        XCTAssertNil(result.items[0].manual)
    }

    func testDoneWhenHeadingAndBlankLineProduceZeroSkipped() {
        let result = ScarecrowAgendaMarkdown.parse("# Team Sync\n\n### Follow-ups\n   \n")
        XCTAssertTrue(result.items.isEmpty)
        XCTAssertEqual(result.skipped, 0)
    }

    func testDoneWhenFortyFiveListLinesStopAtFortyAndSkipFive() {
        let markdown = (1...45).map { "- Synthetic topic \($0)" }.joined(separator: "\n")
        let result = ScarecrowAgendaMarkdown.parse(markdown)
        XCTAssertEqual(result.items.count, 40)
        XCTAssertEqual(result.skipped, 5)
        XCTAssertEqual(result.items.first?.text, "Synthetic topic 1")
        XCTAssertEqual(result.items.last?.text, "Synthetic topic 40")
    }

    func testDoneWhenSeventyKiBInputReturnsEmptyAndMinusOne() {
        let oversized = String(repeating: "- Synthetic item\n", count: 4_500)
        XCTAssertGreaterThan(oversized.utf8.count, 70 * 1024)
        let result = ScarecrowAgendaMarkdown.parse(oversized)
        XCTAssertTrue(result.items.isEmpty)
        XCTAssertEqual(result.skipped, -1)
        XCTAssertEqual(
            ScarecrowAgendaMarkdown.formatNotice(added: result.items.count, skipped: result.skipped),
            "File too large"
        )
    }

    // MARK: - Grammar, Emphasis & Bounds

    func testListVariantsFlatteningEmphasisTruncationAndSkippedNonListLines() {
        let longText = String(repeating: "a", count: 240)
        let markdown = [
            "## Synthetic Agenda",
            "",
            "Plain prose line that is skipped",
            "- Unordered dash",
            "  * Nested asterisk _review_",
            "\t+ Tabbed plus **item**",
            "1. First numbered",
            "2) Second numbered",
            "- [ ] Open task",
            "- [X] Uppercase checked",
            "- Keep snake_case_identifier intact",
            "- \(longText)",
            "- ",
        ].joined(separator: "\n")

        let result = ScarecrowAgendaMarkdown.parse(markdown)
        XCTAssertEqual(result.skipped, 2)
        XCTAssertEqual(result.items.map(\.text), [
            "Unordered dash",
            "Nested asterisk review",
            "Tabbed plus item",
            "First numbered",
            "Second numbered",
            "Open task",
            "Uppercase checked",
            "Keep snake_case_identifier intact",
            String(repeating: "a", count: 200),
        ])
        XCTAssertNil(result.items[5].manual)
        XCTAssertEqual(result.items[6].manual, .done)
        XCTAssertEqual(result.items.last?.text.unicodeScalars.count, 200)
    }

    func testFileImportRespectsSizeCapAndInvalidEncoding() throws {
        let dir = FileManager.default.temporaryDirectory
            .appendingPathComponent("scarecrow-md-test-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        addTeardownBlock { try? FileManager.default.removeItem(at: dir) }

        let validURL = dir.appendingPathComponent("agenda.md")
        try "# Header\n- One\n- !Two\n".write(to: validURL, atomically: true, encoding: .utf8)
        let valid = try ScarecrowAgendaMarkdown.parseFile(at: validURL)
        XCTAssertEqual(valid.items.map(\.text), ["One", "Two"])
        XCTAssertEqual(valid.items.map(\.priority), [false, true])
        XCTAssertEqual(valid.skipped, 0)

        let oversizedURL = dir.appendingPathComponent("huge.txt")
        let oversizedData = Data(repeating: 0x61, count: ScarecrowAgendaMarkdown.maxInputBytes + 1)
        try oversizedData.write(to: oversizedURL)
        let oversized = try ScarecrowAgendaMarkdown.parseFile(at: oversizedURL)
        XCTAssertTrue(oversized.items.isEmpty)
        XCTAssertEqual(oversized.skipped, -1)

        let badEncodingURL = dir.appendingPathComponent("bad.md")
        try Data([0xFF, 0xFE, 0x80]).write(to: badEncodingURL)
        XCTAssertThrowsError(try ScarecrowAgendaMarkdown.parseFile(at: badEncodingURL))
    }

    // MARK: - ViewModel Append, Notice & Single-Step Undo

    func testImportAppendsFormatsNoticeAndUndoesAsSingleStep() {
        let (model, _) = makeModel(recording: false)
        XCTAssertNotNil(model.addAgendaItem("Existing topic", id: "existing_1"))

        let undoManager = UndoManager()
        let result = model.importAgendaMarkdown(
            "Prose skipped\n- Imported one\n- !Imported two (priority)\n",
            undoManager: undoManager
        )
        XCTAssertEqual(result?.addedItems.count, 2)
        XCTAssertEqual(result?.skipped, 1)
        XCTAssertEqual(result?.notice, "Added 2 items, skipped 1")
        XCTAssertEqual(model.agenda?.items.map(\.text), ["Existing topic", "Imported one", "Imported two"])
        XCTAssertEqual(model.agenda?.items[2].priority, true)
        XCTAssertTrue(undoManager.canUndo)

        undoManager.undo()
        XCTAssertEqual(model.agenda?.items.map(\.id), ["existing_1"])
        XCTAssertTrue(undoManager.canRedo)

        undoManager.redo()
        XCTAssertEqual(model.agenda?.items.map(\.text), ["Existing topic", "Imported one", "Imported two"])
    }

    func testImportOverflowPastFortyCountsInSkippedAndOversizedSetsNotice() {
        let (model, _) = makeModel(recording: false)
        for index in 1...38 {
            XCTAssertNotNil(model.addAgendaItem("Seed \(index)", id: "seed_\(index)"))
        }

        let result = model.importAgendaMarkdown("- Extra 1\n- Extra 2\n- Extra 3\n- Extra 4\n")
        XCTAssertEqual(result?.addedItems.count, 2)
        XCTAssertEqual(result?.skipped, 2)
        XCTAssertEqual(result?.notice, "Added 2 items, skipped 2")
        XCTAssertEqual(model.agenda?.items.count, 40)

        let oversized = String(repeating: "- x\n", count: 20_000)
        let tooLargeResult = model.importAgendaMarkdown(oversized)
        XCTAssertEqual(tooLargeResult?.skipped, -1)
        XCTAssertEqual(tooLargeResult?.notice, "File too large")
        XCTAssertEqual(model.agendaNotice, "File too large")
    }

    func testPanelAllowedContentTypesAndImportUndoNoticeRendering() async throws {
        XCTAssertEqual(
            Set(ScarecrowAgendaPanel.allowedImportContentTypes),
            Set(["md", "markdown", "txt"].compactMap { UTType(filenameExtension: $0) })
        )

        ScarecrowHostingAccessibility.enable(for: self)
        let (model, _) = makeModel(recording: false)
        let panel = ScarecrowAgendaPanel(model: model)

        let host = NSHostingView(rootView: AnyView(panel.background(Color.scarecrowSurface)))
        host.frame = NSRect(x: 0, y: 0, width: 320, height: 480)
        let window = NSWindow(
            contentRect: host.bounds,
            styleMask: [.borderless],
            backing: .buffered,
            defer: false
        )
        window.isReleasedWhenClosed = false
        window.contentView = host
        defer { window.contentView = nil; window.close(); model.disconnect() }
        await ScarecrowHostingAccessibility.drain(host)

        let foundMenu = await ScarecrowHostingAccessibility.element("scarecrow.agenda.menu", in: host, timeout: 5)
        let menu = try XCTUnwrap(foundMenu)
        XCTAssertNotNil(menu)

        let importResult = model.importAgendaMarkdown("- First imported\n- Second imported\n")
        XCTAssertEqual(importResult?.notice, "Added 2 items")
        await ScarecrowHostingAccessibility.drain(host)
        XCTAssertEqual(model.agenda?.items.count, 2)
        XCTAssertTrue(model.undoAgendaImport(ids: importResult?.addedIDs ?? []))
        XCTAssertNil(model.agenda)
    }
}
