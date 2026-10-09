import AppKit
import SwiftUI
import XCTest
@testable import ScarecrowMac

@MainActor
final class CaptureFakePermission: ScarecrowMacMicrophonePermissionProviding {
    var recordingPermission: ScarecrowMacMicrophonePermissionState = .allowed
    func requestRecordingPermission() async -> Bool { true }
}

/// Every send is acknowledged explicitly; barriers observe dispatch, never elapsed time.
@MainActor
final class CaptureFakeBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    struct Call {
        let name: String
        let payload: [String: String]
        let continuation: CheckedContinuation<Void, Error>
    }
    var calls: [Call] = []
    var barriers: [(Int, CheckedContinuation<Void, Never>)] = []
    var completedCalls: Set<Int> = []
    var completionBarriers: [(Int, CheckedContinuation<Void, Never>)] = []
    func connect() async {}
    func disconnect() { onConnectionState?(.disconnected) }
    func reconfigure(recordingsDirectory: URL) async {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {}
    func send(command: String, payload: [String: String]) async throws {
        let index = calls.count
        defer {
            completedCalls.insert(index)
            let ready = completionBarriers.filter { $0.0 == index }
            completionBarriers.removeAll { $0.0 == index }
            for (_, barrier) in ready { barrier.resume() }
        }
        try await withCheckedThrowingContinuation { continuation in
            calls.append(.init(name: command, payload: payload, continuation: continuation))
            let ready = barriers.filter { calls.count > $0.0 }
            barriers.removeAll { calls.count > $0.0 }
            for (_, barrier) in ready { barrier.resume() }
        }
    }
    func dispatched(_ index: Int) async {
        if calls.count > index { return }
        await withCheckedContinuation { barriers.append((index, $0)) }
    }
    func completed(_ index: Int) async {
        if completedCalls.contains(index) { return }
        await withCheckedContinuation { completionBarriers.append((index, $0)) }
    }
    func finish(_ index: Int, error: Error? = nil) {
        if let error { calls[index].continuation.resume(throwing: error) }
        else { calls[index].continuation.resume() }
    }
    static func model(_ bridge: CaptureFakeBridge) -> ScarecrowLocalRecorderViewModel {
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge, microphonePermission: CaptureFakePermission())
        model.connectionState = .connected
        model.runtimeState = .recording
        model.capabilities = ["capture_snapshot", "capture_preferences_update", "mute", "gain", "input_devices", "switch_input"]
        model.inputDevices = [.init(id: 7, name: "Synthetic microphone"), .init(id: 8, name: "Synthetic alternate")]
        model.hasLoadedInputDevices = true
        return model
    }
    static func snapshot(revision: Int = 0, generation: Int? = 41, gain: String = "normal",
                         applied: Double? = 1, device: Int = 7, inventoryRevision: Int = 1,
                         routingMode: String = "all", emptyInventory: Bool = false) throws -> ScarecrowCaptureSnapshot {
        let payload: [String: Any] = [
            "preferences": ["schema_version": 1, "revision": revision, "routing_mode": routingMode,
                            "include_bundle_ids": ["test.synthetic.absent"], "exclude_bundle_ids": [],
                            "mic_gain": gain, "sys_gain": "normal"],
            "inventory": ["availability": "available", "revision": inventoryRevision, "generation": 1,
                          "apps": emptyInventory ? [] : [
                              ["bundle_id": "com.zerodelta.scarecrow.mac", "selectable": false],
                              ["bundle_id": "test.synthetic.music", "running": true, "output_active": true, "selectable": true]]],
            "capture_generation": generation as Any? ?? NSNull(), "active_device_id": device,
            "gain": ["mic": ["state": "applied", "applied": applied as Any? ?? NSNull()]],
            "mute": ["mic": ["applied": false], "sys": ["applied": false]],
            "routing": ["state": "unsupported", "applied": NSNull(), "timing": ["availability": "unavailable"]],
        ]
        return try JSONDecoder().decode(ScarecrowCaptureSnapshot.self, from: JSONSerialization.data(withJSONObject: payload))
    }
    func reply(_ snapshot: ScarecrowCaptureSnapshot?, command: String, id: String = UUID().uuidString,
               ok: Bool = true, state: ScarecrowBridgeRuntimeState = .recording) {
        onEvent?(.init(name: "command_response", state: state, text: nil, source: nil,
                       micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
                       activeInputID: snapshot?.activeDeviceID, success: ok, requestID: id,
                       responseCommand: command, captureSnapshot: snapshot))
    }
    func hydrate(_ model: ScarecrowLocalRecorderViewModel) async throws {
        model.requestCaptureSnapshot()
        await dispatched(0)
        reply(try Self.snapshot(), command: "capture_snapshot")
        finish(0)
        await model.automaticMetadataRefreshTask?.value
    }
}

