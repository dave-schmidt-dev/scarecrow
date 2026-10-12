import AppKit
import SwiftUI
import ScarecrowShared

/// Return submits a nonempty draft; native editing handles Shift-Return and IME.
enum ScarecrowAnnotationReturnAction: Equatable {
    case nativeEditing, submit, ignore
    static func action(shift: Bool, markedText: Bool, busy: Bool, text: String) -> Self {
        if markedText || shift { return .nativeEditing }
        return busy || text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ? .ignore : .submit
    }
}

/// Local text-view bridge: selection, clipboard and composition stay with AppKit.
struct ScarecrowAnnotationTextEditor: NSViewRepresentable {
    @Binding var text: String
    let enabled: Bool
    var label = "Annotation editor"
    @Environment(\.scarecrowTextScale) private var textScale
    let onSubmit: () -> Void

    func makeCoordinator() -> Coordinator { Coordinator(self) }
    func makeNSView(context: Context) -> NSScrollView {
        let scroll = NSScrollView()
        scroll.hasVerticalScroller = true
        scroll.drawsBackground = false
        let editor = NSTextView()
        editor.isRichText = false
        editor.drawsBackground = false
        editor.font = ScarecrowFont.body.nsFont(scale: textScale)
        editor.textColor = NSColor(Color.scarecrowTextPrimary)
        editor.minSize = NSSize(width: 0, height: 70)
        editor.maxSize = NSSize(width: CGFloat.greatestFiniteMagnitude, height: CGFloat.greatestFiniteMagnitude)
        editor.isVerticallyResizable = true
        editor.isHorizontallyResizable = false
        editor.autoresizingMask = [.width]
        editor.textContainer?.widthTracksTextView = true
        editor.delegate = context.coordinator
        editor.string = text
        editor.isEditable = enabled
        editor.setAccessibilityLabel(label)
        editor.setAccessibilityIdentifier("scarecrow.annotation-pane.editor")
        scroll.documentView = editor
        return scroll
    }
    func updateNSView(_ scroll: NSScrollView, context: Context) {
        context.coordinator.parent = self
        guard let editor = scroll.documentView as? NSTextView else { return }
        if editor.string != text && !editor.hasMarkedText() { editor.string = text }
        editor.isEditable = enabled
        editor.font = ScarecrowFont.body.nsFont(scale: textScale)
    }

    final class Coordinator: NSObject, NSTextViewDelegate {
        var parent: ScarecrowAnnotationTextEditor
        init(_ parent: ScarecrowAnnotationTextEditor) { self.parent = parent }
        func textDidChange(_ notification: Notification) {
            guard let editor = notification.object as? NSTextView else { return }
            parent.text = editor.string
        }
        func textView(_ textView: NSTextView, doCommandBy commandSelector: Selector) -> Bool {
            guard commandSelector == #selector(NSResponder.insertNewline(_:)) else { return false }
            let action = ScarecrowAnnotationReturnAction.action(
                shift: NSApp.currentEvent?.modifierFlags.contains(.shift) ?? false,
                markedText: textView.hasMarkedText(), busy: !parent.enabled, text: textView.string)
            switch action {
            case .nativeEditing: return false
            case .ignore: return true
            case .submit:
                parent.text = textView.string
                parent.onSubmit()
                return true
            }
        }
    }
}
