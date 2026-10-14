import AppKit
import Foundation
import XCTest

/// Drives and inspects controls in mounted SwiftUI views through their native AX surface.
@MainActor
enum ScarecrowHostingAccessibility {
    static var orderedRootFixturesEnabled: Bool {
        ProcessInfo.processInfo.environment["SCARECROW_ORDERED_ROOT_FIXTURES"] == "1"
    }

    static func orderRootFixture(_ window: NSWindow, title: String) {
        guard orderedRootFixturesEnabled else { return }
        window.isRestorable = false
        window.title = title
        let requestAccepted = NSRunningApplication.current.activate(options: [.activateIgnoringOtherApps])
        print("ORDERED_FIXTURE_ACTIVATION_REQUEST", "windowNumber=\(window.windowNumber)",
              "accepted=\(requestAccepted)")
        window.orderFront(nil)
    }

    /// Waits for AppKit to finish activating an ordered fixture window.
    static func waitForOrderedRootFixtureReadiness(
        _ window: NSWindow,
        timeout: TimeInterval = 3
    ) async -> Bool {
        guard orderedRootFixturesEnabled else { return true }
        let deadline = Date().addingTimeInterval(timeout)
        var previousState: String?
        var keyRequestSent = false
        repeat {
            let state = orderedFixtureReadinessState(window)
            if state != previousState {
                print("ORDERED_FIXTURE_READINESS", state)
                previousState = state
            }
            if NSApp.isActive && window.isKeyWindow { return true }
            if NSApp.isActive && !window.isKeyWindow && !keyRequestSent {
                window.makeKeyAndOrderFront(nil)
                keyRequestSent = true
                print("ORDERED_FIXTURE_KEY_REQUEST", "windowNumber=\(window.windowNumber)")
            }
            if let contentView = window.contentView {
                await drain(contentView, duration: 0.05)
            } else {
                try? await Task.sleep(for: .milliseconds(10))
            }
        } while Date() < deadline
        return NSApp.isActive && window.isKeyWindow
    }

    private static func orderedFixtureReadinessState(_ target: NSWindow) -> String {
        let keyIdentity: String
        if let keyWindow = NSApp.keyWindow {
            keyIdentity = keyWindow === target
                ? "target(windowNumber=\(target.windowNumber))"
                : "other-owned(windowNumber=\(keyWindow.windowNumber))"
        } else {
            keyIdentity = "none"
        }
        return "active=\(NSApp.isActive) targetVisible=\(target.isVisible) " +
            "targetKey=\(target.isKeyWindow) currentKey=\(keyIdentity) " +
            "finishedLaunching=\(NSRunningApplication.current.isFinishedLaunching) " +
            "activationPolicy=\(NSApp.activationPolicy().rawValue)"
    }

    static func enable(for testCase: XCTestCase) {
        let attribute = "AXEnhancedUserInterface" as NSString
        let set = NSSelectorFromString("accessibilitySetValue:forAttribute:")
        let get = NSSelectorFromString("accessibilityAttributeValue:")
        let previous = NSApp.perform(get, with: attribute)?.takeUnretainedValue()
            ?? NSNumber(value: false)
        _ = NSApp.perform(set, with: NSNumber(value: true), with: attribute)
        testCase.addTeardownBlock { @MainActor in
            _ = NSApp.perform(set, with: previous, with: attribute)
        }
    }

    static func drain(_ host: NSView, duration: TimeInterval = 0.25) async {
        let deadline = Date().addingTimeInterval(duration)
        repeat {
            settleAppKit(host)
            try? await Task.sleep(for: .milliseconds(5))
        } while Date() < deadline
        host.layoutSubtreeIfNeeded()
    }

    static func value(_ object: NSObject, _ name: String) -> AnyObject? {
        let selectorName = [
            "AXRole": "accessibilityRole",
            "AXIdentifier": "accessibilityIdentifier",
            "AXLabel": "accessibilityLabel",
            "AXValue": "accessibilityValue",
            "AXTitle": "accessibilityTitle",
        ][name] ?? name
        let selector = NSSelectorFromString(selectorName)
        // `isAccessibilityEnabled` is a scalar Bool selector on some AX objects;
        // read its object-valued AXEnabled attribute below instead of `perform`.
        if name != "isAccessibilityEnabled",
           object.responds(to: selector), let result = object.perform(selector)?.takeUnretainedValue() {
            return result
        }
        let attribute = [
            "accessibilityIdentifier": "AXIdentifier",
            "accessibilityLabel": "AXLabel",
            "accessibilityValue": "AXValue",
            "accessibilityTitle": "AXTitle",
            "isAccessibilityEnabled": "AXEnabled",
        ][name] ?? name
        let getter = NSSelectorFromString("accessibilityAttributeValue:")
        guard object.responds(to: getter) else { return nil }
        return object.perform(getter, with: attribute as NSString)?.takeUnretainedValue()
    }