@MainActor
final class ScarecrowCaptureRenderTests: XCTestCase {
    func testMountedAudioCopyDescribesSavedPreferencesAndPermissionWithoutClaimingAppliedRouting() throws {
        for (mode, expected) in [("all", "all apps"), ("include", "include selected apps"),
                                 ("exclude", "exclude selected apps"), ("unavailable", "unavailable")] {
            for permission in [ScarecrowMacMicrophonePermissionState.allowed, .notRequested, .denied] {
                let bridge = CaptureFakeBridge()
                let model = CaptureFakeBridge.model(bridge)
                model.captureSnapshot = mode == "unavailable" ? nil : try CaptureFakeBridge.snapshot(routingMode: mode)
                model.microphonePermissionState = permission
                // An unacknowledged edit cannot be presented as the saved preference.
                model.captureIntent.routingMode = mode == "include" ? .exclude : .include
                let host = NSHostingView(rootView: ScarecrowCaptureAudioPopover(model: model))
                host.frame = NSRect(x: 0, y: 0, width: 280, height: 520)
                let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
                window.isReleasedWhenClosed = false
                window.contentView = host
                defer { window.contentView = nil; window.close() }
                host.layoutSubtreeIfNeeded()
                let bitmap = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
                host.cacheDisplay(in: host.bounds, to: bitmap)
                let displayed = displayedAudioText(in: host)
                if mode == "unavailable" {
                    XCTAssertTrue(displayed.contains("App filtering isn't available yet. Scarecrow records all system audio."),
                                  "Mounted Audio AX strings: \(displayed)")
                    XCTAssertFalse(displayed.contains("Saved app preference unavailable"))
                    XCTAssertFalse(displayed.contains("Saved preferences only. Runtime filtering unsupported; applied routing and source timing unavailable."))
                } else {
                    XCTAssertTrue(displayed.contains("Saved preference: \(expected)"),
                                  "Mounted Audio AX strings: \(displayed)")
                    XCTAssertTrue(displayed.contains(
                        "Saved preferences only. Runtime filtering unsupported; applied routing and source timing unavailable."))
                }
                XCTAssertTrue(displayed.contains(
                    "Microphone permission: \(permission.label). Level meters show detected sound."),
                              "Mounted Audio AX strings: \(displayed)")
                XCTAssertNil(model.captureSnapshot?.routing?.applied)
                XCTAssertTrue(bridge.calls.isEmpty)
            }
        }
    }

