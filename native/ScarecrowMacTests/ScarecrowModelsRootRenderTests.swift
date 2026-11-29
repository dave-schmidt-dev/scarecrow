import AppKit
import SwiftUI
import XCTest
@_spi(Testing) import ScarecrowShared
@testable import ScarecrowMac

@MainActor
private final class RootPermission: ScarecrowMacMicrophonePermissionProviding {
    var recordingPermission: ScarecrowMacMicrophonePermissionState = .allowed
    func requestRecordingPermission() async -> Bool { XCTFail("OS permission requested"); return false }
}

@MainActor
private final class RootBridge: ScarecrowBridgeServing, ScarecrowComponentCommandServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var listeners: [UUID: @MainActor (ScarecrowBridgeConnectionState) -> Void] = [:]
    var calls: [String] = []
    var revision = 0
    var asset: [String: Any]?
    var receipt: [String: Any]?
    var inspectedPaths: [String] = []
    var name = "Synthetic model"
    var architecture = "gemma4"
    var license: String?
    func connect() async { onConnectionState?(.connected); reconnect() }
    func disconnect() { onConnectionState?(.disconnected) }
    func reconnect() { for action in listeners.values { action(.connected) } }
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {
        if ["start", "resume", "recover", "stop", "discard"].contains(command) {
            XCTFail("Audio/runtime operation dispatched: \(command)")
        }
    }
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {
        XCTFail("Unexpected owner decision")
    }
    func subscribeComponentConnectionStates(_ action: @escaping @MainActor (ScarecrowBridgeConnectionState) -> Void) -> ScarecrowBridgeCancellable {
        let id = UUID(); listeners[id] = action
        return ScarecrowBridgeAnyCancellable { [weak self] in Task { @MainActor in self?.listeners.removeValue(forKey: id) } }
    }
    func sendComponentCommand(name: String, payload: [String: Any], requestID: String,
                              timeout: TimeInterval) async throws -> ScarecrowRecordingDocumentResponse {
        calls.append(name)
        let generation = payload["generation"]!
        var body: [String: Any] = ["request_id": requestID, "generation": generation]
        if name == "component_inspect" {
            let path = payload["path"] as! String
            inspectedPaths.append(path)
            body["asset"] = makeAsset(path: path)
            body["load_verified"] = false
        } else {
            if name == "component_select" {
                guard payload["expected_revision"] as? Int == revision else { throw NSError(domain: "stale", code: 1) }
                let candidate = makeAsset(path: payload["path"] as! String)
                asset = candidate; revision += 1
                if payload["verify"] as? Bool == true {
                    receipt = ["owner_id": "synthetic-owner", "asset_sha256": candidate["sha256"]!,
                               "runtime": "synthetic-runtime", "synthetic": true]
                }
            }
            if name == "component_clear" {
                guard payload["expected_revision"] as? Int == revision else { throw NSError(domain: "stale", code: 1) }
                if asset != nil { asset = nil; receipt = nil; revision += 1 }
            }
            body["selection"] = ["revision": revision, "asset": asset as Any? ?? NSNull(),
                                 "receipt": receipt as Any? ?? NSNull(), "invalidated": false]
            body["load_verified"] = receipt != nil; body["applies_to"] = "next_summary_admission"
        }
        return .init(requestID: requestID, command: name, ok: true, state: "idle",
                     payloadData: try JSONSerialization.data(withJSONObject: body))
    }
    func makeAsset(path: String) -> [String: Any] {
        ["path": path, "sha256": String(repeating: "a", count: 64), "size": 128,
         "metadata": ["architecture": architecture, "tensor_count": 1, "name": name,
                      "license": license as Any? ?? NSNull(), "quantization": NSNull()]]
    }
}

