import AppKit
import SwiftUI
import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowAudioControlsPresentationTests: XCTestCase {
    func testSelectedGainUsesDesignTokensAndMicNameAppearsOnceAtCompactAndNormalWidths() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        try await bridge.hydrate(model)
        model.captureSnapshot = try CaptureFakeBridge.snapshot(gain: "normal", applied: 2)

        for width in [280, 380] {
            for scale in [CGFloat(1), 1.4] {
                let host = NSHostingView(rootView: ScarecrowCaptureAudioPopover(model: model)
                    .environment(\.scarecrowTextScale, scale))
                host.frame = NSRect(x: 0, y: 0, width: width, height: 480)
                host.appearance = NSAppearance(named: .darkAqua)
                let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless],
                                      backing: .buffered, defer: false)
                window.isReleasedWhenClosed = false
                window.appearance = NSAppearance(named: .darkAqua)
                window.contentView = host
                defer { window.contentView = nil; window.close() }
                await ScarecrowHostingAccessibility.drain(host)
                let displayed = try await renderedText(in: host)
                let mountedText = ScarecrowHostingAccessibility.text(in: host)

                let bitmap = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
                host.cacheDisplay(in: host.bounds, to: bitmap)
                let buttons = descendants(host).compactMap { $0 as? ScarecrowCaptureAction.Button }
                let normal = try XCTUnwrap(buttons.first {
                    $0.identifier?.rawValue == "scarecrow.audio.mic.gain.normal"
                })
                let high = try XCTUnwrap(buttons.first {
                    $0.identifier?.rawValue == "scarecrow.audio.mic.gain.high"
                })
                XCTAssertTrue(normal.isSelected)
                XCTAssertEqual(normal.accessibilityValue() as? String, "Selected")
                XCTAssertFalse(high.isSelected)
                XCTAssertFalse(normal.isBordered, "Audio actions must not use the default AppKit button palette")
                assertColor(normal.layer?.backgroundColor, matches: Color.scarecrowAccent)
                assertColor(high.layer?.backgroundColor, matches: Color.scarecrowSurface)

                let picker = try XCTUnwrap(descendants(host).compactMap {
                    $0 as? ScarecrowCaptureInputPicker.Picker
                }.first)
                XCTAssertEqual(picker.titleOfSelectedItem, "Synthetic microphone")
                XCTAssertTrue(mountedText.contains("System audio includes all apps."))
                XCTAssertFalse(displayed.contains("Active mic:"), "The selected device is already shown in its picker")
                XCTAssertTrue(displayed.contains("Applied gain differs from selection"))

                for button in buttons {
                    let rect = host.convert(button.bounds, from: button)
                    XCTAssertGreaterThanOrEqual(rect.height, 43, button.identifier?.rawValue ?? "audio action")
                    XCTAssertGreaterThanOrEqual(rect.minX, -1, button.identifier?.rawValue ?? "audio action")
                    XCTAssertLessThanOrEqual(rect.maxX, CGFloat(width) + 1,
                                             button.identifier?.rawValue ?? "audio action")
                }
                attachRender(host, named: "audio-controls-\(width)-scale-\(scale).png")

            }
        }
    }

    func testPendingUnknownAndFailureStatesUseBriefTruthfulCopy() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        try await bridge.hydrate(model)
        model.captureSnapshot = try CaptureFakeBridge.snapshot(gain: "normal", applied: nil)
        let host = NSHostingView(rootView: ScarecrowCaptureAudioPopover(model: model))
        host.frame = NSRect(x: 0, y: 0, width: 280, height: 480)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        defer { window.contentView = nil; window.close() }

        await ScarecrowHostingAccessibility.drain(host)
        let initialText = try await renderedText(in: host)
        XCTAssertTrue(initialText.contains("Applied gain unknown"))
        model.captureIntent.micGain = .high
        model.queuedCaptureEdit = .init(micGain: .high)
        model.pendingMicMute = true
        model.captureNotice = "Audio request failed; applied state requires fresh readback"

        await ScarecrowHostingAccessibility.drain(host)
        let mountedText = ScarecrowHostingAccessibility.text(in: host)
        let pendingVisualText = try await renderedText(
            in: host, customWords: ["gain", "readback"], usesLanguageCorrection: true, renderScale: 4)
        XCTAssertTrue(pendingVisualText.contains("Updating gain"),
                      "The pending gain status must be visible; OCR: \(String(pendingVisualText.prefix(600)))")
        XCTAssertFalse(mountedText.contains("Desired"))
        XCTAssertFalse(mountedText.contains("Applied: "))
        XCTAssertFalse(mountedText.contains("0.5"))
        XCTAssertFalse(mountedText.contains("2.0"))
        attachRender(host, named: "audio-pending-error-top-280x480.png")

        try scrollAudioDocumentToBottom(host)
        await ScarecrowHostingAccessibility.drain(host)
        let failureVisualText = try ScarecrowRenderedText.read(
            host, customWords: ["gain", "readback"], usesLanguageCorrection: true)
        XCTAssertTrue(failureVisualText.contains("Audio request failed; applied state requires fresh readback"),
                      "The failure notice must render after scrolling to it; OCR: \(String(failureVisualText.prefix(600)))")
        attachRender(host, named: "audio-pending-error-bottom-280x480.png")

        let buttons = descendants(host).compactMap { $0 as? ScarecrowCaptureAction.Button }
        let mute = try XCTUnwrap(buttons.first { $0.identifier?.rawValue == "scarecrow.audio.mic.mute" })
        XCTAssertEqual(mute.accessibilityLabel(), "Unmute microphone")
        XCTAssertEqual(mute.accessibilityValue() as? String, "Changing")
        XCTAssertTrue(mute.isSelected)
        let high = try XCTUnwrap(buttons.first {
            $0.identifier?.rawValue == "scarecrow.audio.mic.gain.high"
        })
        XCTAssertEqual(high.accessibilityValue() as? String, "Selected; updating")
    }

    private func descendants(_ view: NSView) -> [NSView] {
        [view] + view.subviews.flatMap(descendants)
    }

    private func renderedText(
        in host: NSView,
        customWords: [String] = [],
        usesLanguageCorrection: Bool = false,
        renderScale: CGFloat = 1
    ) async throws -> String {
        let deadline = Date().addingTimeInterval(0.25)
        repeat {
            settle(host)
            try? await Task.sleep(for: .milliseconds(5))
        } while Date() < deadline
        return try ScarecrowRenderedText.read(
            host, customWords: customWords, usesLanguageCorrection: usesLanguageCorrection,
            renderScale: renderScale)
    }

    private func settle(_ host: NSView) {
        host.layoutSubtreeIfNeeded()
        host.window?.displayIfNeeded()
        _ = RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.005))
    }

    private func scrollAudioDocumentToBottom(_ host: NSView) throws {
        let scrollViews = descendants(host).compactMap { $0 as? NSScrollView }
        XCTAssertEqual(scrollViews.count, 1, "Audio popover must have one mounted scroll view")
        let scroll = try XCTUnwrap(scrollViews.first)
        XCTAssertTrue(scroll.window === host.window, "Scroll view must belong to the mounted Audio host")
        scroll.layoutSubtreeIfNeeded()
        let document = try XCTUnwrap(scroll.documentView)
        XCTAssertTrue(document.enclosingScrollView === scroll,
                      "The scroll target must be the document mounted in the Audio scroll view")
        let clip = scroll.contentView
        let maximumY = max(0, document.bounds.height - clip.bounds.height)
        clip.scroll(to: NSPoint(x: clip.bounds.origin.x, y: maximumY))
        scroll.reflectScrolledClipView(clip)
    }

    private func attachRender(_ host: NSView, named name: String) {
        host.layoutSubtreeIfNeeded()
        guard let bitmap = host.bitmapImageRepForCachingDisplay(in: host.bounds) else {
            XCTFail("Could not create the synthetic audio render attachment")
            return
        }
        host.cacheDisplay(in: host.bounds, to: bitmap)
        guard let png = bitmap.representation(using: .png, properties: [:]) else {
            XCTFail("Could not encode the synthetic audio render attachment")
            return
        }
        let attachment = XCTAttachment(data: png, uniformTypeIdentifier: "public.png")
        attachment.name = name
        attachment.lifetime = .keepAlways
        add(attachment)
    }

    private func assertColor(_ actual: CGColor?, matches expected: Color,
                             file: StaticString = #filePath, line: UInt = #line) {
        guard let actual,
              let actualColor = NSColor(cgColor: actual)?.usingColorSpace(.sRGB),
              let expectedColor = NSColor(expected).usingColorSpace(.sRGB) else {
            XCTFail("Audio action must expose a resolved design-token color", file: file, line: line)
            return
        }
        XCTAssertEqual(actualColor.redComponent, expectedColor.redComponent, accuracy: 0.02, file: file, line: line)
        XCTAssertEqual(actualColor.greenComponent, expectedColor.greenComponent, accuracy: 0.02, file: file, line: line)
        XCTAssertEqual(actualColor.blueComponent, expectedColor.blueComponent, accuracy: 0.02, file: file, line: line)
    }
}