    static func elements(in host: NSView) -> [NSObject] {
        var seen = Set<ObjectIdentifier>()
        var result: [NSObject] = []
        if let window = host.window {
            for ownedWindow in fixtureWindows(rootedAt: window) {
                walk(ownedWindow, depth: 0, seen: &seen, into: &result)
            }
        }
        walk(host, depth: 0, seen: &seen, into: &result)
        return result
    }

    static func annotationPaneAccessibilityEvidence(in host: NSView, limit: Int = 80) -> String {
        elements(in: host).compactMap { element -> String? in
            guard let identifier = value(element, "accessibilityIdentifier") as? String,
                  identifier.hasPrefix("scarecrow.annotation-pane") else { return nil }
            let role = value(element, "accessibilityRole") as? String ?? "<no-role>"
            let enabled = isEnabled(element).map { String(describing: $0) } ?? "<unknown>"
            let frame = frame(of: element, in: host).map { String(describing: $0) } ?? "<no-frame>"
            return "\(identifier) role=\(role) enabled=\(enabled) frame=\(frame)"
        }.prefix(limit).joined(separator: " | ")
    }

    static func recordAnnotationPopoverSnapshot(
        _ phase: String,
        in host: NSView,
        testCase: XCTestCase
    ) {
        let paneElements = annotationPaneAccessibilityEvidence(in: host)
        let popovers = visibleFixturePopovers(in: host).map { window in
            "windowNumber=\(window.windowNumber) title=\(window.title) " +
                "frame=\(window.frame) key=\(window.isKeyWindow) main=\(window.isMainWindow) " +
                "parent=\(window.parent?.windowNumber.description ?? "none") " +
                "content=\(window.contentView.map { String(describing: type(of: $0)) } ?? "none")"
        }.joined(separator: " | ")
        print("CONTEXT_POPOVER_SNAPSHOT", phase,
              "annotationPaneAX=\(paneElements.isEmpty ? "none" : paneElements)",
              "visibleFixturePopovers=\(popovers.isEmpty ? "none" : popovers)")

        attachFixtureView(host, name: "Context popover \(phase) root", testCase: testCase)
        for (index, window) in visibleFixturePopovers(in: host).enumerated() {
            if let contentView = window.contentView {
                attachFixtureView(contentView,
                                  name: "Context popover \(phase) owned window \(index + 1)",
                                  testCase: testCase)
            }
        }
    }

    /// Reports only the known no-presentation capability of hidden, non-key headless fixtures.
    static func headlessPopoverLimitation(
        missingControl: Bool,
        actionSucceeded: Bool,
        in host: NSView,
        action: String
    ) -> String? {
        guard missingControl,
              actionSucceeded,
              !orderedRootFixturesEnabled,
              let window = host.window,
              !window.isVisible,
              !window.isKeyWindow,
              visibleFixturePopovers(in: host).isEmpty else { return nil }
        return "\(action) dispatched, but no owned popover appeared in the hidden, non-key headless fixture " +
            "(visible=\(window.isVisible), key=\(window.isKeyWindow), windowNumber=\(window.windowNumber))."
    }

    private static func fixtureWindows(rootedAt root: NSWindow) -> [NSWindow] {
        var seen = Set<ObjectIdentifier>()
        var result: [NSWindow] = []

        func append(_ window: NSWindow) {
            guard seen.insert(ObjectIdentifier(window)).inserted else { return }
            result.append(window)
            for child in window.childWindows ?? [] { append(child) }
        }

        append(root)
        guard orderedRootFixturesEnabled else { return result }

        // NSApp.windows is confined to this test process. Include visible transient
        // popover/menu windows attached to this fixture even when AppKit omits them
        // from the root's child-window list; never inspect another process.
        for candidate in NSApp.windows where candidate.isVisible && candidate !== root {
            if belongsToFixture(candidate, rootedAt: root) || candidate.level == .popUpMenu {
                append(candidate)
            }
        }
        return result
    }

    private static func belongsToFixture(_ candidate: NSWindow, rootedAt root: NSWindow) -> Bool {
        var current: NSWindow? = candidate
        var depth = 0
        while let window = current, depth < 40 {
            if window === root { return true }
            current = window.parent
            depth += 1
        }
        return false
    }

    private static func visibleFixturePopovers(in host: NSView) -> [NSWindow] {
        guard let root = host.window else { return [] }
        return fixtureWindows(rootedAt: root).filter {
            $0 !== root && $0.isVisible && belongsToFixture($0, rootedAt: root)
        }
    }

