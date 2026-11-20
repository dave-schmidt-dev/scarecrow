import AppKit
import Combine
import SwiftUI
import XCTest
import ScarecrowShared
@testable import ScarecrowMac

@MainActor
final class ScarecrowDetailSideBySideTests: XCTestCase {
    func testLayoutAtNarrowAndWideWidths() {
        XCTAssertFalse(ScarecrowRecordingDetailLayout.isSideBySide(width: 640))
        XCTAssertTrue(ScarecrowRecordingDetailLayout.isSideBySide(width: 1280))
    }

    func testWideRenderShowsBothPanesWithoutTabs() async throws {
        let (detail, host, window) = try await mount(width: 1280)
        defer { window.close() }
        XCTAssertTrue(detail.isSideBySide)
        assertContents(host, transcript: true, summary: true)
        assertControls(host, wide: true)
        try retainRender(host, filename: "wide.png")
    }

    func testNarrowRenderShowsOnlyTheSelectedTab() async throws {
        let (detail, host, window) = try await mount(width: 640)
        defer { window.close() }
        XCTAssertFalse(detail.isSideBySide)
        assertControls(host, wide: false)
        assertContents(host, transcript: true, summary: false)
        try retainRender(host, filename: "narrow.png")
        detail.selectedTab = "Summary"
        await settle(host)
        assertContents(host, transcript: false, summary: true)
        assertControls(host, wide: false)
    }

    func testWideLinksHighlightBothEnds() async throws {
        let (detail, host, window) = try await mount(width: 1280)
        defer { window.close() }
        let snapshot = try XCTUnwrap(detail.richTranscript.snapshot)
        let location = try XCTUnwrap(snapshot.locations.first)
        let entry = try XCTUnwrap(detail.document?.entries.first { $0.id == location.entryID })
        let item = try XCTUnwrap(snapshot.artifact?.items.first {
            $0.id != location.itemID && $0.section == "key_points"
        })
        detail.selectedTab = "Summary"
        await settle(host)
        assertHighlights(host, present: false)
        detail.navigateRichSource(location)
        await settle(host)
        XCTAssertEqual(detail.selectedTab, "Summary")
        XCTAssertEqual(detail.richTranscript.highlightedEntry, entry.id)
        XCTAssertEqual(detail.richTranscript.highlightedRange, 1..<2)
        XCTAssertEqual(detail.richTranscript.highlightedItem, location.itemID)
        assertHighlights(host, present: true)
        try retainRender(host, filename: "wide-link-followed.png")

        detail.selectedTab = "Transcript"
        detail.richTranscript.highlightedEntry = nil
        detail.richTranscript.highlightedItem = nil
        await settle(host)
        assertHighlights(host, present: false)
        if let mark = accessibilityElements(host).first(where: {
            axValue($0, "accessibilityIdentifier") as? String == "scarecrow.rich.reverse.\(entry.id)"
        }) as? NSAccessibilityProtocol, mark.accessibilityPerformPress() {
            await settle(host)
            let roots = [host] + (window.childWindows ?? []).compactMap(\.contentView)
            let button = roots.flatMap { accessibilityElements($0) }.first { element in
                axValue(element, "accessibilityRole") as? String == "AXButton" &&
                    ["accessibilityTitle", "accessibilityLabel"].contains { key in
                        axValue(element, key) as? String == item.text
                    }
            }
            if let button = button as? NSAccessibilityProtocol {
                XCTAssertTrue(button.accessibilityPerformPress())
            } else {
                detail.navigateRichItem(item, from: entry)
            }
        } else {
            detail.navigateRichItem(item, from: entry)
        }
        await settle(host)
        XCTAssertEqual(detail.selectedTab, "Transcript")
        XCTAssertEqual(detail.richTranscript.highlightedEntry, entry.id)
        XCTAssertEqual(detail.richTranscript.highlightedItem, item.id)
        assertHighlights(host, present: true)
    }

    func testNarrowSourceLinkSwitchesToTranscript() async throws {
        let (detail, host, window) = try await mount(width: 640)
        defer { window.close() }
        detail.selectedTab = "Summary"
        await settle(host)
        let location = try XCTUnwrap(detail.richTranscript.snapshot?.locations.first)
        detail.navigateRichSource(location)
        await settle(host)
        XCTAssertEqual(detail.selectedTab, "Transcript")
        XCTAssertEqual(detail.richTranscript.highlightedEntry, location.entryID)
        XCTAssertNil(detail.richTranscript.highlightedItem)
    }

    private func assertControls(_ host: NSView, wide: Bool) {
        let ids = identifiers(host)
        for name in ["transcript", "summary"] {
            XCTAssertEqual(ids.contains("scarecrow.recording.pane."+name), wide, name+" pane")
            XCTAssertEqual(ids.contains("scarecrow.recording.tab."+name), !wide, name+" tab")
        }
    }

