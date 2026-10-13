import AppKit
import SwiftUI
import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowRosterPopoverLayoutTests: XCTestCase {
    /// The selected checkmark must sit beside its name, with the roster row spanning the popover.
    func testRosterPopoverCheckmarkSitsBesideTheSelectedName() throws {
        let attribute = "AXEnhancedUserInterface" as NSString
        let set = NSSelectorFromString("accessibilitySetValue:forAttribute:")
        let get = NSSelectorFromString("accessibilityAttributeValue:")
        let prior = NSApp.perform(get, with: attribute)?.takeUnretainedValue() ?? NSNumber(value: false)
        _ = NSApp.perform(set, with: NSNumber(value: true), with: attribute)
        defer { _ = NSApp.perform(set, with: prior, with: attribute) }

        let payload = ScarecrowParticipantsModeTests.snapshotPayload(sessionID: "render-test")
        let members = try ScarecrowLiveSpeakers.decode(payload).pickerSpeakers
        let turn = ScarecrowSpeakerTurn(
            id: "line_0", elapsed: 1, source: "mic", text: "Hello", speakerID: "ls:1",
            speakerName: "A", parentEntryID: nil, colorIndex: 0)
        let popover = NSHostingView(rootView: ScarecrowSpeakerPopover(
            turn: turn, otherSpeakers: members, lastHumanOpID: "op-3")
            .background(Color.scarecrowSurface).environment(\.colorScheme, .dark))
        popover.frame = NSRect(x: 0, y: 0, width: 260, height: 240)
        do {
            let window = NSWindow(contentRect: popover.bounds, styleMask: [.borderless],
                                  backing: .buffered, defer: false)
            window.isReleasedWhenClosed = false
            window.contentView = popover
            defer { window.contentView = nil; window.close() }

            let elements = Self.waitForAccessibilityElements(
                in: popover, until: "scarecrow.speakerPopover.member.ls:1")
            let row = try XCTUnwrap(Self.element("scarecrow.speakerPopover.member.ls:1", in: elements),
                                    "The member row must render")
            let rowFrame = try XCTUnwrap(Self.frame(of: row, in: popover))
            XCTAssertEqual(Self.value(row, "accessibilityLabel") as? String, "A")
            XCTAssertEqual(Self.value(row, "accessibilityValue") as? String, "Selected")
            XCTAssertGreaterThan(rowFrame.width, 200, "The roster row must span the popover")
            try Self.saveRenderEvidence(from: popover)
        }

        let labelHost = NSHostingView(rootView: ScarecrowSpeakerRosterMemberLabel(
            name: "A", colorIndex: 0, isCurrent: true)
            .background(Color.scarecrowSurface).environment(\.colorScheme, .dark))
        labelHost.frame = NSRect(x: 0, y: 0, width: 260, height: 44)
        let labelWindow = NSWindow(contentRect: labelHost.bounds, styleMask: [.borderless],
                                   backing: .buffered, defer: false)
        labelWindow.isReleasedWhenClosed = false
        labelWindow.contentView = labelHost
        defer { labelWindow.contentView = nil; labelWindow.close() }

        let elements = Self.waitForAccessibilityElements(
            in: labelHost, until: "scarecrow.speakerPopover.selectedMark")
        let mark = try XCTUnwrap(Self.element("scarecrow.speakerPopover.selectedMark", in: elements),
                                 "The selected mark must render")
        let name = try XCTUnwrap(Self.element(ofValue: "A", in: elements), "The selected name must render")
        let markFrame = try XCTUnwrap(Self.frame(of: mark, in: labelHost))
        let nameFrame = try XCTUnwrap(Self.frame(of: name, in: labelHost))
        let gap = markFrame.minX - nameFrame.maxX
        XCTAssertGreaterThanOrEqual(gap, 0, "The checkmark must follow the name")
        XCTAssertLessThanOrEqual(gap, 16,
            "The checkmark must sit beside the name: name=\(nameFrame) mark=\(markFrame)")
    }

    private static func waitForAccessibilityElements(in host: NSView, until identifier: String) -> [NSObject] {
        let deadline = Date().addingTimeInterval(3)
        var elements: [NSObject] = []
        repeat {
            host.window?.displayIfNeeded()
            host.layoutSubtreeIfNeeded()
            RunLoop.current.run(until: Date().addingTimeInterval(0.02))
            elements = accessibilityElements(host)
        } while !elements.contains(where: {
            value($0, "accessibilityIdentifier") as? String == identifier
        }) && Date() < deadline
        return elements
    }

    private static func frame(of object: NSObject, in host: NSView) -> CGRect? {
        if let view = object as? NSView, view.window === host.window {
            return host.convert(view.bounds, from: view)
        }
        guard let window = host.window, let element = object as? any NSAccessibilityElementProtocol else { return nil }
        let screen = element.accessibilityFrame()
        return screen.isEmpty ? nil : host.convert(window.convertFromScreen(screen), from: nil)
    }

    private static func element(_ identifier: String, in elements: [NSObject]) -> NSObject? {
        elements.first { value($0, "accessibilityIdentifier") as? String == identifier }
    }

    private static func element(ofValue value: String, in elements: [NSObject]) -> NSObject? {
        elements.first { self.value($0, "accessibilityValue") as? String == value }
    }

    private static func value(_ object: NSObject, _ name: String) -> AnyObject? {
        let selector = NSSelectorFromString(name)
        return object.responds(to: selector) ? object.perform(selector)?.takeUnretainedValue() : nil
    }

    private static func saveRenderEvidence(from host: NSView) throws {
        guard let path = ProcessInfo.processInfo.environment["SCARECROW_PARTICIPANTS_RENDER_DIR"] else { return }
        XCTAssertTrue((path as NSString).isAbsolutePath, "Render output must be an explicit absolute directory")
        guard (path as NSString).isAbsolutePath else { return }
        let directory = URL(fileURLWithPath: path, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        host.layoutSubtreeIfNeeded()
        let bitmap = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
        host.effectiveAppearance.performAsCurrentDrawingAppearance { host.cacheDisplay(in: host.bounds, to: bitmap) }
        try XCTUnwrap(bitmap.representation(using: .png, properties: [:])).write(
            to: directory.appendingPathComponent("r4-roster-popover.png"), options: .atomic)
    }

    private static func accessibilityElements(_ root: NSView) -> [NSObject] {
        var seen = Set<ObjectIdentifier>()
        var elements: [NSObject] = []
        if let window = root.window { walk(window, depth: 0, seen: &seen, into: &elements) }
        walk(root, depth: 0, seen: &seen, into: &elements)
        return elements
    }

    private static func walk(_ object: NSObject, depth: Int, seen: inout Set<ObjectIdentifier>,
                             into elements: inout [NSObject]) {
        guard depth < 40, elements.count < 4_000,
              seen.insert(ObjectIdentifier(object)).inserted else { return }
        elements.append(object)
        var children = (object as? NSView)?.subviews.map { $0 as NSObject } ?? []
        if let view = object as? NSView {
            children += NSAccessibility.unignoredChildren(from: view.subviews) as? [NSObject] ?? []
        }
        for key in ["accessibilityChildren", "accessibilityVisibleChildren", "accessibilityChildrenInNavigationOrder"] {
            children += value(object, key) as? [NSObject] ?? []
        }
        for child in children { walk(child, depth: depth + 1, seen: &seen, into: &elements) }
        if let actual = NSAccessibility.unignoredDescendant(of: object) as? NSObject, actual !== object {
            walk(actual, depth: depth + 1, seen: &seen, into: &elements)
        }
    }
}
