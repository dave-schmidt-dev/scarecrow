import AppKit
import SwiftUI

/// Handles clicks in the unused header space behind the sidebar button.
struct ScarecrowWindowHeaderSurface: NSViewRepresentable {
    func makeNSView(context: Context) -> HeaderView { HeaderView() }
    func updateNSView(_ view: HeaderView, context: Context) {}

    final class HeaderView: NSView {
        private var previousFrame: NSRect?
        override func acceptsFirstMouse(for event: NSEvent?) -> Bool { true }

        override func mouseDown(with event: NSEvent) {
            guard let window else { return }
            if event.clickCount == 2 {
                applyDoubleClick(UserDefaults.standard.string(forKey: "AppleActionOnDoubleClick"), to: window)
            } else if event.clickCount == 1 {
                window.performDrag(with: event)
            }
        }

        func applyDoubleClick(_ preference: String?, to window: NSWindow) {
            guard !window.styleMask.contains(.fullScreen) else { return }
            switch preference?.lowercased() {
            case "minimize":
                window.performMiniaturize(nil)
            case "maximize", "zoom":
                window.performZoom(nil)
            case "fill", nil:
                guard let frame = window.screen?.visibleFrame else { return }
                if window.frame == frame, let previousFrame {
                    window.setFrame(previousFrame, display: true)
                    self.previousFrame = nil
                } else if window.frame != frame {
                    previousFrame = window.frame
                    window.setFrame(frame, display: true)
                } else {
                    window.performZoom(nil)
                }
            default:
                break
            }
        }
    }
}