    private static func attachFixtureView(_ view: NSView, name: String, testCase: XCTestCase) {
        view.layoutSubtreeIfNeeded()
        view.displayIfNeeded()
        guard !view.bounds.isEmpty,
              let bitmap = view.bitmapImageRepForCachingDisplay(in: view.bounds) else {
            print("CONTEXT_POPOVER_RENDER_UNAVAILABLE", name, view.bounds)
            return
        }
        view.cacheDisplay(in: view.bounds, to: bitmap)
        let image = NSImage(size: view.bounds.size)
        image.addRepresentation(bitmap)
        let attachment = XCTAttachment(image: image)
        attachment.name = name
        attachment.lifetime = .keepAlways
        testCase.add(attachment)
    }

    static func element(
        _ identifier: String,
        in host: NSView,
        timeout: TimeInterval = 5
    ) async -> NSObject? {
        let deadline = Date().addingTimeInterval(timeout)
        repeat {
            settleAppKit(host)
            if let found = elements(in: host).first(where: {
                value($0, "accessibilityIdentifier") as? String == identifier
            }) {
                return found
            }
            try? await Task.sleep(for: .milliseconds(20))
        } while Date() < deadline
        return nil
    }

    static func performPress(_ element: NSObject) -> Bool? {
        let selector = NSSelectorFromString("accessibilityPerformPress")
        guard element.responds(to: selector) else { return nil }
        typealias Press = @convention(c) (AnyObject, Selector) -> Bool
        return unsafeBitCast(element.method(for: selector), to: Press.self)(element, selector)
    }

    static func setValue(_ value: String, on element: NSObject, in host: NSView) -> Bool {
        let identifier = self.value(element, "accessibilityIdentifier") as? String
        let targetFrame = frame(of: element, in: host)
        let mounted = elements(in: host)

        func matches(_ view: NSView) -> Bool {
            if view === element { return true }
            if let identifier, self.value(view, "accessibilityIdentifier") as? String == identifier {
                return true
            }
            guard let targetFrame, let viewFrame = frame(of: view, in: host) else { return false }
            return targetFrame.insetBy(dx: -2, dy: -2).contains(viewFrame)
                || viewFrame.insetBy(dx: -2, dy: -2).contains(targetFrame)
        }

        if let field = (element as? NSTextField)
            ?? mounted.compactMap({ $0 as? NSTextField }).first(where: matches) {
            guard field.isEditable else { return false }
            field.stringValue = value
            field.delegate?.controlTextDidChange?(Notification(
                name: NSControl.textDidChangeNotification, object: field))
            return true
        }
        if let textView = (element as? NSTextView)
            ?? mounted.compactMap({ $0 as? NSTextView }).first(where: matches) {
            guard textView.isEditable else { return false }
            textView.string = value
            textView.delegate?.textDidChange?(Notification(name: NSText.didChangeNotification, object: textView))
            return true
        }
        return false
    }

    static func isEnabled(_ element: NSObject) -> Bool? {
        if let control = element as? NSControl { return control.isEnabled }
        let selector = NSSelectorFromString("isAccessibilityEnabled")
        if element.responds(to: selector) {
            typealias Enabled = @convention(c) (AnyObject, Selector) -> Bool
            return unsafeBitCast(element.method(for: selector), to: Enabled.self)(element, selector)
        }
        return (value(element, "isAccessibilityEnabled") as? NSNumber)?.boolValue
    }

    static func text(in host: NSView) -> String {
        elements(in: host).flatMap { element in
            ["accessibilityLabel", "accessibilityValue", "accessibilityTitle"].compactMap {
                value(element, $0) as? String
            }
        }.filter { !$0.isEmpty }.joined(separator: " ")
    }

    static func frame(of element: NSObject, in host: NSView) -> CGRect? {
        if let view = element as? NSView, view.window === host.window {
            return host.convert(view.bounds, from: view)
        }
        guard let window = host.window,
              let accessible = element as? any NSAccessibilityElementProtocol else { return nil }
        let screenFrame = accessible.accessibilityFrame()
        guard !screenFrame.isEmpty else { return nil }
        return host.convert(window.convertFromScreen(screenFrame), from: nil)
    }

