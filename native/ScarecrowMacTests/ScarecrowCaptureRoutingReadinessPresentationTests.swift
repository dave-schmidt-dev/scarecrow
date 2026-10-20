import AppKit
import ObjectiveC
import SwiftUI
import XCTest
@_spi(Testing) import ScarecrowShared
@testable import ScarecrowMac

/// Mounted production Capture root with synthetic bridge, permission, storage and models.
@MainActor
final class ScarecrowCaptureRoutingReadinessPresentationTests: XCTestCase {
    func testIdleAudioEntryIsMountedAndPressableBeforeStart() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let mounted = try mount()
        mounted.model.captureSnapshot = try snapshot(mode: "include")
        await ScarecrowHostingAccessibility.drain(mounted.host)
        let entry = try XCTUnwrap(element("scarecrow.audio.entry", in: mounted.host), "Idle Capture must expose its actual Audio button")
        XCTAssertTrue(try press(entry))
        XCTAssertTrue(mounted.model.showsAudioControls)
        mounted.model.showsAudioControls = false
        await ScarecrowHostingAccessibility.drain(mounted.host)
        let text = ScarecrowHostingAccessibility.text(in: mounted.host)
        XCTAssertTrue(text.contains("System audio off: no apps selected"))
        XCTAssertEqual(mounted.root.recorderAccess.label, "MIC ONLY")
        XCTAssertTrue(text.contains("MIC ONLY"))
        XCTAssertFalse(text.contains("READY"))
        XCTAssertTrue(mounted.model.canStart, "Intentional microphone-only selection remains startable")
        try attachRender(mounted.host, name: "capture-idle-empty-include.png")
    }

    func testUnknownSelectionAndErrorAreVisibleBeforeStartWithoutFalseReady() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let mounted = try mount()
        mounted.model.captureSnapshot = nil
        mounted.model.captureRefreshRequired = true
        mounted.model.errorMessage = "Synthetic routing readback failed"
        await ScarecrowHostingAccessibility.drain(mounted.host)
        let text = ScarecrowHostingAccessibility.text(in: mounted.host)
        XCTAssertNotNil(element("scarecrow.audio.entry", in: mounted.host))
        XCTAssertTrue(text.contains("Synthetic routing readback failed"))
        XCTAssertTrue(text.contains("App selection unknown; refresh audio state before recording."))
        XCTAssertTrue(text.contains("NEEDS ACTION"))
        XCTAssertFalse(text.contains("READY"))
        XCTAssertFalse(mounted.model.canStart)
        try attachRender(mounted.host, name: "capture-idle-routing-unknown-error.png")
    }

    func testPendingRoutingIsVisibleAndHeaderDoesNotClaimReady() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let mounted = try mount()
        mounted.model.captureSnapshot = try snapshot(mode: "include")
        mounted.model.captureIntent.routingMode = .all
        mounted.model.queuedCaptureEdit = .init(routingMode: .all)
        await ScarecrowHostingAccessibility.drain(mounted.host)
        let text = ScarecrowHostingAccessibility.text(in: mounted.host)
        XCTAssertTrue(text.contains("Updating app selection before recording…"))
        XCTAssertFalse(text.contains("READY"))
        XCTAssertFalse(mounted.model.canStart)
    }

    func testColdReadLoadingThenKnownOrTerminalUnknownIsVisibleWithoutFalseReady() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let mounted = try mount()
        mounted.model.captureSnapshot = try snapshot(mode: "all")
        mounted.model.captureRefreshRequired = false
        mounted.model.isLoadingCapturePreferences = true
        XCTAssertTrue(mounted.model.canEditCapturePreferences)
        await ScarecrowHostingAccessibility.drain(mounted.host)
        let loading = ScarecrowHostingAccessibility.text(in: mounted.host)
        XCTAssertTrue(loading.contains("Checking app selection before recording…"))
        XCTAssertFalse(loading.contains("READY"))
        XCTAssertFalse(mounted.model.canStart)
        try attachRender(mounted.host, name: "capture-cold-routing-loading.png")
        mounted.model.isLoadingCapturePreferences = false
        await ScarecrowHostingAccessibility.drain(mounted.host)
        XCTAssertTrue(mounted.model.canStart)
        XCTAssertFalse(ScarecrowHostingAccessibility.text(in: mounted.host).contains("Checking app selection"))
        mounted.model.captureSnapshot = nil
        mounted.model.captureRefreshRequired = true
        await ScarecrowHostingAccessibility.drain(mounted.host)
        XCTAssertFalse(mounted.model.canStart)
        XCTAssertTrue(ScarecrowHostingAccessibility.text(in: mounted.host).contains("App selection unknown"))
        XCTAssertFalse(mounted.model.isLoadingCapturePreferences)
    }

    func testSavedNonemptyFilterUnavailabilityIsVisibleBeforeStart() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let mounted = try mount()
        mounted.model.captureSnapshot = try CaptureFakeBridge.snapshot(routingMode: "include")
        await ScarecrowHostingAccessibility.drain(mounted.host)
        let text = ScarecrowHostingAccessibility.text(in: mounted.host)
        XCTAssertTrue(text.contains("Selection saved; app filtering unavailable"))
        XCTAssertFalse(text.contains("App selection applied"))
        XCTAssertEqual(mounted.root.recorderAccess.label, "MIC ONLY", "Start works, but app audio is not filtered")
        XCTAssertFalse(text.contains("READY"))
        XCTAssertTrue(mounted.model.canStart, "Settled saved intent remains startable without claiming applied filtering")
        try attachRender(mounted.host, name: "capture-idle-filter-unavailable.png")
    }

    func testHeaderReflectsRuntimeAndLegacyReadinessStaysUnverified() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let mounted = try mount()
        mounted.model.captureSnapshot = try snapshot(mode: "all")
        for (state, label) in [(ScarecrowBridgeRuntimeState.recording, "ACTIVE"), (.paused, "PAUSED"), (.processing, "PROCESSING")] {
            mounted.model.runtimeState = state
            await ScarecrowHostingAccessibility.drain(mounted.host)
            XCTAssertEqual(mounted.root.recorderAccess.label, label)
            XCTAssertTrue(ScarecrowHostingAccessibility.text(in: mounted.host).contains(label))
            if state == .processing { XCTAssertNil(element("scarecrow.audio.entry", in: mounted.host)) }
        }
        mounted.model.runtimeState = .idle
        mounted.model.capabilities = []
        await ScarecrowHostingAccessibility.drain(mounted.host)
        XCTAssertEqual(mounted.root.recorderAccess.label, "CONNECTED")
        XCTAssertTrue(mounted.root.recorderAccess.detail.contains("unverified"))
        XCTAssertFalse(ScarecrowHostingAccessibility.text(in: mounted.host).contains("READY"))
    }

    func testAudioEntryRemainsAvailableStoppedAndDiscarded() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let mounted = try mount()
        mounted.model.captureSnapshot = try snapshot(mode: "all")
        for state in [ScarecrowBridgeRuntimeState.stopped, .discarded] {
            mounted.model.runtimeState = state
            await ScarecrowHostingAccessibility.drain(mounted.host)
            XCTAssertNotNil(element("scarecrow.audio.entry", in: mounted.host))
        }
    }

    func testMountedAudioRefreshRecoversUnsupportedSchemaWithoutStartingOrWritingPreferences() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        model.runtimeState = .idle
        model.captureSnapshot = try JSONDecoder().decode(ScarecrowCaptureSnapshot.self,
            from: Data(#"{"preferences":{"schema_version":2,"revision":7,"routing_mode":"all"}}"#.utf8))
        XCTAssertFalse(model.canStart)
        XCTAssertFalse(model.canSelectCaptureRoutingMode)
        let host = NSHostingView(rootView: ScarecrowCaptureAudioPopover(model: model))
        host.frame = NSRect(x: 0, y: 0, width: 380, height: 560)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        var finished = Set<Int>()
        defer {
            bridge.disconnect()
            model.automaticMetadataRefreshTask?.cancel()
            for index in bridge.calls.indices where !finished.contains(index) && !bridge.completedCalls.contains(index) {
                bridge.finish(index, error: ScarecrowBridgeClientError.commandFailed("synthetic Refresh cleanup"))
            }
            window.contentView = nil
            window.close()
        }
        await ScarecrowHostingAccessibility.drain(host)
        let refresh = try XCTUnwrap(element("scarecrow.audio.refresh", in: host) as? ScarecrowCaptureAction.Button)
        XCTAssertTrue(refresh.isEnabled, "Unsupported preferences must not disable the existing readback recovery action")
        XCTAssertTrue(try press(refresh))
        try await wait { bridge.calls.count == 1 }
        XCTAssertEqual(bridge.calls.map(\.name), ["capture_snapshot"])
        XCTAssertFalse(model.canStart)
        XCTAssertFalse(model.canSelectCaptureRoutingMode)
        bridge.reply(try CaptureFakeBridge.snapshot(revision: 8), command: "capture_snapshot", state: .idle)
        finished.insert(0)
        bridge.finish(0)
        try await wait { model.automaticMetadataRefreshTask == nil }
        await ScarecrowHostingAccessibility.drain(host)
        XCTAssertEqual(model.captureSnapshot?.preferences?.schemaVersion, 1)
        XCTAssertEqual(model.captureSnapshot?.preferences?.revision, 8)
        XCTAssertTrue(model.canStart)
        XCTAssertTrue(model.canSelectCaptureRoutingMode)
        XCTAssertFalse(model.isStarting)
        XCTAssertFalse(model.captureRefreshRequired)
        XCTAssertNil(model.queuedCaptureEdit)
        XCTAssertNil(model.captureIntent.routingMode)
        XCTAssertEqual(bridge.calls.map(\.name), ["capture_snapshot"], "Refresh must neither start recording nor write preferences")
    }

    private func wait(_ condition: () -> Bool, file: StaticString = #filePath, line: UInt = #line) async throws {
        let deadline = Date().addingTimeInterval(2)
        while !condition(), Date() < deadline {
            try await Task.sleep(for: .milliseconds(2))
        }
        guard condition() else {
            XCTFail("Synthetic Refresh did not reach its expected state within 2s", file: file, line: line)
            throw RefreshWaitFailure.timeout
        }
    }

    private enum RefreshWaitFailure: Error { case timeout }

    private struct Mounted {
        let model: ScarecrowLocalRecorderViewModel
        let root: ScarecrowMacContentView
        let host: NSView
    }

    private func mount() throws -> Mounted {
        let suite = "ScarecrowCaptureRoutingReadiness.\(UUID().uuidString)"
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
                completion(.success(.init(role: role, state: .unknown, observedAt: Date(), source: "synthetic routing readiness")))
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
                bridge.finish(index, error: ScarecrowBridgeClientError.commandFailed("synthetic readiness cleanup"))
            }
            window.contentView = nil
            window.close()
            ScarecrowTestSuite.remove(defaults, suite: suite)
            try? FileManager.default.removeItem(at: directory)
        }
        return .init(model: model, root: root, host: host)
    }

    private func snapshot(mode: String) throws -> ScarecrowCaptureSnapshot {
        let original = try CaptureFakeBridge.snapshot(routingMode: mode)
        var payload = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(original)) as? [String: Any])
        var preferences = try XCTUnwrap(payload["preferences"] as? [String: Any])
        preferences["include_bundle_ids"] = [String]()
        payload["preferences"] = preferences
        return try JSONDecoder().decode(ScarecrowCaptureSnapshot.self, from: JSONSerialization.data(withJSONObject: payload))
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
            XCTFail("Audio entry must expose accessibility press"); return false
        }
        typealias Press = @convention(c) (AnyObject, Selector) -> Bool
        return unsafeBitCast(method_getImplementation(method), to: Press.self)(object, selector)
    }

    private func attachRender(_ host: NSView, name: String) throws {
        host.layoutSubtreeIfNeeded()
        let bitmap = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
        host.cacheDisplay(in: host.bounds, to: bitmap)
        let png = try XCTUnwrap(bitmap.representation(using: .png, properties: [:]))
        let attachment = XCTAttachment(data: png, uniformTypeIdentifier: "public.png")
        attachment.name = name
        attachment.lifetime = .keepAlways
        add(attachment)
        if let path = ProcessInfo.processInfo.environment["SCARECROW_CAPTURE_RENDER_DIR"] {
            XCTAssertTrue((path as NSString).isAbsolutePath)
            guard (path as NSString).isAbsolutePath else { return }
            let directory = URL(fileURLWithPath: path, isDirectory: true)
            try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
            try png.write(to: directory.appendingPathComponent(name), options: .atomic)
        }
    }
}
