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
            body["asset"] = makeAsset(path: payload["path"] as! String)
            body["load_verified"] = false
        } else {
            if name == "component_select" {
                guard payload["expected_revision"] as? Int == revision else { throw NSError(domain: "stale", code: 1) }
                if payload["verify"] as? Bool == true { throw NSError(domain: "unsupported-owner", code: 1) }
                asset = makeAsset(path: payload["path"] as! String); revision += 1
            }
            if name == "component_clear" {
                guard payload["expected_revision"] as? Int == revision else { throw NSError(domain: "stale", code: 1) }
                if asset != nil { asset = nil; revision += 1 }
            }
            body["selection"] = ["revision": revision, "asset": asset as Any? ?? NSNull(),
                                 "receipt": NSNull(), "invalidated": false]
            body["load_verified"] = false; body["applies_to"] = "next_summary_admission"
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
            f.defaults.removePersistentDomain(forName: f.suiteName)
            try? FileManager.default.removeItem(at: f.directory)
        }
        fixtures.removeAll(); super.tearDown()
    }
    private func fixture(width: Int = 720, bridge: RootBridge? = nil,
                         defaults: UserDefaults? = nil, suite: String? = nil,
                         destination: ScarecrowDesign.Destination = .settings, ordered: Bool = false) throws -> Fixture {
        let suiteName = suite ?? "ScarecrowModelsRoot.\(UUID().uuidString)"
        let preferences = try XCTUnwrap(defaults ?? UserDefaults(suiteName: suiteName))
        preferences.set(true, forKey: "ScarecrowMacSidebarExpanded")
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
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false; window.contentView = host
        let f = Fixture(suiteName: suiteName, defaults: preferences, directory: directory,
                        bridge: wire, recorder: recorder, nearby: nearby, window: window, host: host)
        fixtures.append(f); host.layoutSubtreeIfNeeded()
        window.identifier = NSUserInterfaceItemIdentifier(suiteName)
        if ordered && orderedMode {
            // Main runs this opt-in only while holding the canonical UI lock.
            window.orderFront(nil); host.layoutSubtreeIfNeeded()
            XCTAssertTrue(window.isVisible)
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
    private func press(_ id: String, in host: NSView) throws {
        let element = try XCTUnwrap(axElements(host).first { axValue($0, "accessibilityIdentifier") as? String == id },
                                   "Actual root AX element missing: \(id)")
        if let action = element as? any NSAccessibilityButton {
            XCTAssertTrue(action.accessibilityPerformPress(), id)
        } else {
            let selector = NSSelectorFromString("accessibilityPerformPress")
            guard element.responds(to: selector) else { try unavailable("Root AX element \(id) exposes no native press"); return }
            typealias Press = @convention(c) (AnyObject, Selector) -> Bool
            let action = unsafeBitCast(element.method(for: selector), to: Press.self)
            XCTAssertTrue(action(element, selector), id)
        }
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
        let f = try fixture(destination: .capture, ordered: true); await drain(f.host)
        try export(f.host, "navigation.capture")
        await drain(f.host)
        print("ROOT AX IDS", axElements(f.host).compactMap { axValue($0, "accessibilityIdentifier") as? String })
        print("ROOT AX COUNTS", axElements(f.host).count, f.host.accessibilityChildren()?.count ?? -1,
              descendants(f.host).map { String(describing: type(of: $0)) })
        let topPoint = NSPoint(x: 80, y: 186)
        let point = NSPoint(x: topPoint.x, y: f.host.isFlipped ? topPoint.y : f.host.bounds.height - topPoint.y)
        let location = f.host.convert(point, to: nil)
        let down = try XCTUnwrap(NSEvent.mouseEvent(with: .leftMouseDown, location: location,
            modifierFlags: [], timestamp: 1, windowNumber: f.window.windowNumber, context: nil,
            eventNumber: 1, clickCount: 1, pressure: 1))
        let up = try XCTUnwrap(NSEvent.mouseEvent(with: .leftMouseUp, location: location,
            modifierFlags: [], timestamp: 1.1, windowNumber: f.window.windowNumber, context: nil,
            eventNumber: 2, clickCount: 1, pressure: 0))
        print("ROOT MOUSE TARGET", f.host.isFlipped, f.window.windowNumber,
              f.host.hitTest(point).map { String(describing: type(of: $0)) } ?? "none")
        if orderedMode {
            f.window.sendEvent(down); f.window.sendEvent(up)
        } else {
            f.host.mouseDown(with: down); f.host.mouseUp(with: up)
        }
        await drain(f.host)
        try export(f.host, "navigation.settings")
        guard descendants(f.host).contains(where: { $0.accessibilityIdentifier() == "models.gguf.path" }) else {
            try unavailable("AX traversal plus own-window and own-responder mouse probes could not navigate fixture NSWindow(windowNumber\(f.window.windowNumber)); actual root navigation remains Unverified")
            return
        }
        // If a future headless host exposes the real navigation actions, require
        // their complete round trips instead of treating one click as success.
        try enter("/synthetic/navigation.gguf", f.host); await drain(f.host)
        XCTAssertTrue(try action("inspect", f.host).accessibilityPerformPress()); await drain(f.host)
        XCTAssertTrue(try action("save", f.host).accessibilityPerformPress()); await drain(f.host)
        let requests = f.bridge.calls.count
        for destination in ["capture", "recordings"] {
            try press("scarecrow.nav.\(destination)", in: f.host); await drain(f.host)
            XCTAssertFalse(descendants(f.host).contains { $0.accessibilityIdentifier() == "models.gguf.path" })
            try export(f.host, "navigation.\(destination).roundtrip")
            try press("scarecrow.nav.settings", in: f.host); await drain(f.host)
            XCTAssertEqual(try field(f.host).stringValue, "/synthetic/navigation.gguf")
            XCTAssertEqual(f.bridge.asset?["path"] as? String, "/synthetic/navigation.gguf")
            XCTAssertEqual(f.bridge.revision, 1)
            XCTAssertEqual(f.bridge.calls.count, requests)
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
        let f = try fixture(); await drain(f.host); try export(f.host, "refresh.before")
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
        let first = try fixture(); await drain(first.host); try export(first.host, "relaunch.before")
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
        let f = try fixture(ordered: true); f.bridge.name = String(repeating: "N", count: 512)
        f.bridge.architecture = String(repeating: "A", count: 512)
        f.bridge.license = String(repeating: "L", count: 512)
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
        print("ROOT METADATA AX CHILDREN", f.host.accessibilityChildren()?.count ?? -1)
        guard orderedMode else {
            try unavailable("Actual SwiftUI Reference details disclosure is absent from the un-ordered root AX tree; expanded extreme metadata remains Unverified")
            return
        }
        try enter("/" + String(repeating: "p", count: 4095), f.host); await drain(f.host)
        XCTAssertTrue(try action("inspect", f.host).accessibilityPerformPress()); await drain(f.host)
        let disclosure = try XCTUnwrap(axElements(f.host).first {
            axValue($0, "accessibilityLabel") as? String == "Reference details"
        }, "Actual Reference details disclosure missing in ordered root")
        try nativePress(disclosure); await drain(f.host)
        let labels = axElements(f.host).compactMap { axValue($0, "accessibilityLabel") as? String }
        XCTAssertTrue(labels.contains(f.bridge.name), "Expanded model name missing")
        XCTAssertTrue(labels.contains("Architecture: \(f.bridge.architecture)"), "Expanded architecture missing")
        XCTAssertTrue(labels.contains("License metadata: \(f.bridge.license!)"), "Expanded license missing")
        for size in ScarecrowMacTextSize.allCases {
            f.defaults.set(size.rawValue, forKey: ScarecrowMacTextSize.userDefaultsKey)
            for width in [720, 1040] {
                f.host.frame.size.width = CGFloat(width); await drain(f.host)
                for button in descendants(f.host).compactMap({ $0 as? ScarecrowModelsAction.Button }) {
                    let rect = f.host.convert(button.bounds, from: button)
                    XCTAssertTrue(f.host.bounds.contains(rect), "Expanded details hid essential action \(button.identifier?.rawValue ?? "unknown")")
                }
                try export(f.host, "metadata.extreme.expanded.\(width).\(size.rawValue)")
            }
        }
    }
    private func nativePress(_ element: NSObject) throws {
        let selector = NSSelectorFromString("accessibilityPerformPress")
        guard element.responds(to: selector) else {
            try unavailable("Actual root element has no native press action"); return
        }
        typealias Press = @convention(c) (AnyObject, Selector) -> Bool
        XCTAssertTrue(unsafeBitCast(element.method(for: selector), to: Press.self)(element, selector))
    }
    func testHelpPopoverReadableAndDismissibleFromRoot() async throws {
        let f = try fixture(ordered: true); await drain(f.host); try export(f.host, "help.closed")
        guard let help = axElements(f.host).first(where: { axValue($0, "accessibilityLabel") as? String == "Models help" }) else {
            try unavailable("Fixture root exposes no SwiftUI Help AX element; popup/focus recovery remains Unverified")
            return
        }
        try enter("/synthetic/help-draft.gguf", f.host); await drain(f.host)
        XCTAssertTrue(f.window.makeFirstResponder(try field(f.host)))
        let focused = f.window.firstResponder
        for width in [720, 1040] {
            f.host.frame.size.width = CGFloat(width); await drain(f.host)
            try nativePress(help); await drain(f.host)
            let popup = try XCTUnwrap(f.window.childWindows?.first(where: { $0.isVisible }),
                                     "Help did not expose a fixture-owned popover window")
            let content = try XCTUnwrap(popup.contentView)
            let explanation = "Refresh checks readiness without loading or downloading models. Saved GGUF references do not activate models or change work already in progress."
            XCTAssertTrue(axElements(content).contains {
                axValue($0, "accessibilityLabel") as? String == explanation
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
        let f = try fixture(); await drain(f.host); try export(f.host, "focus.before")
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
