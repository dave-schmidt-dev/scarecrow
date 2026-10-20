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

    func testRoutingV1StatesAndExactIdentitiesStayRuntimeDerived() throws {
        let model = CaptureFakeBridge.model(CaptureFakeBridge())
        model.capabilities.insert("capture_routing_details_v1")
        for state in ["pending", "active", "failed", "unsupported"] {
            model.captureSnapshot = try routingSnapshot(state)
            XCTAssertEqual(model.desiredRoutingMode, .include)
            XCTAssertEqual(model.selectedCaptureApps(mode: .include), ["test.synthetic.music", "test.absent"])
            XCTAssertFalse(try XCTUnwrap(model.captureApps.first).isSelectable)
            XCTAssertNil(model.captureApps.first?.bundleID)
            XCTAssertFalse(try XCTUnwrap(model.captureApps.first { $0.bundleID == "com.zerodelta.scarecrow.mac" }).isSelectable)
            XCTAssertEqual(model.captureSnapshot?.routing?.applied != nil, state == "active")
            XCTAssertEqual(model.captureRoutingLabel.contains("applied"), state == "active")
            if state == "pending" { XCTAssertEqual(model.captureRoutingLabel, "Updating app selection…") }
            if state == "failed" { XCTAssertTrue(model.captureRoutingLabel.contains("failed")) }
        }
        model.captureSnapshot = try routingSnapshot("active")
        model.captureRefreshRequired = true
        XCTAssertTrue(model.captureRoutingLabel.contains("unknown"))
    }

    func testRoutingV1RejectsMissingStaleOrContradictoryEvidence() throws {
        for field in ["preferences_revision", "inventory_revision", "inventory_generation", "capture_generation"] {
            XCTAssertThrowsError(try routingSnapshot("active") { payload in
                var routing = payload["routing"] as! [String: Any]
                var receipt = routing["receipt"] as! [String: Any]
                receipt[field] = 999; routing["receipt"] = receipt; payload["routing"] = routing
            })
        }
        for key in ["receipt", "applied", "timing"] {
            XCTAssertThrowsError(try routingSnapshot("active") { payload in
                var routing = payload["routing"] as! [String: Any]
                routing[key] = NSNull(); payload["routing"] = routing
            })
        }
        XCTAssertThrowsError(try routingSnapshot("active") { $0["routing_details_version"] = true })
        XCTAssertThrowsError(try routingSnapshot("active") { $0["routing_details_version"] = 2 })
        XCTAssertThrowsError(try routingSnapshot("active") { payload in
            var routing = payload["routing"] as! [String: Any]
            routing["state"] = "pending"; payload["routing"] = routing
        })
        XCTAssertThrowsError(try routingSnapshot("active") { $0.removeValue(forKey: "routing_details_version") })
    }

    func testRoutingPickerRetainsChoicesInCompactOffscreenRender() throws {
        let model = CaptureFakeBridge.model(CaptureFakeBridge())
        model.capabilities.insert("capture_routing_details_v1")
        model.captureSnapshot = try routingSnapshot("pending")
        for width in [280, 380] {
            let host = NSHostingView(rootView: ScarecrowCaptureAudioPopover(model: model))
            host.frame = NSRect(x: 0, y: 0, width: width, height: 480)
            host.layoutSubtreeIfNeeded()
            let bitmap = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
            host.cacheDisplay(in: host.bounds, to: bitmap)
            XCTAssertEqual(bitmap.size.width, CGFloat(width))
            XCTAssertGreaterThanOrEqual(bitmap.pixelsWide, width)
            for button in descendants(host).compactMap({ $0 as? ScarecrowCaptureAction.Button }) {
                let rect = host.convert(button.bounds, from: button)
                XCTAssertGreaterThanOrEqual(rect.minX, -1)
                XCTAssertLessThanOrEqual(rect.maxX, CGFloat(width) + 1)
            }
            XCTAssertEqual(model.selectedCaptureApps(mode: .include), ["test.synthetic.music", "test.absent"])
            XCTAssertEqual(model.captureRoutingLabel, "Updating app selection…")
        }
    }

    /// CLEAR-MAC-3: an applied mute reads as selected with its state beside it, there is one
    /// microphone choice, and a lost recorder draws every control in the disabled palette.
    func testAppliedMuteIsSelectedAndDisconnectedControlsLookDisabled() async throws {
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        try await bridge.hydrate(model)
        model.captureSnapshot = try CaptureFakeBridge.snapshot(micMuted: true)
        let host = NSHostingView(rootView: ScarecrowCaptureAudioPopover(model: model))
        host.frame = NSRect(x: 0, y: 0, width: 380, height: 480)
        host.appearance = NSAppearance(named: .darkAqua)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        defer { window.contentView = nil; window.close() }
        await ScarecrowHostingAccessibility.drain(host)

        var buttons = descendants(host).compactMap { $0 as? ScarecrowCaptureAction.Button }
        let mute = try XCTUnwrap(buttons.first { $0.identifier?.rawValue == "scarecrow.audio.mic.mute" })
        XCTAssertEqual(mute.accessibilityLabel(), "Unmute microphone")
        XCTAssertEqual(mute.accessibilityValue() as? String, "Muted")
        XCTAssertTrue(mute.isSelected)
        assertColor(mute.layer?.backgroundColor, matches: Color.scarecrowAccent)
        let systemMute = try XCTUnwrap(buttons.first { $0.identifier?.rawValue == "scarecrow.audio.sys.mute" })
        XCTAssertEqual(systemMute.accessibilityValue() as? String, "On")
        XCTAssertFalse(systemMute.isSelected)
        let pickers = descendants(host).compactMap { $0 as? ScarecrowCaptureInputPicker.Picker }
        XCTAssertEqual(pickers.count, 1, "Audio offers exactly one microphone choice")

        model.connectionState = .disconnected
        await ScarecrowHostingAccessibility.drain(host)
        buttons = descendants(host).compactMap { $0 as? ScarecrowCaptureAction.Button }
        let controls = buttons.filter { $0.identifier?.rawValue != "scarecrow.audio.dismiss" }
        XCTAssertFalse(controls.isEmpty)
        for button in controls {
            let id = button.identifier?.rawValue ?? "audio action"
            XCTAssertFalse(button.isEnabled, "\(id) must be disabled without a recorder")
            assertColor(button.layer?.backgroundColor, matches: Color.scarecrowDisabledBackground)
            assertColor(button.layer?.borderColor, matches: Color.scarecrowBorder)
        }
        let dismiss = try XCTUnwrap(buttons.first { $0.identifier?.rawValue == "scarecrow.audio.dismiss" })
        XCTAssertTrue(dismiss.isEnabled, "Close stays available")
        XCTAssertFalse(descendants(host).compactMap { $0 as? ScarecrowCaptureInputPicker.Picker }.contains(where: \.isEnabled))
        let inputStatus = descendants(host).compactMap { $0 as? NSTextField }
            .first { $0.identifier?.rawValue == "scarecrow.audio.input.status" }
        XCTAssertEqual(inputStatus?.stringValue, "Microphone unavailable")
    }

    private func routingSnapshot(_ state: String,mutate: (inout [String: Any]) -> Void = { _ in }) throws -> ScarecrowCaptureSnapshot {
        let selection: [String: Any] = ["routing_mode": "include", "include_bundle_ids": ["test.synthetic.music", "test.absent"], "exclude_bundle_ids": []]
        var routing: [String: Any] = ["desired": selection, "state": state, "applied": NSNull(), "timing": ["availability": "unavailable"]]
        if state == "active" {
            routing["applied"] = selection
            routing["receipt"] = ["candidate_id": String(repeating: "a", count: 40), "tap_id": 31, "tap_uuid": "synthetic", "aggregate_id": 71,
                "preferences_revision": 7, "inventory_revision": 3, "inventory_generation": 4, "capture_generation": 41,
                "restoration_verified": true, "evidence_kind": "catap-readback", "operation_id": "synthetic-op", "operation_generation": 1]
            routing["timing"] = ["availability": "available", "evidence_kind": "archive_write_ack", "capture_generation": 41,
                "routing_revision": "7", "clock_epoch_id": "synthetic-epoch", "sample_rate": 48000,
                "sample_count": 48000, "archive_sample_start": 0, "monotonic_start_ns": 1, "monotonic_end_ns": 1000000001]
        }
        var payload: [String: Any] = ["routing_details_version": 1, "preferences": selection.merging(["schema_version": 1, "revision": 7]) { _, new in new },
            "recording": true, "capture_generation": 41, "routing": routing,
            "inventory": ["availability": "available", "revision": 3, "generation": 4, "apps": [
                ["bundle_id": NSNull(), "selectable": false, "pids": [19]],
                ["bundle_id": "com.zerodelta.scarecrow.mac", "selectable": true],
                ["bundle_id": "test.synthetic.music", "selectable": true, "output_active": NSNull()]]]]
        mutate(&payload)
        let frame: [String: Any] = ["protocol": "scarecrow.native.bridge", "version": 1, "type": "response", "command": "capture_snapshot", "request_id": "synthetic-v1", "ok": true, "payload": payload]
        let event = try ScarecrowBridgeFrameParser.parse(JSONSerialization.data(withJSONObject: frame))
        return try XCTUnwrap(event?.captureSnapshot)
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
