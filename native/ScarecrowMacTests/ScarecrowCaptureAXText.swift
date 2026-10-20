import AppKit

/// Shared by the capture render suites.
enum ScarecrowCaptureAXText {
    /// Collect exact strings only from the mounted AppKit and SwiftUI accessibility trees.
    @MainActor
    static func strings(in root: NSView) -> [String] {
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
                let actual = value(object, key)
                if let string = actual as? String { text.append(string) }
                else if let string = actual as? NSAttributedString { text.append(string.string) }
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
            if let actual = NSAccessibility.unignoredDescendant(of: object) as? NSObject,
               actual !== object { walk(actual, depth: depth + 1) }
        }
        // SwiftUI may ignore NSHostingView; the owned fixture window is its AX entry point.
        // Never traverse NSApplication or another window.
        if let window = root.window { walk(window, depth: 0) }
        walk(root, depth: 0)
        return text
    }
}
