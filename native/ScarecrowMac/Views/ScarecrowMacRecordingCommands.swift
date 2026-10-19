import SwiftUI

/// The Recording menu's items and when each is available.
///
/// Availability mirrors the capture rail (`ScarecrowMacCaptureRingAction`): Start,
/// Pause and Resume are the ring; Stop and Process is the rail's Process button,
/// which exists only while paused. Every shortcut carries Command so none can
/// steal a keystroke from the session-name or annotation fields.
public enum ScarecrowMacRecordingCommand: CaseIterable, Sendable {
    case start, pause, resume, process

    public var title: String {
        switch self {
        case .start: "Start Recording"
        case .pause: "Pause Recording"
        case .resume: "Resume Recording"
        case .process: "Stop and Process"
        }
    }

    public var key: KeyEquivalent {
        switch self {
        case .start: "r"
        case .pause, .resume: "p"
        case .process: "s"
        }
    }

    public var modifiers: EventModifiers {
        switch self {
        case .start: .command
        case .pause, .resume, .process: [.command, .shift]
        }
    }

    public func isEnabled(
        canStart: Bool, canPause: Bool, canResume: Bool, isStarting: Bool, isPausing: Bool
    ) -> Bool {
        switch self {
        case .start: canStart && !isStarting
        case .pause: canPause && !isPausing
        case .resume, .process: canResume && !isPausing
        }
    }

    /// Pause and Resume share one menu slot and one shortcut: Resume while paused.
    public static func pauseOrResume(canResume: Bool) -> ScarecrowMacRecordingCommand {
        canResume ? .resume : .pause
    }
}

/// The Recording menu. Observes the recorder so items enable and disable as it changes.
struct ScarecrowMacRecordingCommands: Commands {
    @ObservedObject var recorder: ScarecrowLocalRecorderViewModel

    var body: some Commands {
        CommandMenu("Recording") {
            item(.start) { recorder.start() }
            let toggle = ScarecrowMacRecordingCommand.pauseOrResume(canResume: recorder.canResume)
            item(toggle) { toggle == .resume ? recorder.resume() : recorder.pause() }
            item(.process) { recorder.stop() }
        }
    }

    private func item(_ command: ScarecrowMacRecordingCommand, action: @escaping () -> Void) -> some View {
        Button(command.title, action: action)
            .keyboardShortcut(command.key, modifiers: command.modifiers)
            .disabled(!command.isEnabled(
                canStart: recorder.canStart, canPause: recorder.canPause, canResume: recorder.canResume,
                isStarting: recorder.isStarting, isPausing: recorder.isPausing))
    }
}
