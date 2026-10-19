import AppKit
import Foundation

/// What VoiceOver says when the recorder changes state or reports an error.
///
/// Pure so the wording is unit tested; the view model decides when to speak
/// and `ScarecrowMacAccessibilityAnnouncer` does the speaking.
public enum ScarecrowRecordingAnnouncement {
    /// The sentence for a runtime-state change, or nil when nothing should be said
    /// (no change, or a return to idle, which a screen reader user already heard as
    /// the stop, save or discard that caused it).
    public static func runtime(
        from old: ScarecrowBridgeRuntimeState, to new: ScarecrowBridgeRuntimeState
    ) -> String? {
        guard old != new else { return nil }
        switch new {
        case .recording: return old == .paused ? "Recording resumed" : "Recording started"
        case .paused: return "Recording paused"
        case .processing: return "Recording stopped. Processing"
        case .stopped: return old == .processing ? "Processing finished" : "Recording stopped"
        case .discarded: return "Recording discarded"
        case .error: return "Recorder error"
        case .idle: return nil
        }
    }

    /// The sentence for a new error message, or nil when it was cleared or blank.
    public static func error(_ message: String?) -> String? {
        guard let message, !message.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return nil }
        return "Error: \(message)"
    }
}

/// Posts an announcement to VoiceOver. A no-op where there is no running app
/// (unit-test hosts), so callers never need to guard.
@MainActor
public enum ScarecrowMacAccessibilityAnnouncer {
    public static func post(_ text: String) {
        guard let app = NSApp else { return }
        let element: Any = app.mainWindow ?? app.keyWindow ?? app
        NSAccessibility.post(
            element: element,
            notification: .announcementRequested,
            userInfo: [
                .announcement: text,
                .priority: NSAccessibilityPriorityLevel.high.rawValue,
            ])
    }
}