    /// Scrolls the named mounted AppKit scroll view until a lazy child exists in the AX tree.
    static func scrollUntilElement(
        _ identifier: String,
        in host: NSView,
        scrollViewIdentifier: String,
        timeout: TimeInterval = 8
    ) async -> NSObject? {
        let deadline = Date().addingTimeInterval(timeout)
        guard let scrollView = mountedScrollView(in: host, identifier: scrollViewIdentifier),
              let document = scrollView.documentView else { return nil }

        let clipView = scrollView.contentView
        repeat {
            let found = await element(identifier, in: host, timeout: 0.05)
            let targetFrame = found.flatMap { documentFrame(of: $0, in: host, document: document) }
            let visibleRect = clipView.documentVisibleRect
            if let found, let targetFrame,
               visibleRect.insetBy(dx: -0.5, dy: -0.5).contains(targetFrame) {
                return found
            }

            let origin = clipView.bounds.origin
            let minimumY = document.bounds.minY
            let maximumY = max(minimumY, document.bounds.maxY - clipView.bounds.height)
            let step = max(96, clipView.bounds.height * 0.7)
            let nextY: CGFloat
            if let targetFrame {
                if document.isFlipped {
                    if targetFrame.minY < visibleRect.minY - 0.5 {
                        nextY = max(minimumY, origin.y - step)
                    } else if targetFrame.maxY > visibleRect.maxY + 0.5 {
                        nextY = min(maximumY, origin.y + step)
                    } else {
                        break
                    }
                } else {
                    if targetFrame.maxY > visibleRect.maxY + 0.5 {
                        nextY = min(maximumY, origin.y + step)
                    } else if targetFrame.minY < visibleRect.minY - 0.5 {
                        nextY = max(minimumY, origin.y - step)
                    } else {
                        break
                    }
                }
            } else {
                let topY = document.isFlipped ? minimumY : maximumY
                if abs(origin.y - topY) > 0.5 {
                    nextY = topY
                } else {
                    nextY = document.isFlipped
                        ? min(maximumY, origin.y + step)
                        : max(minimumY, origin.y - step)
                }
            }
            guard abs(nextY - origin.y) > 0.5 else { break }

            clipView.scroll(to: NSPoint(x: origin.x, y: nextY))
            scrollView.reflectScrolledClipView(clipView)
            await drain(host, duration: 0.05)
        } while Date() < deadline

        guard let found = await element(identifier, in: host, timeout: 0.1),
              let targetFrame = documentFrame(of: found, in: host, document: document),
              clipView.documentVisibleRect.insetBy(dx: -0.5, dy: -0.5).contains(targetFrame) else {
            return nil
        }
        return found
    }

    /// Runs one synchronous AppKit turn from async polling helpers.
    private static func settleAppKit(_ host: NSView) {
        host.layoutSubtreeIfNeeded()
        host.window?.displayIfNeeded()
        _ = RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.005))
    }

    /// Resolves the actual mounted AppKit scroll view behind a SwiftUI accessibility scope.
    static func mountedScrollView(in host: NSView, identifier: String) -> NSScrollView? {
        let candidates = descendants(host).compactMap { $0 as? NSScrollView }
            .filter { $0.documentView != nil }
        if let nativeMatch = candidates.first(where: { $0.accessibilityIdentifier() == identifier }) {
            return nativeMatch
        }

        if let scope = elements(in: host).first(where: {
            value($0, "accessibilityIdentifier") as? String == identifier
        }), var view = scope as? NSView {
            while true {
                if let scrollView = view as? NSScrollView,
                   candidates.contains(where: { $0 === scrollView }) {
                    return scrollView
                }
                guard view !== host, let parent = view.superview else { break }
                view = parent
            }
        }

        let outermost = candidates.filter { candidate in
            candidates.allSatisfy { candidate === $0 || isAncestor(candidate, of: $0) }
        }
        return outermost.count == 1 ? outermost[0] : nil
    }

    private static func isAncestor(_ ancestor: NSView, of view: NSView) -> Bool {
        var parent = view.superview
        while let current = parent {
            if current === ancestor { return true }
            parent = current.superview
        }
        return false
    }

    private static func documentFrame(of element: NSObject, in host: NSView, document: NSView) -> CGRect? {
        guard let hostFrame = frame(of: element, in: host),
              let window = host.window,
              document.window === window else { return nil }
        return document.convert(host.convert(hostFrame, to: nil), from: nil)
    }

    private static func descendants(_ view: NSView) -> [NSView] {
        [view] + view.subviews.flatMap(descendants)
    }

    private static func walk(
        _ object: NSObject,
        depth: Int,
        seen: inout Set<ObjectIdentifier>,
        into result: inout [NSObject]
    ) {
        guard depth < 40, result.count < 4_000,
              seen.insert(ObjectIdentifier(object)).inserted else { return }
        result.append(object)
        if let view = object as? NSView {
            for child in view.subviews { walk(child, depth: depth + 1, seen: &seen, into: &result) }
            for child in NSAccessibility.unignoredChildren(from: view.subviews) as? [NSObject] ?? [] {
                walk(child, depth: depth + 1, seen: &seen, into: &result)
            }
        }
        for key in ["accessibilityChildren", "accessibilityVisibleChildren",
                    "accessibilityChildrenInNavigationOrder"] {
            for child in value(object, key) as? [NSObject] ?? [] {
                walk(child, depth: depth + 1, seen: &seen, into: &result)
            }
        }
        if let child = NSAccessibility.unignoredDescendant(of: object) as? NSObject,
           child !== object {
            walk(child, depth: depth + 1, seen: &seen, into: &result)
        }
    }
}