@MainActor
final class ScarecrowModelsRootRenderTests: XCTestCase {
    private struct Fixture {
        let suiteName: String
        let defaults: UserDefaults
        let directory: URL
        let bridge: RootBridge
        let recorder: ScarecrowLocalRecorderViewModel
        let nearby: ScarecrowMacNearbyViewModel
        let window: NSWindow
        let host: NSHostingView<AnyView>
    }
    private var fixtures: [Fixture] = []
    private var orderedMode: Bool {
        ProcessInfo.processInfo.environment["SCARECROW_ORDERED_ROOT_FIXTURES"] == "1"
    }
    private func unavailable(_ reason: String) throws {
        if orderedMode { throw NSError(domain: "ScarecrowRootOrderedReachability", code: 1,
                                       userInfo: [NSLocalizedDescriptionKey: reason]) }
        throw XCTSkip(reason)
    }
    override func tearDown() {
        for f in fixtures {
            for owned in f.window.childWindows ?? [] { owned.close() }
            f.window.contentView = nil; f.window.close(); f.bridge.disconnect()
            ScarecrowTestSuite.remove(f.defaults, suite: f.suiteName)
            try? FileManager.default.removeItem(at: f.directory)
        }
        fixtures.removeAll(); super.tearDown()
    }
    private func fixture(width: Int = 720, bridge: RootBridge? = nil,
                         defaults: UserDefaults? = nil, suite: String? = nil,
                         destination: ScarecrowDesign.Destination = .settings,
                         settingsSection: ScarecrowSettingsSection = .models,
                         ordered: Bool = false) throws -> Fixture {
        let suiteName = suite ?? "ScarecrowModelsRoot.\(UUID().uuidString)"
        let preferences = try XCTUnwrap(defaults ?? UserDefaults(suiteName: suiteName))
        preferences.set(true, forKey: "ScarecrowMacSidebarExpanded")
        // These journeys exercise Models from Settings; pin the task so the
        // selector does not hide the Models card behind its default pane.
        preferences.set(settingsSection.rawValue, forKey: ScarecrowSettingsSection.storageKey)
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent("scarecrow-root-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let wire = bridge ?? RootBridge()
        let recorder = ScarecrowLocalRecorderViewModel(bridge: wire, microphonePermission: RootPermission())
        let keychain = ScarecrowNearbyKeychain(service: suiteName, defaults: preferences, useVolatileStore: true)
        let nearby = ScarecrowMacNearbyViewModel(keychain: keychain, recordingsDirectory: directory)
        XCTAssertEqual(nearby.state, .notPaired)
        let root = ScarecrowMacContentView(model: recorder, recordingsDirectory: directory,
            componentClient: ScarecrowComponentClient { role, completion in
                completion(.success(.init(role: role, state: .unknown, observedAt: Date(), source: "synthetic root"))); return {}
            }, selectionClient: ScarecrowBridgeGGUFSelectionClient(bridge: wire),
            componentDraftStorage: preferences, nearbyModel: nearby, initialDestination: destination)
        let host = NSHostingView(rootView: AnyView(root.defaultAppStorage(preferences)))
        host.frame = NSRect(x: 0, y: 0, width: width, height: 800)
        host.appearance = NSAppearance(named: .darkAqua)
        let orderedWindow = ordered && orderedMode
        let styleMask: NSWindow.StyleMask = orderedWindow ? [.titled, .closable] : [.borderless]
        let window = NSWindow(contentRect: host.bounds, styleMask: styleMask, backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false; window.contentView = host
        let f = Fixture(suiteName: suiteName, defaults: preferences, directory: directory,
                        bridge: wire, recorder: recorder, nearby: nearby, window: window, host: host)
        fixtures.append(f); host.layoutSubtreeIfNeeded()
        window.identifier = NSUserInterfaceItemIdentifier(suiteName)
        if orderedWindow {
            // Main runs this opt-in only while holding the canonical UI lock.
            XCTAssertTrue(window.canBecomeKey)
            ScarecrowHostingAccessibility.orderRootFixture(
                window, title: "Scarecrow Synthetic Qualification — Models Root \(UUID().uuidString)"
            )
            host.layoutSubtreeIfNeeded()
            XCTAssertGreaterThan(window.windowNumber, 0)
            print("SCARECROW_ORDERED_ROOT_FIXTURES=1 OBSERVED; OWNED ORDERED ROOT WINDOW", suiteName, window.windowNumber)
        }
        return f
    }
    /// Yielding Tasks alone does not establish an AppKit/AX initialization turn.
    private func drain(_ host: NSView) async {
        let deadline = Date().addingTimeInterval(0.25)
        repeat {
            settleAppKit(host)
            try? await Task.sleep(nanoseconds: 5_000_000)
        } while Date() < deadline
        host.layoutSubtreeIfNeeded()
    }
    private func waitForOrderedFixtureReadiness(_ f: Fixture) async -> Bool {
        await ScarecrowHostingAccessibility.waitForOrderedRootFixtureReadiness(f.window)
    }
    private func settleAppKit(_ host: NSView) {
        host.layoutSubtreeIfNeeded()
        host.window?.displayIfNeeded()
        _ = RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.005))
    }
    private func descendants(_ v: NSView) -> [NSView] { [v] + v.subviews.flatMap(descendants) }
    private func axValue(_ object: NSObject, _ name: String) -> AnyObject? {
        let selector = NSSelectorFromString(name)
        guard object.responds(to: selector) else { return nil }
        return object.perform(selector)?.takeUnretainedValue()
    }
    /// Observe only actual objects belonging to the fixture, never expected/model text.
    private func axElements(_ root: NSObject) -> [NSObject] {
        var seen: Set<ObjectIdentifier> = []; var values: [NSObject] = []
        let lookupDeadline = Date().addingTimeInterval(1.5)
        @MainActor func walk(_ item: NSObject, depth: Int) {
            guard Date() < lookupDeadline, depth < 32, values.count < 2_000,
                  seen.insert(ObjectIdentifier(item)).inserted else { return }
            values.append(item)
            if let view = item as? NSView {
                for child in view.subviews { walk(child, depth: depth + 1) }
                for child in NSAccessibility.unignoredChildren(from: view.subviews) as? [NSObject] ?? [] {
                    walk(child, depth: depth + 1)
                }
            }
            for name in ["accessibilityChildren", "accessibilityVisibleChildren",
                         "accessibilityChildrenInNavigationOrder"] {
                for child in axValue(item, name) as? [NSObject] ?? [] {
                    walk(child, depth: depth + 1)
                }
            }
            if let actual = NSAccessibility.unignoredDescendant(of: item) as? NSObject,
               actual !== item { walk(actual, depth: depth + 1) }
        }
        // SwiftUI can ignore its hosting view while the window owns the AX entry point.
        // Never walk NSApplication or unrelated windows.
        if let host = root as? NSView, let window = host.window,
           let content = window.contentView {
            XCTAssertTrue(host === content || host.isDescendant(of: content))
            walk(window, depth: 0); walk(content, depth: 0)
            // Retained 720x800 root PNGs (2x pixels) locate these native controls.
            // Hit testing initializes/observes actual nodes; it never performs a click.
            // Restrict geometry probes to the exact inspected layout, not arbitrary grids.
            if abs(content.bounds.width - 720) < 0.5,
               abs(content.bounds.height - 800) < 0.5 {
                let probes: [(String, NSPoint)] = [
                    ("Capture", NSPoint(x: 104, y: 90)),
                    ("Recordings", NSPoint(x: 104, y: 138)),
                    ("Settings", NSPoint(x: 104, y: 186)),
                    ("Models Help", NSPoint(x: 580, y: 275)),
                    ("Reference details", NSPoint(x: 312, y: 478))
                ]
                for (name, topPoint) in probes {
                    guard Date() < lookupDeadline else { break }
                    let local = NSPoint(x: topPoint.x,
                        y: content.isFlipped ? topPoint.y : content.bounds.height - topPoint.y)
                    guard content.bounds.contains(local) else { continue }
                    let screen = window.convertPoint(toScreen: content.convert(local, to: nil))
                    for actual in [window.accessibilityHitTest(screen), content.accessibilityHitTest(screen)] {
                        if let object = actual as? NSObject {
                            walk(object, depth: 0)
                            if orderedMode {
                                print("ROOT OWNED AX HIT", window.windowNumber, name, screen,
                                      String(describing: type(of: object)),
                                      axValue(object, "accessibilityRole") ?? "nil" as NSString,
                                      axValue(object, "accessibilityLabel") ?? "nil" as NSString)
                            }
                        }
                    }
                }
            }
            if orderedMode {
                print("ROOT OWNED AX ENTRY", window.windowNumber, window.isVisible,
                      window.isKeyWindow, window.canBecomeKey, values.count,
                      values.compactMap { axValue($0, "accessibilityIdentifier") as? String })
            }
        }
        walk(root, depth: 0)
        return values
    }
    /// SwiftUI builds no accessibility tree in this process until an assistive client
    /// sets `AXEnhancedUserInterface` on the app, and the console may be locked, so the
    /// tests that read the tree make that same request in-process and restore the prior value.
    private func enableAccessibility() {
        let attribute = "AXEnhancedUserInterface" as NSString
        let set = NSSelectorFromString("accessibilitySetValue:forAttribute:")
        let get = NSSelectorFromString("accessibilityAttributeValue:")
        let prior = NSApp.perform(get, with: attribute)?.takeUnretainedValue() ?? NSNumber(value: false)
        _ = NSApp.perform(set, with: NSNumber(value: true), with: attribute)
        addTeardownBlock { @MainActor in _ = NSApp.perform(set, with: prior, with: attribute) }
    }
    /// SwiftUI adds accessibility nodes lazily, so poll until the element is there.
    private func axElement(_ host: NSView, timeout: TimeInterval = 15,
                           _ matches: (NSObject) -> Bool) async -> NSObject? {
        let deadline = Date().addingTimeInterval(timeout)
        repeat {
            settleAppKit(host)
            if let found = axElements(host).first(where: matches) { return found }
            try? await Task.sleep(nanoseconds: 20_000_000)
        } while Date() < deadline
        return nil
    }
    private func axElement(_ id: String, in host: NSView) async throws -> NSObject {
        let element = await axElement(host) { axValue($0, "accessibilityIdentifier") as? String == id }
        return try XCTUnwrap(element, "Actual root AX element missing: \(id)")
    }
    /// Performs the element's native press; a missing action fails, it never skips.
    private func performPress(_ element: NSObject, _ name: String) throws {
        let selector = NSSelectorFromString("accessibilityPerformPress")
        XCTAssertTrue(element.responds(to: selector), "\(name) exposes no native press")
        typealias Press = @convention(c) (AnyObject, Selector) -> Bool
        XCTAssertTrue(unsafeBitCast(element.method(for: selector), to: Press.self)(element, selector), name)
    }
    private func press(_ id: String, in host: NSView) async throws {
        try performPress(try await axElement(id, in: host), id)
    }
    /// Polls the mounted tree until the path field is (or is no longer) present.
    private func settle(_ host: NSView, pathField present: Bool) async -> Bool {
        if present {
            return await ScarecrowHostingAccessibility.scrollUntilElement(
                "models.gguf.path", in: host,
                scrollViewIdentifier: "scarecrow.page.settings") != nil
        }
        let deadline = Date().addingTimeInterval(10)
        repeat {
            settleAppKit(host)
            if !descendants(host).contains(where: { $0.accessibilityIdentifier() == "models.gguf.path" }) { return true }
            try? await Task.sleep(nanoseconds: 20_000_000)
        } while Date() < deadline
        return false
    }
    private func export(_ host: NSView, _ name: String) throws {
        host.layoutSubtreeIfNeeded()
        let bitmap = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
        host.effectiveAppearance.performAsCurrentDrawingAppearance { host.cacheDisplay(in: host.bounds, to: bitmap) }
        if let path = ProcessInfo.processInfo.environment["SCARECROW_MODELS_RENDER_DIR"] {
            try XCTUnwrap(bitmap.representation(using: .png, properties: [:])).write(
                to: URL(fileURLWithPath: path).appendingPathComponent("models.task12.2.clear-root.\(name).png"))
        }
    }
    func testRootNavigationReturnsWithDraftScrollAndSavedReference() async throws {
        enableAccessibility()
        let f = try fixture(destination: .capture); await drain(f.host)
        XCTAssertFalse(descendants(f.host).contains { $0.accessibilityIdentifier() == "models.gguf.path" })
        _ = try await axElement("scarecrow.page.capture", in: f.host)
        try export(f.host, "navigation.capture")
        try await press("scarecrow.nav.settings", in: f.host)
        let arrived = await settle(f.host, pathField: true)
        XCTAssertTrue(arrived, "Settings navigation did not mount the Models path field")
        try export(f.host, "navigation.settings")
        try enter("/synthetic/navigation.gguf", f.host); await drain(f.host)
        XCTAssertTrue(try action("inspect", f.host).accessibilityPerformPress()); await drain(f.host)
        XCTAssertTrue(try action("save", f.host).accessibilityPerformPress()); await drain(f.host)
        XCTAssertEqual(f.bridge.asset?["path"] as? String, "/synthetic/navigation.gguf")
        XCTAssertEqual(f.bridge.revision, 1)
        // Remounting rereads settings; inspection and configuration must not repeat.
        let requests = f.bridge.calls.filter { $0 != "component_settings" }
        XCTAssertEqual(requests, ["component_inspect", "component_select"])
        for destination in ["capture", "recordings"] {
            try await press("scarecrow.nav.\(destination)", in: f.host)
            let left = await settle(f.host, pathField: false)
            XCTAssertTrue(left, "Leaving Settings did not unmount the Models path field")
            _ = try await axElement("scarecrow.page.\(destination)", in: f.host)
            try export(f.host, "navigation.\(destination).roundtrip")
            try await press("scarecrow.nav.settings", in: f.host)
            let returned = await settle(f.host, pathField: true)
            XCTAssertTrue(returned, "Returning to Settings did not remount the Models path field")
            XCTAssertEqual(try field(f.host).stringValue, "/synthetic/navigation.gguf")
            XCTAssertEqual(f.bridge.asset?["path"] as? String, "/synthetic/navigation.gguf")
            XCTAssertEqual(f.bridge.revision, 1)
            XCTAssertEqual(f.bridge.calls.filter { $0 != "component_settings" }, requests)
        }
    }
    private func field(_ host: NSView) throws -> NSTextField {
        try XCTUnwrap(descendants(host).compactMap { $0 as? NSTextField }
            .first { $0.accessibilityIdentifier() == "models.gguf.path" })
    }
    private func action(_ id: String, _ host: NSView) throws -> ScarecrowModelsAction.Button {
        try XCTUnwrap(descendants(host).compactMap { $0 as? ScarecrowModelsAction.Button }
            .first { $0.identifier?.rawValue == "models.gguf.\(id)" })
    }
    private func enter(_ path: String, _ host: NSView) throws {
        let input = try field(host); input.stringValue = path
        input.delegate?.controlTextDidChange?(Notification(name: NSControl.textDidChangeNotification, object: input))
    }
    func testRootRefreshResizePreservesDraftAndFocus() async throws {
        enableAccessibility()
        let f = try fixture(); await drain(f.host)
        let models = await ScarecrowHostingAccessibility.scrollUntilElement(
            "models.gguf.path", in: f.host, scrollViewIdentifier: "scarecrow.page.settings")
        XCTAssertNotNil(models, "The Settings scroll view must materialize the Models card")
        await drain(f.host); try export(f.host, "refresh.before")
        try enter("/synthetic/unsaved.gguf", f.host); await drain(f.host)
        let input = try field(f.host)
        XCTAssertTrue(f.window.makeFirstResponder(input))
        let focused = try XCTUnwrap(f.window.firstResponder)
        XCTAssertTrue(try action("refresh", f.host).accessibilityPerformPress())
        await drain(f.host)
        XCTAssertTrue(try action("reload", f.host).accessibilityPerformPress())
        await drain(f.host)
        f.bridge.reconnect(); await drain(f.host)
        for width in [1040,720] {
            f.host.frame.size.width = CGFloat(width); await drain(f.host)
            XCTAssertEqual(try field(f.host).stringValue, "/synthetic/unsaved.gguf")
            XCTAssertTrue(f.window.firstResponder === focused)
            for button in descendants(f.host).compactMap({ $0 as? ScarecrowModelsAction.Button }) {
                let rect = f.host.convert(button.bounds, from: button)
                XCTAssertGreaterThanOrEqual(rect.minX, 0)
                XCTAssertLessThanOrEqual(rect.maxX, CGFloat(width))
            }
            try export(f.host, "refresh.resize.\(width)")
        }
        XCTAssertEqual(f.defaults.string(forKey: "models.gguf.draft"), "/synthetic/unsaved.gguf")
        XCTAssertEqual(f.nearby.state, .notPaired)
    }
    func testRootRelaunchRestoresDraftRoleReference() async throws {
        enableAccessibility()
        let first = try fixture(); await drain(first.host)
        let firstModels = await ScarecrowHostingAccessibility.scrollUntilElement(
            "models.gguf.path", in: first.host, scrollViewIdentifier: "scarecrow.page.settings")
        XCTAssertNotNil(firstModels, "The first Settings scene must materialize the Models card")
        await drain(first.host); try export(first.host, "relaunch.before")
        try enter("/synthetic/selected.gguf", first.host); await drain(first.host)
        XCTAssertTrue(try action("inspect", first.host).accessibilityPerformPress()); await drain(first.host)
        XCTAssertTrue(try action("save", first.host).accessibilityPerformPress()); await drain(first.host)
        try enter("/synthetic/draft.gguf", first.host); await drain(first.host)
        first.defaults.set("summarization", forKey: "models.visibleRole")
        let saved = try JSONSerialization.data(withJSONObject: ["asset": first.bridge.asset!, "revision": first.bridge.revision])
        let file = first.directory.appendingPathComponent("synthetic-selection.json"); try saved.write(to: file)
        first.host.rootView = AnyView(EmptyView()); await drain(first.host)
        first.window.contentView = nil; first.window.close(); first.bridge.disconnect()
        let decoded = try JSONSerialization.jsonObject(with: Data(contentsOf: file)) as! [String: Any]
        let wire = RootBridge(); wire.asset = decoded["asset"] as? [String: Any]; wire.revision = decoded["revision"] as! Int
        let second = try fixture(bridge: wire, defaults: first.defaults, suite: first.suiteName)
        await drain(second.host)
        let secondModels = await ScarecrowHostingAccessibility.scrollUntilElement(
            "models.gguf.path", in: second.host, scrollViewIdentifier: "scarecrow.page.settings")
        XCTAssertNotNil(secondModels, "The relaunched Settings scene must materialize the Models card")
        await drain(second.host); try export(second.host, "relaunch.restored")
        XCTAssertEqual(try field(second.host).stringValue, "/synthetic/draft.gguf")
        XCTAssertEqual(wire.asset?["path"] as? String, "/synthetic/selected.gguf")
        XCTAssertEqual(wire.revision, 1)
        XCTAssertEqual(second.defaults.string(forKey: "models.visibleRole"), "summarization")
        XCTAssertTrue(try action("verify", second.host).isEnabled)
        XCTAssertEqual(second.nearby.state, .notPaired)
        first.bridge.asset = first.bridge.makeAsset(path: "/synthetic/late-old-root.gguf")
        first.bridge.reconnect(); await drain(second.host)
        XCTAssertEqual(try field(second.host).stringValue, "/synthetic/draft.gguf")
        XCTAssertEqual(wire.asset?["path"] as? String, "/synthetic/selected.gguf")
    }
    func testMetadataExtremesExpandedRemainReachable() async throws {
        enableAccessibility()
        let f = try fixture(ordered: true); f.bridge.name = String(repeating: "N", count: 512)
        f.bridge.architecture = String(repeating: "A", count: 512)
        f.bridge.license = String(repeating: "L", count: 512)
        await drain(f.host)
        if orderedMode {
            let ready = await waitForOrderedFixtureReadiness(f)
            XCTAssertTrue(ready, "The ordered Models fixture did not become active and key before timeout")
            XCTAssertTrue(NSApp.isActive)
            XCTAssertTrue(f.window.isVisible)
            XCTAssertTrue(f.window.isKeyWindow)
        }
        let models = await ScarecrowHostingAccessibility.scrollUntilElement(
            "models.gguf.path", in: f.host, scrollViewIdentifier: "scarecrow.page.settings")
        XCTAssertNotNil(models, "The Settings scroll view must materialize the Models card")
        await drain(f.host); try enter("/" + String(repeating: "p", count: 4095), f.host); await drain(f.host)
        XCTAssertTrue(try action("inspect", f.host).accessibilityPerformPress()); await drain(f.host)
        XCTAssertEqual(try field(f.host).stringValue.utf8.count, 4096)
        try export(f.host, "metadata.extreme.collapsed")
        let invalid = "/" + String(repeating: "é", count: 2048)
        XCTAssertEqual(invalid.utf8.count, 4097)
        try enter(invalid, f.host); await drain(f.host)
        let requests = f.bridge.calls.count
        XCTAssertTrue(try action("inspect", f.host).accessibilityPerformPress()); await drain(f.host)
        XCTAssertEqual(f.bridge.calls.count, requests)
        XCTAssertEqual(try field(f.host).stringValue, invalid)
        try export(f.host, "metadata.invalid-unicode.preserved")
        // A valid Unicode draft inspects, stays editable, and edits again after the inspection.
        let unicode = "/synthetic/metadataé.gguf"
        try enter(unicode, f.host); await drain(f.host)
        XCTAssertTrue(try action("inspect", f.host).accessibilityPerformPress()); await drain(f.host)
        XCTAssertEqual(f.bridge.calls.count, requests + 1)
        let input = try field(f.host)
        XCTAssertTrue(input.isEditable && input.isEnabled, "Inspection locked the Unicode draft")
        XCTAssertEqual(input.stringValue, unicode)
        let edited = "/synthetic/métadata-ü.gguf"
        try enter(edited, f.host); await drain(f.host)
        XCTAssertEqual(try field(f.host).stringValue, edited)
        XCTAssertEqual(f.defaults.string(forKey: "models.gguf.draft"), edited)
        try enter(unicode, f.host); await drain(f.host)
        XCTAssertTrue(try action("inspect", f.host).accessibilityPerformPress()); await drain(f.host)
        let found = await axElement(f.host) { axValue($0, "accessibilityLabel") as? String == "Reference details" }
        let disclosure = try XCTUnwrap(found, "Actual Reference details disclosure missing")
        try performPress(disclosure, "Reference details")
        // The expanded rows reach the accessibility tree a turn after the press.
        var expanded: [NSObject] = []
        for text in [f.bridge.name, "Architecture: \(f.bridge.architecture)", "License metadata: \(f.bridge.license!)"] {
            // SwiftUI exposes these rows as static text whose string is the AX value.
            let row = await axElement(f.host) { axValue($0, "accessibilityValue") as? String == text }
            expanded.append(try XCTUnwrap(row, "Expanded metadata row missing: \(text.prefix(24))"))
        }
        XCTAssertEqual(axValue(disclosure, "accessibilityValue") as? NSNumber, 1, "Disclosure did not report expanded")
        try export(f.host, "metadata.extreme.expanded.disclosure")
        // Expanded rows live in the one Settings page document; Models no
        // longer adds a fixed-height readiness scroll inside it.
        XCTAssertFalse(descendants(f.host).compactMap { $0 as? NSScrollView }
            .contains { $0.accessibilityIdentifier() == "models.readiness.scroll" },
            "Settings must not nest a fixed Models readiness scroll")
        for (scrollID, items) in [("scarecrow.page.settings", [disclosure] + expanded)] {
            let scroll = try XCTUnwrap(descendants(f.host).compactMap { $0 as? NSScrollView }
                .first { $0.accessibilityIdentifier() == scrollID }, "\(scrollID) scroll view missing")
            let document = try XCTUnwrap(scroll.documentView, "\(scrollID) has no document view")
            let documentFrame = f.window.convertToScreen(document.convert(document.bounds, to: nil))
            for item in items {
                let frame = try XCTUnwrap(item as? any NSAccessibilityElementProtocol).accessibilityFrame()
                XCTAssertFalse(frame.isEmpty)
                XCTAssertTrue(documentFrame.insetBy(dx: -1, dy: -1).contains(frame),
                              "Expanded disclosure content \(frame) lies outside \(scrollID) document \(documentFrame)")
            }
        }
        let settingsScroll = try XCTUnwrap(ScarecrowHostingAccessibility.mountedScrollView(
            in: f.host, identifier: "scarecrow.page.settings"), "The mounted Settings scroll view is missing")
        let settingsDocument = try XCTUnwrap(settingsScroll.documentView)
        let currentPath = try field(f.host).stringValue
        let hasSelectionSnapshot = f.bridge.calls.contains("component_settings")
        let inspectedCurrentPath = f.bridge.inspectedPaths.last == currentPath
        let hasSavedReference = f.bridge.asset != nil
        XCTAssertTrue(hasSelectionSnapshot, "The fixture must receive the saved-reference snapshot")
        XCTAssertTrue(inspectedCurrentPath, "The current path must have a successful inspection response")
        XCTAssertFalse(hasSavedReference, "Inspection alone must not save a GGUF reference")
        // The fixture component client completes synchronously; the drain above settles its reads.
        let expectedEnabled = [
            "refresh": true,
            "choose": hasSelectionSnapshot,
            "inspect": hasSelectionSnapshot && currentPath.hasPrefix("/")
                && currentPath.utf8.count <= 4096 && !currentPath.contains("\0"),
            "save": hasSelectionSnapshot && inspectedCurrentPath,
            "verify": hasSelectionSnapshot && hasSavedReference,
            "reload": hasSelectionSnapshot,
        ]
        let actionIDs = ["refresh", "choose", "inspect", "save", "verify", "reload"]
        let disabledActions = try actionIDs.filter {
            try XCTUnwrap(expectedEnabled[$0]) == false
        }.map { try action($0, f.host) }
        for size in ScarecrowMacTextSize.allCases {
            f.defaults.set(size.rawValue, forKey: ScarecrowMacTextSize.userDefaultsKey)
            for width in [720, 1040] {
                f.host.frame.size.width = CGFloat(width); await drain(f.host)
                for id in actionIDs {
                    let element = await ScarecrowHostingAccessibility.scrollUntilElement(
                        "models.gguf.\(id)", in: f.host,
                        scrollViewIdentifier: "scarecrow.page.settings", timeout: 3)
                    XCTAssertNotNil(element, "Settings action \(id) did not scroll into the mounted viewport")
                    let button = try action(id, f.host)
                    let shouldBeEnabled = try XCTUnwrap(expectedEnabled[id])
                    XCTAssertEqual(button.isEnabled, shouldBeEnabled, "Unexpected enabled state for \(id)")
                    XCTAssertEqual(button.acceptsFirstResponder, shouldBeEnabled,
                                   "Keyboard focus availability disagreed with enabled state for \(id)")

                    let hostFrame = f.host.convert(button.bounds, from: button)
                    XCTAssertTrue(f.host.bounds.contains(hostFrame), "Settings action \(id) lies outside the host")
                    let documentFrame = settingsDocument.convert(button.convert(button.bounds, to: nil), from: nil)
                    XCTAssertTrue(settingsDocument.bounds.contains(documentFrame),
                                  "Settings action \(id) lies outside the Settings document")
                    XCTAssertTrue(settingsScroll.contentView.documentVisibleRect
                        .insetBy(dx: -0.5, dy: -0.5).contains(documentFrame),
                                  "Settings action \(id) is outside the actual visible viewport")
                    XCTAssertTrue(button.visibleRect.insetBy(dx: -0.5, dy: -0.5).contains(button.bounds),
                                  "Settings action \(id) is clipped after scrolling")

                    if orderedMode {
                        let ready = await waitForOrderedFixtureReadiness(f)
                        XCTAssertTrue(ready, "The ordered Models fixture lost active key-window readiness")
                        XCTAssertTrue(f.window.isVisible && f.window.isKeyWindow,
                                      "Native hit testing requires the ordered visible fixture window")
                        let center = CGPoint(x: button.bounds.midX, y: button.bounds.midY)
                        let superview = try XCTUnwrap(button.superview)
                        let pointInSuperview = button.convert(center, to: superview)
                        XCTAssertTrue(button.hitTest(pointInSuperview) === button,
                                      "Native Settings action \(id) does not hit-test at its center")
                        let pointInSuperviewSuperview = superview.convert(pointInSuperview, to: superview.superview)
                        XCTAssertTrue(superview.hitTest(pointInSuperviewSuperview) === button,
                                      "Settings action \(id) is not hittable in its mounted parent")
                    }
                    let nextValidKeyView = button.nextValidKeyView
                    XCTAssertTrue(nextValidKeyView == nil || nextValidKeyView?.acceptsFirstResponder == true,
                                  "Settings action \(id) key loop did not resolve to a valid responder")
                    if let nextValidKeyView {
                        XCTAssertFalse(disabledActions.contains { $0 === nextValidKeyView },
                                       "Settings action \(id) key loop included a disabled action")
                    }
                    if shouldBeEnabled {
                        XCTAssertTrue(f.window.makeFirstResponder(button),
                                      "Enabled Settings action \(id) is not keyboard reachable")
                        XCTAssertTrue(f.window.firstResponder === button,
                                      "Settings action \(id) did not receive keyboard focus")
                    }
                }
                try export(f.host, "metadata.extreme.expanded.\(width).\(size.rawValue)")
            }
        }
    }
    private func nativePress(_ element: NSObject) throws -> Bool {
        let selector = NSSelectorFromString("accessibilityPerformPress")
        guard element.responds(to: selector) else {
            XCTFail("Actual root element has no native press action")
            return false
        }
        typealias Press = @convention(c) (AnyObject, Selector) -> Bool
        let didPress = unsafeBitCast(element.method(for: selector), to: Press.self)(element, selector)
        XCTAssertTrue(didPress, "The native accessibility press must succeed")
        return didPress
    }
    func testHelpPopoverReadableAndDismissibleFromRoot() async throws {
        enableAccessibility()
        let f = try fixture(ordered: true); await drain(f.host)
        if orderedMode {
            let ready = await waitForOrderedFixtureReadiness(f)
            XCTAssertTrue(ready, "The ordered Models fixture did not become active and key before timeout")
            XCTAssertTrue(NSApp.isActive)
            XCTAssertTrue(f.window.isVisible)
            XCTAssertTrue(f.window.isKeyWindow)
        }
        let models = await ScarecrowHostingAccessibility.scrollUntilElement(
            "models.gguf.path", in: f.host, scrollViewIdentifier: "scarecrow.page.settings")
        XCTAssertNotNil(models, "The Settings scroll view must materialize the Models card")
        await drain(f.host)
        try export(f.host, "help.closed")
        guard let help = axElements(f.host).first(where: { axValue($0, "accessibilityLabel") as? String == "Models help" }) else {
            XCTFail("Fixture root exposes no SwiftUI Help AX element")
            return
        }
        try enter("/synthetic/help-draft.gguf", f.host); await drain(f.host)
        XCTAssertTrue(f.window.makeFirstResponder(try field(f.host)))
        let focused = f.window.firstResponder
        for width in [720, 1040] {
            f.host.frame.size.width = CGFloat(width); await drain(f.host)
            let didPressHelp = try nativePress(help)
            await drain(f.host)
            let popupCandidate = f.window.childWindows?.first(where: { $0.isVisible })
            if let reason = ScarecrowHostingAccessibility.headlessPopoverLimitation(
                missingControl: popupCandidate == nil,
                actionSucceeded: didPressHelp,
                in: f.host,
                action: "Models Help AXPress") {
                try unavailable(reason)
            }
            let popup = try XCTUnwrap(popupCandidate,
                                     "Help did not expose a fixture-owned popover window")
            let content = try XCTUnwrap(popup.contentView)
            let popupElements = axElements(content)
            func boundedAXText(_ value: AnyObject?) -> String {
                let text = value.map { String(describing: $0) } ?? "<nil>"
                return String(decoding: text.utf8.prefix(1024), as: UTF8.self)
            }
            var popupDiagnostic = "MODELS_HELP_POPUP_AX windowNumber=\(popup.windowNumber) elements=\(popupElements.count)"
            for element in popupElements.prefix(80) {
                let line = "role=\(boundedAXText(axValue(element, "accessibilityRole"))) " +
                    "label=\(boundedAXText(axValue(element, "accessibilityLabel"))) " +
                    "value=\(boundedAXText(axValue(element, "accessibilityValue")))"
                guard popupDiagnostic.utf8.count + line.utf8.count + 1 <= 8192 else { break }
                popupDiagnostic += "\n\(line)"
            }
            print(popupDiagnostic)
            let explanation = "Refresh checks readiness without loading or downloading models. Saved GGUF references do not activate models or change work already in progress."
            XCTAssertTrue(axElements(content).contains {
                axValue($0, "accessibilityRole") as? String == "AXStaticText" &&
                    axValue($0, "accessibilityValue") as? String == explanation
            }, "Actual Help explanation missing")
            try export(content, "help.open.\(width)")
            let escape = try XCTUnwrap(NSEvent.keyEvent(with: .keyDown, location: .zero,
                modifierFlags: [], timestamp: 3, windowNumber: popup.windowNumber, context: nil,
                characters: "\u{1b}", charactersIgnoringModifiers: "\u{1b}", isARepeat: false, keyCode: 53))
            popup.sendEvent(escape); await drain(f.host)
            XCTAssertFalse(popup.isVisible, "Native Escape did not dismiss Help")
            XCTAssertEqual(try field(f.host).stringValue, "/synthetic/help-draft.gguf")
            XCTAssertTrue(f.window.firstResponder === focused)
            try export(f.host, "help.dismissed.\(width)")
        }
    }
    func testNativeKeyboardFocusAndDisabledControlTransitions() async throws {
        enableAccessibility()
        let f = try fixture(); await drain(f.host)
        let models = await ScarecrowHostingAccessibility.scrollUntilElement(
            "models.gguf.path", in: f.host, scrollViewIdentifier: "scarecrow.page.settings")
        XCTAssertNotNil(models, "The Settings scroll view must materialize the Models card")
        await drain(f.host); try export(f.host, "focus.before")
        try enter("/synthetic/keyboard.gguf", f.host); await drain(f.host)
        let inspect = try action("inspect", f.host)
        XCTAssertTrue(inspect.acceptsFirstResponder)
        XCTAssertTrue(f.window.makeFirstResponder(inspect))
        XCTAssertTrue(f.window.firstResponder === inspect)
        try export(f.host, "focus.inspect")
        let space = try XCTUnwrap(NSEvent.keyEvent(with: .keyDown, location: .zero,
            modifierFlags: [], timestamp: 2, windowNumber: f.window.windowNumber, context: nil,
            characters: " ", charactersIgnoringModifiers: " ", isARepeat: false, keyCode: 49))
        inspect.keyDown(with: space); await drain(f.host)
        XCTAssertEqual(f.bridge.calls.filter { $0 == "component_inspect" }.count, 1)
        XCTAssertTrue(try action("save", f.host).accessibilityPerformPress()); await drain(f.host)
        XCTAssertTrue(try action("undo", f.host).accessibilityPerformPress()); await drain(f.host)
        XCTAssertNil(f.bridge.asset)
        let verify = try action("verify", f.host)
        XCTAssertFalse(verify.isEnabled)
        let before = f.bridge.calls.count
        XCTAssertFalse(verify.accessibilityPerformPress()); verify.keyDown(with: space); await drain(f.host)
        XCTAssertEqual(f.bridge.calls.count, before)
        XCTAssertEqual(try field(f.host).stringValue, "/synthetic/keyboard.gguf")
        try export(f.host, "focus.disabled")
    }
}