    private func assertHighlights(_ host: NSView, present: Bool) {
        let ids = identifiers(host)
        for id in ["scarecrow.rich.item.highlighted", "scarecrow.rich.entry.highlighted"] {
            XCTAssertEqual(ids.contains(id), present, id)
        }
    }

    private func identifiers(_ host: NSView) -> Set<String> {
        Set(accessibilityElements(host).compactMap { axValue($0, "accessibilityIdentifier") as? String })
    }

    private func assertContents(_ host: NSView, transcript: Bool, summary: Bool) {
        let strings = accessibilityElements(host).flatMap { element in
            ["accessibilityLabel", "accessibilityTitle", "accessibilityValue"].compactMap { key -> String? in
                let value = axValue(element, key)
                return value as? String ?? (value as? NSAttributedString)?.string
            }
        }
        XCTAssertEqual(strings.contains { $0.contains(RichTestFixture.text) }, transcript, "Transcript text")
        XCTAssertEqual(strings.contains { $0.contains("Fact.") && !$0.hasPrefix("Sources for ") }, summary, "Summary text")
    }

    private func mount(width: CGFloat) async throws -> (ScarecrowRecordingDetailViewModel, NSView, NSWindow) {
        enableAccessibility()
        let detail = try await makeDetail()
        let host = NSHostingView(rootView: ScarecrowRecordingDetailView(detail: detail, back: {}, recover: { _ in })
            .environment(\.colorScheme, .dark))
        host.appearance = NSAppearance(named: .darkAqua)
        host.frame = NSRect(x: 0, y: 0, width: width, height: 1000)
        let window = NSWindow(contentRect: host.frame, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        await settle(host)
        XCTAssertEqual(host.bounds.width, width)
        return (detail, host, window)
    }
    private func makeDetail() async throws -> ScarecrowRecordingDetailViewModel {
        let doc = RichTestFixture.document()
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
    /// SwiftUI builds no accessibility tree in this process until an assistive
    /// client asks for one; make the same request and restore the prior value.
    private func enableAccessibility() {
        let attribute = "AXEnhancedUserInterface" as NSString
        let set = NSSelectorFromString("accessibilitySetValue:forAttribute:")
        let get = NSSelectorFromString("accessibilityAttributeValue:")
        let prior = NSApp.perform(get, with: attribute)?.takeUnretainedValue() ?? NSNumber(value: false)
        _ = NSApp.perform(set, with: NSNumber(value: true), with: attribute)
        addTeardownBlock { @MainActor in _ = NSApp.perform(set, with: prior, with: attribute) }
    }

    /// Every object the mounted tree exposes to accessibility, in walk order.
    private func accessibilityElements(_ root: NSView) -> [NSObject] {
        var seen = Set<ObjectIdentifier>()
        var elements: [NSObject] = []
        if let window = root.window { walk(window, depth: 0, seen: &seen, into: &elements) }
        walk(root, depth: 0, seen: &seen, into: &elements)
        return elements
    }

    private func walk(_ object: NSObject, depth: Int, seen: inout Set<ObjectIdentifier>,
                      into elements: inout [NSObject]) {
        guard depth < 40, elements.count < 4_000,
              seen.insert(ObjectIdentifier(object)).inserted else { return }
        elements.append(object)
        if let view = object as? NSView {
            for child in view.subviews { walk(child, depth: depth + 1, seen: &seen, into: &elements) }
            for child in NSAccessibility.unignoredChildren(from: view.subviews) as? [NSObject] ?? [] {
                walk(child, depth: depth + 1, seen: &seen, into: &elements)
            }
        }
        for key in ["accessibilityChildren", "accessibilityVisibleChildren",
                    "accessibilityChildrenInNavigationOrder"] {
            for child in axValue(object, key) as? [NSObject] ?? [] {
                walk(child, depth: depth + 1, seen: &seen, into: &elements)
            }
        }
        if let actual = NSAccessibility.unignoredDescendant(of: object) as? NSObject, actual !== object {
            walk(actual, depth: depth + 1, seen: &seen, into: &elements)
        }
    }

    private func axValue(_ object: NSObject, _ name: String) -> AnyObject? {
        let selector = NSSelectorFromString(name)
        guard object.responds(to: selector) else { return nil }
        return object.perform(selector)?.takeUnretainedValue()
    }

    /// Retains only this synthetic fixture when explicitly requested.
    private func retainRender(_ host: NSView, filename: String) throws {
        guard let path = ProcessInfo.processInfo.environment["SCARECROW_SIDE_BY_SIDE_RENDER_DIR"] else { return }
        XCTAssertTrue((path as NSString).isAbsolutePath)
        guard (path as NSString).isAbsolutePath else { return }
        let directory = URL(fileURLWithPath: path, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let bitmap = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
        host.effectiveAppearance.performAsCurrentDrawingAppearance { host.cacheDisplay(in: host.bounds, to: bitmap) }
        try XCTUnwrap(bitmap.representation(using: .png, properties: [:])).write(
            to: directory.appendingPathComponent(filename), options: .atomic)
    }

}
