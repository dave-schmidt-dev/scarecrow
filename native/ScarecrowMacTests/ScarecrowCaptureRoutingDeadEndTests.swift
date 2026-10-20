import AppKit
import ObjectiveC
import SwiftUI
import XCTest
@_spi(Testing) import ScarecrowShared
@testable import ScarecrowMac

/// ROUTING-DEAD-END: a recorder that cannot filter never offers Only/Except,
/// and a saved filter gets a one-click reset instead of silent mic-only capture.
@MainActor
final class ScarecrowCaptureRoutingDeadEndTests: XCTestCase {
    func testUnavailableRoutingOffersOnlyAllAndBlocksFilterEdits() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        model.captureSnapshot = try snapshot(mode: "all", available: false)
        XCTAssertTrue(model.isAppRoutingUnavailable)
        XCTAssertEqual(model.offeredCaptureRoutingModes, [.all])
        XCTAssertFalse(model.needsCaptureRoutingReset)
        model.selectRoutingMode(.include)
        model.selectRoutingMode(.exclude)
        model.selectCaptureApp(.init(bundleID: "test.synthetic.music", pids: [9], running: true,
                                     outputActive: true, selectable: true), selected: true)
        XCTAssertNil(model.queuedCaptureEdit)
        XCTAssertNil(model.captureIntent.routingMode)
        XCTAssertEqual(model.desiredRoutingMode, .all)
        XCTAssertTrue(bridge.calls.isEmpty)
        let (host, close) = popover(model)
        defer { close() }
        await ScarecrowHostingAccessibility.drain(host)
        let ids = Set(buttons(in: host).compactMap { $0.identifier?.rawValue })
        XCTAssertFalse(ids.contains("scarecrow.audio.routing.include"))
        XCTAssertFalse(ids.contains("scarecrow.audio.routing.exclude"))
        XCTAssertFalse(ids.contains("scarecrow.audio.routing.reset-all"))
        XCTAssertEqual(statusText(in: host), "System audio includes all apps.")
    }

    func testSavedEmptyIncludeOffersResetAndWritesOnlyOnClick() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        model.requestCaptureSnapshot()
        await bridge.dispatched(0)
        bridge.reply(try snapshot(mode: "include", available: false, revision: 2), command: "capture_snapshot")
        bridge.finish(0)
        await model.automaticMetadataRefreshTask?.value
        XCTAssertEqual(bridge.calls.map(\.name), ["capture_snapshot"], "Loading never rewrites saved preferences")
        XCTAssertEqual(model.desiredRoutingMode, .include, "The saved mode is reported, not masked")
        XCTAssertTrue(model.needsCaptureRoutingReset)
        XCTAssertEqual(model.captureRoutingScopeNotice, "System audio off: app filtering unavailable")
        XCTAssertEqual(model.captureRoutingLabel, "System audio off: app filtering unavailable")
        let (host, close) = popover(model)
        defer { close() }
        await ScarecrowHostingAccessibility.drain(host)
        let actions = buttons(in: host)
        let ids = Set(actions.compactMap { $0.identifier?.rawValue })
        XCTAssertFalse(ids.contains("scarecrow.audio.routing.include"))
        XCTAssertFalse(ids.contains("scarecrow.audio.routing.exclude"))
        XCTAssertFalse(descendants(host).contains { $0.accessibilityIdentifier().hasPrefix("scarecrow.audio.app.") })
        XCTAssertFalse(ScarecrowHostingAccessibility.text(in: host).contains("Choose apps"))
        let reset = try XCTUnwrap(actions.first { $0.identifier?.rawValue == "scarecrow.audio.routing.reset-all" })
        XCTAssertTrue(reset.isEnabled)
        attachRender(host, named: "audio-routing-reset-all.png")
        XCTAssertTrue(reset.accessibilityPerformPress())
        await bridge.dispatched(1)
        XCTAssertEqual(bridge.calls[1].name, "capture_preferences_update")
        XCTAssertEqual(bridge.calls[1].payload["expected_revision"], "2")
        XCTAssertEqual(try changes(bridge, at: 1) as NSDictionary, ["routing_mode": "all"] as NSDictionary)
        bridge.reply(try snapshot(mode: "all", available: false, revision: 3), command: "capture_preferences_update")
        bridge.finish(1)
        await model.automaticMetadataRefreshTask?.value
        XCTAssertFalse(model.needsCaptureRoutingReset)
        XCTAssertEqual(model.captureRoutingScopeNotice, "System audio selection: All apps")
        XCTAssertEqual(bridge.calls.count, 2)
    }

    func testFilterQueuedBeforeReadbackIsDroppedWhenRoutingUnavailable() async throws {
        for mode in [ScarecrowCaptureRoutingMode.include, .exclude] {
            let bridge = CaptureFakeBridge()
            let model = CaptureFakeBridge.model(bridge)
            model.selectRoutingMode(mode)
            XCTAssertEqual(model.queuedCaptureEdit?.routingMode, mode, "Unknown readback keeps legacy queuing")
            await bridge.dispatched(0)
            bridge.reply(try snapshot(mode: "all", available: false, revision: 7), command: "capture_snapshot")
            bridge.finish(0)
            await model.automaticMetadataRefreshTask?.value
            XCTAssertEqual(bridge.calls.map(\.name), ["capture_snapshot"], "No filter is saved on a recorder that cannot apply it")
            XCTAssertNil(model.queuedCaptureEdit)
            XCTAssertNil(model.captureIntent.routingMode)
            XCTAssertEqual(model.desiredRoutingMode, .all)
        }
    }

    func testQueuedGainSurvivesWhenOnlyTheFilterIsDropped() async throws {
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        model.selectRoutingMode(.include)
        model.queuedCaptureEdit?.micGain = .high
        await bridge.dispatched(0)
        bridge.reply(try snapshot(mode: "all", available: false, revision: 7), command: "capture_snapshot")
        bridge.finish(0)
        await bridge.dispatched(1)
        XCTAssertEqual(try changes(bridge, at: 1) as NSDictionary, ["mic_gain": "high"] as NSDictionary)
        bridge.reply(try snapshot(mode: "all", available: false, revision: 8), command: "capture_preferences_update")
        bridge.finish(1)
        await model.automaticMetadataRefreshTask?.value
        XCTAssertEqual(bridge.calls.count, 2)
        XCTAssertNil(model.queuedCaptureEdit)
    }

    func testOlderRecorderWithoutAvailabilityKeepsEveryMode() throws {
        let model = CaptureFakeBridge.model(CaptureFakeBridge())
        model.captureSnapshot = try CaptureFakeBridge.snapshot(routingMode: "include")
        XCTAssertNil(model.captureSnapshot?.appRoutingAvailable)
        XCTAssertFalse(model.isAppRoutingUnavailable)
        XCTAssertEqual(model.offeredCaptureRoutingModes, [.all, .include, .exclude])
        XCTAssertFalse(model.needsCaptureRoutingReset)
    }

    func testCaptureScreenNamesMicOnlyAndOffersOneClickReset() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let mounted = try mount()
        mounted.model.captureSnapshot = try snapshot(mode: "include", available: false, revision: 2)
        await ScarecrowHostingAccessibility.drain(mounted.host)
        XCTAssertEqual(mounted.root.recorderAccess.label, "MIC ONLY")
        XCTAssertEqual(mounted.root.recorderAccess.detail, "System audio off: app filtering unavailable")
        XCTAssertTrue(mounted.model.canStart, "Recording stays possible; the state is just no longer silent")
        let text = ScarecrowHostingAccessibility.text(in: mounted.host)
        XCTAssertTrue(text.contains("System audio off: app filtering unavailable"))
        let reset = try XCTUnwrap(element("scarecrow.capture.routing.reset-all", in: mounted.host))
        XCTAssertTrue(mounted.bridge.calls.isEmpty)
        attachRender(mounted.host, named: "capture-idle-routing-reset-all.png")
        XCTAssertTrue(try press(reset))
        await mounted.bridge.dispatched(0)
        XCTAssertEqual(mounted.bridge.calls[0].name, "capture_preferences_update")
        XCTAssertEqual(mounted.bridge.calls[0].payload["expected_revision"], "2")
        XCTAssertEqual(try changes(mounted.bridge, at: 0) as NSDictionary, ["routing_mode": "all"] as NSDictionary)
    }

    // MARK: - Fixtures

    private func snapshot(mode: String, available: Bool, revision: Int = 0) throws -> ScarecrowCaptureSnapshot {
        let original = try CaptureFakeBridge.snapshot(revision: revision, routingMode: mode)
        var payload = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(original)) as? [String: Any])
        var preferences = try XCTUnwrap(payload["preferences"] as? [String: Any])
        preferences["include_bundle_ids"] = [String]()
        payload["preferences"] = preferences
        // Production has no inventory provider, so nothing is offered to pick.
        payload["inventory"] = ["availability": "unavailable", "revision": 1, "generation": 1,
                                "error": "app inventory provider unavailable", "apps": [Any]()]
        payload["app_routing_available"] = available
        return try JSONDecoder().decode(ScarecrowCaptureSnapshot.self, from: JSONSerialization.data(withJSONObject: payload))
    }

    private func changes(_ bridge: CaptureFakeBridge, at index: Int) throws -> [String: Any] {
        let raw = try XCTUnwrap(bridge.calls[index].payload["changes"])
        return try XCTUnwrap(JSONSerialization.jsonObject(with: Data(raw.utf8)) as? [String: Any])
    }

    private func popover(_ model: ScarecrowLocalRecorderViewModel) -> (NSView, () -> Void) {
        let host = NSHostingView(rootView: ScarecrowCaptureAudioPopover(model: model))
        host.frame = NSRect(x: 0, y: 0, width: 380, height: 560)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        return (host, { window.contentView = nil; window.close() })
    }

    private func descendants(_ view: NSView) -> [NSView] {
        view.subviews + view.subviews.flatMap(descendants)
    }

    private func buttons(in host: NSView) -> [ScarecrowCaptureAction.Button] {
        descendants(host).compactMap { $0 as? ScarecrowCaptureAction.Button }
    }

    private func statusText(in host: NSView) -> String? {
        descendants(host).compactMap { $0 as? NSTextField }
            .first { $0.accessibilityIdentifier() == "scarecrow.audio.routing.status" }?.stringValue
    }

    private func attachRender(_ host: NSView, named name: String) {
        host.layoutSubtreeIfNeeded()
        guard let bitmap = host.bitmapImageRepForCachingDisplay(in: host.bounds) else { return }
        host.cacheDisplay(in: host.bounds, to: bitmap)
        guard let png = bitmap.representation(using: .png, properties: [:]) else { return }
        let attachment = XCTAttachment(data: png, uniformTypeIdentifier: "public.png")
        attachment.name = name
        add(attachment)
    }

    private struct Mounted {
        let model: ScarecrowLocalRecorderViewModel
        let bridge: CaptureFakeBridge
        let root: ScarecrowMacContentView
        let host: NSView
    }

    private func mount() throws -> Mounted {
        let suite = "ScarecrowCaptureRoutingDeadEnd.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(suite, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        model.runtimeState = .idle
        model.selectedInputID = 7
        let recordings = ScarecrowMacRecordingsViewModel(recordingsDirectory: directory)
        let nearby = ScarecrowMacNearbyViewModel(
            keychain: ScarecrowNearbyKeychain(service: suite, defaults: defaults, useVolatileStore: true),
            recordingsDirectory: directory)
        let root = ScarecrowMacContentView(
            model: model, recordingsDirectory: directory,
            componentClient: ScarecrowComponentClient { role, completion in
                completion(.success(.init(role: role, state: .unknown, observedAt: Date(), source: "synthetic routing dead end")))
                return {}
            }, componentDraftStorage: defaults, nearbyModel: nearby, recordingsModel: recordings,
            initialDestination: .capture)
        let host = NSHostingView(rootView: AnyView(root.defaultAppStorage(defaults)))
        host.frame = NSRect(x: 0, y: 0, width: 1280, height: 800)
        host.appearance = NSAppearance(named: .darkAqua)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        addTeardownBlock { @MainActor in
            model.disconnect()
            for index in bridge.calls.indices where !bridge.completedCalls.contains(index) {
                bridge.finish(index, error: ScarecrowBridgeClientError.commandFailed("synthetic dead-end cleanup"))
            }
            window.contentView = nil
            window.close()
            ScarecrowTestSuite.remove(defaults, suite: suite)
            try? FileManager.default.removeItem(at: directory)
        }
        return .init(model: model, bridge: bridge, root: root, host: host)
    }

    private func element(_ id: String, in host: NSView) -> NSObject? {
        ScarecrowHostingAccessibility.elements(in: host).first {
            ScarecrowHostingAccessibility.value($0, "accessibilityIdentifier") as? String == id
        }
    }

    private func press(_ object: NSObject) throws -> Bool {
        let selector = NSSelectorFromString("accessibilityPerformPress")
        guard object.responds(to: selector), let kind = object_getClass(object),
              let method = class_getInstanceMethod(kind, selector) else {
            XCTFail("Reset must expose accessibility press"); return false
        }
        typealias Press = @convention(c) (AnyObject, Selector) -> Bool
        return unsafeBitCast(method_getImplementation(method), to: Press.self)(object, selector)
    }
}