    func testActualPopoverBoundsAndAccessibleOwnerActionsAtBothWidths() async throws {
        for width in [400, 280] {
            let bridge = CaptureFakeBridge()
            let model = CaptureFakeBridge.model(bridge)
            try await bridge.hydrate(model)
            let host = NSHostingView(rootView: ScarecrowCaptureAudioPopover(model: model))
            host.frame = NSRect(x: 0, y: 0, width: width, height: 520)
            let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
            window.isReleasedWhenClosed = false
            window.contentView = host
            defer { window.contentView = nil; window.close() }
            XCTAssertTrue(host.window === window)
            host.layoutSubtreeIfNeeded()
            let bitmap = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
            host.cacheDisplay(in: host.bounds, to: bitmap)
            host.layoutSubtreeIfNeeded()
            try retainCapturePNG(host, model: model, width: width, scenario: "applied-normal")
            let buttons = descendants(host).compactMap { $0 as? ScarecrowCaptureAction.Button }
            let high = try XCTUnwrap(buttons.first { $0.identifier?.rawValue == "scarecrow.audio.mic.gain.high" })
            XCTAssertEqual(high.accessibilityLabel(), "High")
            XCTAssertTrue(high.acceptsFirstResponder)
            XCTAssertTrue(high.isEnabled)
            for button in buttons {
                let rect = host.convert(button.bounds, from: button)
                XCTAssertGreaterThan(rect.width, 20, button.title)
                XCTAssertGreaterThan(rect.height, 16, button.title)
                XCTAssertGreaterThanOrEqual(rect.minX, -1, button.title)
                XCTAssertLessThanOrEqual(rect.maxX, CGFloat(width) + 1, button.title)
            }
            let notices = descendants(host).compactMap { $0 as? NSTextField }
            for id in ["physical-mic-warning", "self-exclusion", "routing.unsupported"] {
                let notice = try XCTUnwrap(notices.first { $0.accessibilityIdentifier() == "scarecrow.audio.\(id)" })
                XCTAssertFalse(notice.stringValue.isEmpty)
                XCTAssertEqual(notice.accessibilityLabel(), notice.stringValue)
                let rect = host.convert(notice.bounds, from: notice)
                XCTAssertGreaterThanOrEqual(rect.height, 20, id)
                let font = try XCTUnwrap(notice.font)
                let textBounds = (notice.stringValue as NSString).boundingRect(
                    with: NSSize(width: notice.bounds.width, height: .greatestFiniteMagnitude),
                    options: [.usesLineFragmentOrigin, .usesFontLeading], attributes: [.font: font])
                XCTAssertGreaterThanOrEqual(font.pointSize, NSFont.preferredFont(forTextStyle: .body).pointSize, id)
                XCTAssertGreaterThanOrEqual(notice.bounds.height, ceil(textBounds.height), id)
                XCTAssertGreaterThanOrEqual(rect.minX, 0, id)
                XCTAssertLessThanOrEqual(rect.maxX, CGFloat(width), id)
                let geometry = try revealNotice(notice, in: host, id: id)
                try retainCapturePNG(host, model: model, width: width, scenario: "notice-\(id)",
                                     notice: notice, scrollGeometry: geometry)
            }
            try retainCapturePNG(host, model: model, width: width, scenario: "routing-unsupported")
            XCTAssertTrue(buttons.contains { $0.identifier?.rawValue == "scarecrow.audio.mode.include" })
            XCTAssertTrue(buttons.contains { $0.identifier?.rawValue == "scarecrow.audio.sys.mute" })
            XCTAssertTrue(high.accessibilityPerformPress())
            await bridge.dispatched(1)
            XCTAssertEqual(bridge.calls[1].name, "capture_preferences_update")
            XCTAssertTrue(bridge.calls[1].payload["changes"]?.contains("high") == true)
            bridge.reply(try CaptureFakeBridge.snapshot(revision: 1, gain: "high", applied: 2), command: "capture_preferences_update")
            bridge.finish(1)
            await model.automaticMetadataRefreshTask?.value
            XCTAssertEqual(model.appliedMicGain, 2)
            if captureRenderDirectory != nil {
                _ = high.scrollToVisible(high.bounds)
                try retainCapturePNG(host, model: model, width: width, scenario: "applied-high")
                try retainUnavailableCapturePNG(width: width)
            }
            let dismiss = try XCTUnwrap(buttons.first { $0.identifier?.rawValue == "scarecrow.audio.dismiss" })
            model.showsAudioControls = true
            let key = try XCTUnwrap(NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: [], timestamp: 0,
                                                    windowNumber: 0, context: nil, characters: "\u{1b}",
                                                    charactersIgnoringModifiers: "\u{1b}", isARepeat: false, keyCode: 53))
            XCTAssertTrue(dismiss.performKeyEquivalent(with: key))
            XCTAssertFalse(model.showsAudioControls)
        }
    }

    func testSyntheticParentCompositionsKeepPopoverAndInputReachable() throws {
        for width in [720, 1150] {
            let bridge = CaptureFakeBridge()
            let model = CaptureFakeBridge.model(bridge)
            model.captureSnapshot = try CaptureFakeBridge.snapshot()
            let host = NSHostingView(rootView: HStack {
                ScarecrowCaptureAudioPopover(model: model).frame(width: 280, height: 520)
                Text("Synthetic transcript").frame(maxWidth: .infinity)
            })
            host.frame = NSRect(x: 0, y: 0, width: width, height: 560)
            host.layoutSubtreeIfNeeded()
            let bitmap = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
            host.cacheDisplay(in: host.bounds, to: bitmap)
            let input = try XCTUnwrap(descendants(host).compactMap { $0 as? ScarecrowCaptureInputPicker.Picker }.first)
            XCTAssertEqual(input.accessibilityIdentifier(), "scarecrow.audio.input")
            XCTAssertEqual(input.numberOfItems, 2)
            XCTAssertTrue(input.isEnabled)
            let rect = host.convert(input.bounds, from: input)
            XCTAssertGreaterThan(rect.width, 40)
            XCTAssertLessThanOrEqual(rect.maxX, 281)
        }
    }

    func testEveryNativeControlKeyboardAndAccessibilityActionDispatchesRealOwner() async throws {
        let choices = ["mic.mute", "sys.mute", "mic.gain.low", "mic.gain.normal", "mic.gain.high",
                       "sys.gain.low", "sys.gain.normal", "sys.gain.high", "mode.include", "mode.exclude",
                       "app.test.synthetic.music"]
        for choice in choices {
            let bridge = CaptureFakeBridge(); let model = CaptureFakeBridge.model(bridge)
            try await bridge.hydrate(model)
            let host = NSHostingView(rootView: ScarecrowCaptureAudioPopover(model: model))
            host.frame = NSRect(x: 0, y: 0, width: 280, height: 400)
            host.layoutSubtreeIfNeeded()
            let bitmap = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
            host.cacheDisplay(in: host.bounds, to: bitmap)
            let buttons = descendants(host).compactMap { $0 as? ScarecrowCaptureAction.Button }
            let button = try XCTUnwrap(buttons.first { $0.identifier?.rawValue == "scarecrow.audio.\(choice)" })
            XCTAssertTrue(button.acceptsFirstResponder)
            XCTAssertNotNil(button.accessibilityLabel())
            XCTAssertTrue(button.isEnabled)
            let space = try XCTUnwrap(NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: [], timestamp: 0,
                windowNumber: 0, context: nil, characters: " ", charactersIgnoringModifiers: " ", isARepeat: false, keyCode: 49))
            button.keyDown(with: space)
            await bridge.dispatched(1)
            let isMute = choice.hasSuffix("mute")
            XCTAssertEqual(bridge.calls[1].name, isMute ? "mute" : "capture_preferences_update")
            if isMute {
                XCTAssertEqual(bridge.calls[1].payload["muted"], "true")
                bridge.finish(1)
                await bridge.dispatched(2)
                XCTAssertEqual(bridge.calls[2].name, "capture_snapshot")
                bridge.reply(try CaptureFakeBridge.snapshot(), command: "capture_snapshot")
                bridge.finish(2)
            } else {
                let encoded = try ScarecrowBridgeFrameParser.command(bridge.calls[1].name, payload: bridge.calls[1].payload, requestID: "render-action")
                let object = try XCTUnwrap(JSONSerialization.jsonObject(with: encoded) as? [String: Any])
                let payload = try XCTUnwrap(object["payload"] as? [String: Any])
                let changes = try XCTUnwrap(payload["changes"] as? [String: Any])
                XCTAssertEqual(ScarecrowCaptureWire.integer(payload["expected_revision"]), 0)
                if choice.contains("gain") {
                    let parts = choice.split(separator: ".")
                    XCTAssertEqual(changes["\(parts[0])_gain"] as? String, String(parts[2]))
                } else if choice.contains("mode") {
                    XCTAssertEqual(changes["routing_mode"] as? String, String(choice.split(separator: ".").last!))
                } else {
                    XCTAssertEqual(changes["exclude_bundle_ids"] as? [String], ["test.synthetic.music"])
                }
                bridge.reply(try CaptureFakeBridge.snapshot(revision: 1), command: "capture_preferences_update")
                bridge.finish(1)
            }
            await model.automaticMetadataRefreshTask?.value
            let selfRow = try XCTUnwrap(buttons.first { $0.identifier?.rawValue == "scarecrow.audio.app.com.zerodelta.scarecrow.mac" })
            XCTAssertFalse(selfRow.isEnabled)
            XCTAssertTrue(model.captureInventoryLabel.contains("unsupported"))
            // Scrolling must reveal the last real native control in the constrained viewport.
            let last = try XCTUnwrap(buttons.first { $0.identifier?.rawValue == "scarecrow.audio.app.test.synthetic.absent" })
            _ = last.scrollToVisible(last.bounds)
            host.layoutSubtreeIfNeeded()
            let visible = last.visibleRect
            XCTAssertGreaterThan(visible.width, 20)
            XCTAssertGreaterThan(visible.height, 16)
        }
        let bridge = CaptureFakeBridge(); let model = CaptureFakeBridge.model(bridge)
        try await bridge.hydrate(model)
        let host = NSHostingView(rootView: ScarecrowCaptureAudioPopover(model: model))
        host.frame = NSRect(x: 0, y: 0, width: 280, height: 520)
        host.layoutSubtreeIfNeeded()
        let bitmap = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
        host.cacheDisplay(in: host.bounds, to: bitmap)
        let picker = try XCTUnwrap(descendants(host).compactMap { $0 as? ScarecrowCaptureInputPicker.Picker }.first)
        let down = try XCTUnwrap(NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: [], timestamp: 0,
            windowNumber: 0, context: nil, characters: "\u{f701}", charactersIgnoringModifiers: "\u{f701}", isARepeat: false, keyCode: 125))
        picker.keyDown(with: down)
        await bridge.dispatched(1)
        XCTAssertEqual(bridge.calls[1].name, "switch_input")
        XCTAssertEqual(bridge.calls[1].payload["device_id"], "8")
        XCTAssertEqual(model.selectedInputID, 7); XCTAssertEqual(model.pendingInputID, 8)
        bridge.finish(1); await bridge.dispatched(2)
        bridge.reply(try CaptureFakeBridge.snapshot(device: 8), command: "capture_snapshot")
        bridge.finish(2); await model.automaticMetadataRefreshTask?.value
        XCTAssertEqual(model.selectedInputID, 8)
    }

    private func noticeGeometry(_ notice: NSTextField, in host: NSView, stage: String,
                                proposed: NSRect? = nil, constrained: NSRect? = nil) throws -> [String: Any] {
        let scroll = try XCTUnwrap(notice.enclosingScrollView)
        let document = try XCTUnwrap(scroll.documentView)
        let clip = scroll.contentView
        return [
            "stage": stage, "window_attached": host.window != nil,
            "window_visible": host.window?.isVisible ?? false,
            "window_number": host.window?.windowNumber ?? 0,
            "scroll_class": String(describing: type(of: scroll)),
            "document_class": String(describing: type(of: document)),
            "clip_class": String(describing: type(of: clip)),
            "scroll_identity": String(describing: ObjectIdentifier(scroll)),
            "document_identity": String(describing: ObjectIdentifier(document)),
            "clip_identity": String(describing: ObjectIdentifier(clip)),
            "host_bounds": NSStringFromRect(host.bounds),
            "document_frame": NSStringFromRect(document.frame),
            "document_bounds": NSStringFromRect(document.bounds), "document_flipped": document.isFlipped,
            "clip_bounds": NSStringFromRect(clip.bounds), "clip_flipped": clip.isFlipped,
            "notice_bounds": NSStringFromRect(notice.bounds),
            "notice_alignment_insets": String(describing: notice.alignmentRectInsets),
            "notice_content_in_clip": NSStringFromRect(clip.convert(notice.alignmentRect(forFrame: notice.bounds), from: notice)),
            "notice_in_document": NSStringFromRect(document.convert(notice.bounds, from: notice)),
            "notice_in_clip": NSStringFromRect(clip.convert(notice.bounds, from: notice)),
            "field_clip_intersection": NSStringFromRect(clip.bounds.intersection(clip.convert(notice.bounds, from: notice))),
            "cell_drawing_rect_diagnostic_only": NSStringFromRect(try XCTUnwrap(notice.cell).drawingRect(forBounds: notice.bounds)),
            "proposed_clip_bounds": proposed.map(NSStringFromRect) as Any? ?? NSNull(),
            "constrained_clip_bounds": constrained.map(NSStringFromRect) as Any? ?? NSNull(),
        ]
    }

    private func revealNotice(_ notice: NSTextField, in host: NSView, id: String) throws -> [[String: Any]] {
        let scroll = try XCTUnwrap(notice.enclosingScrollView, "Actual notice scroll owner missing: \(id)")
        let document = try XCTUnwrap(scroll.documentView)
        let clip = scroll.contentView
        let target = document.convert(notice.bounds, from: notice)
        var proposed = clip.bounds
        proposed.origin.y = target.minY
        let constrained = clip.constrainBoundsRect(proposed)
        var geometry = [try noticeGeometry(notice, in: host, stage: "before-scroll", proposed: proposed, constrained: constrained)]
        clip.scroll(to: constrained.origin)
        geometry.append(try noticeGeometry(notice, in: host, stage: "immediately-after-scroll"))
        scroll.reflectScrolledClipView(clip)
        geometry.append(try noticeGeometry(notice, in: host, stage: "after-reflect"))
        host.layoutSubtreeIfNeeded()
        geometry.append(try noticeGeometry(notice, in: host, stage: "after-layout"))
        try assertNoticeInClip(notice, id: id)
        return geometry
    }

    private func assertNoticeInClip(_ notice: NSTextField, id: String) throws {
        let clip = try XCTUnwrap(notice.enclosingScrollView).contentView
        let fieldRect = clip.convert(notice.alignmentRect(forFrame: notice.bounds), from: notice)
        let visible = clip.bounds.intersection(fieldRect)
        XCTAssertGreaterThanOrEqual(visible.height, 20, id)
        // Native alignment content excludes decoration; outer NSTextField bounds can start at -2.
        // Body font and measured text fit are checked above; this does not fabricate glyph coordinates.
        XCTAssertGreaterThanOrEqual(fieldRect.minX, clip.bounds.minX, id)
        XCTAssertLessThanOrEqual(fieldRect.maxX, clip.bounds.maxX, id)
        XCTAssertGreaterThanOrEqual(fieldRect.minY, clip.bounds.minY, id)
        XCTAssertLessThanOrEqual(fieldRect.maxY, clip.bounds.maxY, id)
    }

    /// Output retention is explicitly enabled by the captain's accumulated gate.
    private var captureRenderDirectory: String? {
        ProcessInfo.processInfo.environment["SCARECROW_CAPTURE_RENDER_DIR"]
    }

    private func retainCapturePNG(_ host: NSView, model: ScarecrowLocalRecorderViewModel,
                                  width: Int, scenario: String, notice: NSTextField? = nil,
                                  scrollGeometry: [[String: Any]] = []) throws {
        guard let path = captureRenderDirectory else { return }
        XCTAssertTrue((path as NSString).isAbsolutePath, "Capture render output must be an explicit absolute directory")
        guard (path as NSString).isAbsolutePath else { return }
        let directory = URL(fileURLWithPath: path, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        var geometry = scrollGeometry
        if let notice { geometry.append(try noticeGeometry(notice, in: host, stage: "before-retain-layout")) }
        host.layoutSubtreeIfNeeded()
        if let notice { geometry.append(try noticeGeometry(notice, in: host, stage: "before-cache")) }
        let bitmap = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
        host.effectiveAppearance.performAsCurrentDrawingAppearance {
            host.cacheDisplay(in: host.bounds, to: bitmap)
        }
        if let notice {
            geometry.append(try noticeGeometry(notice, in: host, stage: "after-cache"))
            try assertNoticeInClip(notice, id: notice.accessibilityIdentifier())
        }
        let filename = "capture-synthetic-\(width)-\(scenario)"
        try XCTUnwrap(bitmap.representation(using: .png, properties: [:])).write(
            to: directory.appendingPathComponent(filename + ".png"), options: .atomic)
        let caption: [String: Any] = [
            "evidence_kind": "synthetic-fake-bridge-permission-render",
            "scenario": scenario, "width": width, "height": Int(host.bounds.height),
            "microphone_permission": "fake allowed; no hardware or private source",
            "applied_mic_gain": model.appliedMicGain as Any? ?? NSNull(),
            "applied_system_gain": model.appliedSystemGain as Any? ?? NSNull(),
            "gain_controls_enabled": model.canSetGain,
            "device_controls_enabled": model.canSwitchInput,
            "devices": model.inputDevices.map(\.name),
            "routing_label": model.captureInventoryLabel,
            "runtime_routing": "unqualified; unsupported or unavailable",
            "notice_pixel_visibility": "unverified pending captain pixel inspection; actual field/clip assertions remain required",
            "scroll_geometry": geometry,
        ]
        try JSONSerialization.data(withJSONObject: caption, options: [.prettyPrinted, .sortedKeys]).write(
            to: directory.appendingPathComponent(filename + ".json"), options: .atomic)
    }

    private func retainUnavailableCapturePNG(width: Int) throws {
        guard captureRenderDirectory != nil else { return }
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        model.connectionState = .disconnected
        model.capabilities = []
        model.captureSnapshot = nil
        model.inputDevices = []
        model.hasLoadedInputDevices = false
        XCTAssertNil(model.appliedMicGain)
        XCTAssertFalse(model.canSetGain)
        XCTAssertFalse(model.canSwitchInput)
        XCTAssertFalse(model.canEditCapturePreferences)
        let host = NSHostingView(rootView: ScarecrowCaptureAudioPopover(model: model))
        host.frame = NSRect(x: 0, y: 0, width: width, height: 520)
        try retainCapturePNG(host, model: model, width: width, scenario: "unavailable-disabled")
        let buttons = descendants(host).compactMap { $0 as? ScarecrowCaptureAction.Button }
        let gain = try XCTUnwrap(buttons.first { $0.identifier?.rawValue == "scarecrow.audio.mic.gain.high" })
        XCTAssertFalse(gain.isEnabled)
        let input = try XCTUnwrap(descendants(host).compactMap { $0 as? ScarecrowCaptureInputPicker.Picker }.first)
        XCTAssertFalse(input.isEnabled)
        XCTAssertEqual(input.numberOfItems, 0)
    }

    /// Collect exact strings only from the mounted AppKit and SwiftUI accessibility trees.
    private func displayedAudioText(in root: NSView) -> [String] {
        var seen = Set<ObjectIdentifier>()
        var text: [String] = []
        func value(_ object: NSObject, _ name: String) -> AnyObject? {
            let selector = NSSelectorFromString(name)
            guard object.responds(to: selector) else { return nil }
            return object.perform(selector)?.takeUnretainedValue()
        }
        func walk(_ object: NSObject, depth: Int) {
            guard depth < 32, seen.count < 2_000, seen.insert(ObjectIdentifier(object)).inserted else { return }
            for key in ["accessibilityLabel", "accessibilityValue"] {
                if let string = value(object, key) as? String { text.append(string) }
            }
            if let view = object as? NSView {
                for child in view.subviews { walk(child, depth: depth + 1) }
                for child in NSAccessibility.unignoredChildren(from: view.subviews) as? [NSObject] ?? [] {
                    walk(child, depth: depth + 1)
                }
            }
            for key in ["accessibilityChildren", "accessibilityVisibleChildren", "accessibilityChildrenInNavigationOrder"] {
                for child in value(object, key) as? [NSObject] ?? [] { walk(child, depth: depth + 1) }
            }
        }
        walk(root, depth: 0)
        return text
    }

    func testLiveMirrorTranscriptRendersWithTwoSources() throws {
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        model.annotationSessionID = "/r/session-live"
        let update = try ScarecrowLiveUpdate.decode([
            "kind": "delta",
            "recording_id": "rec-live",
            "address": "/r/session-live",
            "seq": 1,
            "generation": 0,
            "count": 2,
            "prefix_digest": "p1",
            "base_count": 0,
            "base_prefix_digest": "p0",
            "status": "accepted",
            "suppressed": [],
            "delta": [
                "base_projection_digest": NSNull(),
                "projection_digest": "d1",
                "changed": [
                    [
                        "entry_id": "turn-mic",
                        "entry_type": "transcript",
                        "text": "Spoken on microphone",
                        "source": "mic",
                        "elapsed": 1.5,
                        "is_deleted": false
                    ],
                    [
                        "entry_id": "turn-sys",
                        "entry_type": "transcript",
                        "text": "Spoken on system audio",
                        "source": "sys",
                        "elapsed": 3.2,
                        "is_deleted": false
                    ]
                ],
                "removed": [],
                "truncated": false,
            ] as [String: Any],
        ])
        model.apply(event: .init(name: "recording_live", state: nil, text: nil, source: nil, micLevel: nil,
                                 systemLevel: nil, elapsed: nil, decision: nil, liveUpdate: update))
        let turns = try XCTUnwrap(model.captureSpeakerTurns)
        XCTAssertEqual(turns.count, 2)
        XCTAssertEqual(turns[0].speakerName, "Speaker 1")
        XCTAssertEqual(turns[0].source, "mic")
        XCTAssertEqual(turns[1].speakerName, "Speaker 2")
        XCTAssertEqual(turns[1].source, "sys")

        // Render the rows directly: a default ScarecrowMacContentView reads the
        // real Keychain and blocks headless runs on an access prompt.
        let host = NSHostingView(rootView: VStack { ForEach(turns) { ScarecrowSpeakerTurnRow(turn: $0) } })
        host.frame = NSRect(x: 0, y: 0, width: 800, height: 200)
        host.layoutSubtreeIfNeeded()
        let bitmap = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
        host.cacheDisplay(in: host.bounds, to: bitmap)
        XCTAssertGreaterThan(host.fittingSize.height, 0)
    }

    private func descendants(_ view: NSView) -> [NSView] {
        [view] + view.subviews.flatMap { descendants($0) }
    }
}
