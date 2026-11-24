import AppKit
import Foundation

@MainActor
enum ScarecrowClipboardTextWriter {
    /// Replaces all existing pasteboard flavors after the caller has prepared validated text.
    static func write(_ text: String, to pasteboard: NSPasteboard) -> Bool {
        guard !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return false }
        pasteboard.clearContents()
        return pasteboard.setString(text, forType: .string)
    }
}
