import AppKit
import SwiftUI

/// Seals an open inline edit when the app resigns active or focus leaves the
/// window that shows Recording detail. Popovers, sheets and other child windows
/// of that same window (Change history, Export, a picker) do not count as leaving.
struct ScarecrowRecordingInlineSealObserver: ViewModifier {
    @ObservedObject var detail: ScarecrowRecordingDetailViewModel
    @State private var window: NSWindow?

    func body(content: Content) -> some View {
        content
            .background(ScarecrowHostingWindowReader(window: $window))
            .onReceive(NotificationCenter.default.publisher(for: NSApplication.didResignActiveNotification)) { _ in
                Task { await detail.sealInlineOnResign() }
            }
            .onReceive(NotificationCenter.default.publisher(for: NSWindow.didResignKeyNotification)) { note in
                guard let hosting = window, (note.object as? NSWindow) === hosting else { return }
                // The next key window is only known after this notification returns.
                DispatchQueue.main.async {
                    guard Self.focusLeft(hosting, for: NSApp.keyWindow) else { return }
                    Task { await detail.sealInlineOnResign() }
                }
            }
    }

    /// Whether `key` is outside `hosting` and every sheet or child window it owns.
    static func focusLeft(_ hosting: NSWindow, for key: NSWindow?) -> Bool {
        var candidate = key
        while let current = candidate {
            if current === hosting { return false }
            candidate = current.sheetParent ?? current.parent
        }
        // No key window: the app itself resigned, which its own notification covers.
        return key != nil
    }
}

/// Reports the window a SwiftUI view is mounted in.
private struct ScarecrowHostingWindowReader: NSViewRepresentable {
    @Binding var window: NSWindow?

    func makeNSView(context: Context) -> NSView { WindowView(report: { window = $0 }) }
    func updateNSView(_ nsView: NSView, context: Context) {}

    final class WindowView: NSView {
        private let report: (NSWindow?) -> Void
        init(report: @escaping (NSWindow?) -> Void) { self.report = report; super.init(frame: .zero) }
        required init?(coder: NSCoder) { nil }
        override func viewDidMoveToWindow() {
            super.viewDidMoveToWindow()
            // State must not change during the view update that moved this view.
            let current = window
            DispatchQueue.main.async { [report] in report(current) }
        }
    }
}

extension View {
    /// Seal an open inline edit when focus leaves this window or the app.
    func sealsInlineEditOnResign(_ detail: ScarecrowRecordingDetailViewModel) -> some View {
        modifier(ScarecrowRecordingInlineSealObserver(detail: detail))
    }
}
