import AppKit
import SwiftUI
import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowWindowHeaderTests: XCTestCase {
    func testEmptyHeaderSpaceReceivesMouseClicks() throws {
        let model = ScarecrowLocalRecorderViewModel(bridge: FakeBridge())
        let content = ScarecrowMacContentView(model: model)
        let host = NSHostingView(rootView: content.destinationSwitcher.frame(width: 900, height: 64))
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 900, height: 64),
                              styleMask: [.titled, .resizable], backing: .buffered, defer: false)
        window.contentView = host
        host.layoutSubtreeIfNeeded()
        let target = host.hitTest(NSPoint(x: 650, y: 32))
        XCTAssertTrue(target is ScarecrowWindowHeaderSurface.HeaderView, String(describing: target))
    }

    func testDoubleClickFillsAndRestoresTheSameWindow() throws {
        let screen = try XCTUnwrap(NSScreen.main)
        let window = NSWindow(contentRect: NSRect(x: screen.visibleFrame.minX + 40,
                                                   y: screen.visibleFrame.minY + 40,
                                                   width: 500, height: 350),
                              styleMask: [.titled, .resizable], backing: .buffered, defer: false)
        let header = ScarecrowWindowHeaderSurface.HeaderView()
        window.contentView = header
        let original = window.frame
        header.applyDoubleClick("None", to: window)
        XCTAssertEqual(window.frame, original)
        header.applyDoubleClick(nil, to: window)
        XCTAssertEqual(window.frame, screen.visibleFrame)
        header.applyDoubleClick("Fill", to: window)
        XCTAssertEqual(window.frame, original)
    }
}
