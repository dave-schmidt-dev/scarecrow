import AppKit
import Combine
import SwiftUI
import XCTest
import ScarecrowShared
@testable import ScarecrowMac

@MainActor
final class ScarecrowRichTranscriptViewTests: XCTestCase {
    func testDisplayRangesExpandEmojiCombiningAndZWJOnlyAtDisplayBoundary() throws {
        let text = RichTestFixture.text
        XCTAssertEqual(ScarecrowRichDisplayRange.utf16(1..<2, in: text), NSRange(location: 1, length: 2))
        XCTAssertEqual(String(text[try XCTUnwrap(ScarecrowRichDisplayRange.range(3..<4, in: text))]), "e\u{301}")
        XCTAssertEqual(String(text[try XCTUnwrap(ScarecrowRichDisplayRange.range(5..<6, in: text))]), "👩‍💻")
        XCTAssertNil(ScarecrowRichDisplayRange.range(-1..<1, in: text))
        XCTAssertNil(ScarecrowRichDisplayRange.range(0..<99, in: text))
        let location = try RichTestFixture.snapshot().locations[0]
        XCTAssertEqual(location.start, 1); XCTAssertEqual(location.end, 2)
    }
    func testVerifiedSummaryAndTaskMarksMountWithoutChangingEditorContent() async throws {
        let detail = try await makeDetail()
        let section = try XCTUnwrap(ScarecrowSummarySections.sections(RichTestFixture.summary).first)
        let items = try XCTUnwrap(detail.richItems(sectionText: section.text))
        let host = NSHostingView(rootView: VStack {
            ScarecrowRichSummarySection(detail: detail, section: section, items: items)
            ScarecrowRecordingTaskRowsEditor(detail: detail)
            ScarecrowRecordingTranscriptSection(detail: detail)
        }.frame(width: 700))
        host.frame = NSRect(x: 0, y: 0, width: 700, height: 800)
        await settle(host)
        XCTAssertGreaterThan(host.fittingSize.height, 50)
        XCTAssertEqual(detail.taskRows, [.init(done: false, owner: "Ada", text: "Do it")])
        XCTAssertEqual(detail.richItems(sectionText: section.text)?.map(\.id), ["fact"])
        detail.beginSummarySection(section.index)
        XCTAssertNotNil(detail.inlineDraft)
        XCTAssertNil(detail.richItems(sectionText: section.text))
        XCTAssertEqual(detail.inlineDraft?.text, section.text)
        await detail.escapeInline()
        detail.richTranscript.invalidate()
    }
    func testMountedDetailReceivesBothNavigationDirectionsAndKeepsTaskTarget() async throws {
        let prefix = (0..<40).map { index in
            ScarecrowRecordingEntry(id: "prefix_\(index)", lineIndex: index, sourceDigest: RichTestFixture.source,
                entryType: "transcript", source: "mic", elapsed: Double(index), timestamp: "",
                text: "Earlier synthetic transcript line \(index).", originalText: "Earlier synthetic transcript line \(index).")
        }
        let detail = try await makeDetail(entries: prefix + RichTestFixture.document().entries)
        var anchor: String?
        let host = NSHostingView(rootView: ScarecrowRecordingDetailView(detail: detail, back: {}, recover: { _ in },
            readingAnchor: Binding(get: { anchor }, set: { anchor = $0 })))
        host.frame = NSRect(x: 0, y: 0, width: 760, height: 1000)
        let window = NSWindow(contentRect: host.frame, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false; window.contentView = host
        defer { window.close() }
        await settle(host)
        let snapshot = try XCTUnwrap(detail.richTranscript.snapshot)
        detail.navigateRichSource(snapshot.locations[0]); await settle(host)
        XCTAssertEqual(detail.selectedTab, "Transcript")
        XCTAssertEqual(anchor, "line_1")
        XCTAssertTrue(scrollViews(host).contains { $0.contentView.bounds.origin.y > 100 }, "The actual transcript viewport must move to the cited line")
        detail.navigateRichItem(snapshot.artifact!.items[0]); await settle(host)
        XCTAssertEqual(detail.selectedTab, "Summary")
        XCTAssertEqual(detail.richTranscript.target, "rich.item.fact")
        detail.navigateRichItem(snapshot.artifact!.items[2]); await settle(host)
        XCTAssertEqual(detail.selectedTab, "Transcript")
        XCTAssertEqual(detail.richTranscript.target, "rich.task.task")
        XCTAssertEqual(detail.verifiedTaskItem(0)?.id, "task")
        XCTAssertGreaterThan(host.fittingSize.height, 100)
        await detail.escapeInline()
        detail.richTranscript.invalidate()
    }
    private func scrollViews(_ view: NSView) -> [NSScrollView] {
        (view as? NSScrollView).map { [$0] } ?? view.subviews.flatMap(scrollViews)
    }
    private func makeDetail(entries: [ScarecrowRecordingEntry]? = nil) async throws -> ScarecrowRecordingDetailViewModel {
        let doc = RichTestFixture.document(entries: entries)
        let list = ScarecrowSummaryVersionList(recordingID: doc.sessionID, revision: 0, inputDigest: RichTestFixture.hash,
            selectedVersionID: "v1", listDigest: RichTestFixture.hash, versions: [RichTestFixture.version], legacyProvenanceUnknown: false)
        let detail = ScarecrowRecordingDetailViewModel(load: { _ in doc }, edit: { _, _, _, _, _ in throw ScarecrowRichWire.invalid() },
            undo: { _, _, _ in throw ScarecrowRichWire.invalid() }, summaryList: { _, _, _ in list },
            inlineOperation: { _ in throw ScarecrowRichWire.invalid() })
        detail.richRelay = detail.richTranscript.objectWillChange.sink { [weak detail] _ in detail?.objectWillChange.send() }
        await detail.select(ScarecrowRecordingDetailTests.row("synthetic"))
        detail.richTranscript.configureForTesting(read: { context, _ in try RichTestFixture.snapshot(context: context) })
        detail.refreshRichTranscript()
        for _ in 0..<200 where detail.richTranscript.snapshot == nil { await Task.yield() }
        XCTAssertNotNil(detail.verifiedRichArtifact)
        return detail
    }
    private func layout(_ host: NSView) {
        host.layoutSubtreeIfNeeded()
        _ = RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.005))
    }
    private func settle(_ host: NSView) async {
        for _ in 0..<12 {
            await Task.yield(); layout(host)
        }
    }
}
