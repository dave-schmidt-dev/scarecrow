import SwiftUI

public struct SessionView: View {
    @ObservedObject private var model: SessionModel

    public init(model: SessionModel) {
        self.model = model
    }

    public var body: some View {
        VStack(alignment: .leading, spacing: 20) {
            HStack {
                VStack(alignment: .leading, spacing: 4) {
                    Text("Scarecrow")
                        .font(.largeTitle.weight(.semibold))
                    Text(model.phase.displayName)
                        .foregroundStyle(.secondary)
                }
                Spacer()
                StatusBadge(model: model)
            }

            GroupBox("Session") {
                VStack(alignment: .leading, spacing: 12) {
                    Text(model.status.message)
                        .accessibilityIdentifier(SessionAccessibilityID.status)
                    if let progress = model.status.progress {
                        ProgressView(value: progress)
                            .accessibilityIdentifier(SessionAccessibilityID.progress)
                    }
                    SessionControls(model: model)
                }
                .padding(4)
            }

            if let recoveryMessage = model.recoveryMessage {
                Label(recoveryMessage, systemImage: "exclamationmark.triangle")
                    .foregroundStyle(.yellow)
                    .accessibilityIdentifier(SessionAccessibilityID.recoveryMessage)
            }

            Spacer()
        }
        .padding(28)
        .frame(minWidth: 520, minHeight: 320)
        .preferredColorScheme(.dark)
    }
}

private struct SessionControls: View {
    @ObservedObject var model: SessionModel

    var body: some View {
        HStack(spacing: 10) {
            Button("Start") { model.startRecording() }
                // Command-Return, NOT Return: `keyboardShortcut(_:modifiers:)`
                // defaults `modifiers` to `.command`, so this line reads as
                // "Return" and behaves as Command-Return. Kept on purpose
                // (David, 2026-08-22) -- a modifier is deliberate friction on a
                // control that starts recording. Bare Return would be
                // `.defaultAction`, which also renders Start as the window's
                // default button. `testTheOnlyKeyboardShortcutIsCommandReturnOnStart`
                // pins this, so changing it means changing that test too.
                .keyboardShortcut(.return)
                .disabled(!model.canStart)
                .accessibilityIdentifier(SessionAccessibilityID.start)

            if model.canPause {
                Button("Pause") { model.pauseRecording() }
                    .accessibilityIdentifier(SessionAccessibilityID.pause)
            }
            if model.canResume {
                Button("Resume") { model.resumeRecording() }
                    .accessibilityIdentifier(SessionAccessibilityID.resume)
            }
            Button("Stop") { model.stopRecording() }
                .disabled(!model.canStop)
                .accessibilityIdentifier(SessionAccessibilityID.stop)

            if model.canRecover {
                Button("Recover") { model.recover() }
                    .accessibilityIdentifier(SessionAccessibilityID.recover)
            }
        }
    }
}

// Internal rather than private so it can be rendered on its own. Rendering the
// whole `SessionView` cannot prove the badge consults the phase: the status
// message and the control row differ per phase too, so a badge hard-coded to a
// constant still produced six distinct images and survived the mutation.
struct StatusBadge: View {
    @ObservedObject var model: SessionModel

    var body: some View {
        Label(model.phase.displayName, systemImage: model.phase.systemImage)
            .padding(.horizontal, 10)
            .padding(.vertical, 6)
            .background(.quaternary, in: Capsule())
            .accessibilityIdentifier(SessionAccessibilityID.phase)
    }
}

public struct MenuBarStatusView: View {
    @ObservedObject private var model: SessionModel

    public init(model: SessionModel) {
        self.model = model
    }

    public var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text(model.status.message)
                .accessibilityIdentifier(SessionAccessibilityID.menuStatus)
            Divider()
            // The label is what the button *is*, not what it does, once it is
            // disabled -- but `canStart` is false in four phases, not one, so
            // the old `: "Recording"` told a paused, degraded or post-processing
            // session that it was recording. The menu bar is often the only
            // surface up, so that was the whole of what the user was told.
            Button(model.canStart ? "Start recording" : model.phase.displayName) {
                model.startRecording()
            }
            .disabled(!model.canStart)
            .accessibilityIdentifier(SessionAccessibilityID.menuRecord)
            if model.canPause {
                Button("Pause") { model.pauseRecording() }
                    .accessibilityIdentifier(SessionAccessibilityID.menuPause)
            }
            if model.canResume {
                Button("Resume") { model.resumeRecording() }
                    .accessibilityIdentifier(SessionAccessibilityID.menuResume)
            }
            Button("Stop") { model.stopRecording() }
                .disabled(!model.canStop)
                .accessibilityIdentifier(SessionAccessibilityID.menuStop)
        }
        .padding(8)
        .preferredColorScheme(.dark)
    }
}

public struct SettingsView: View {
    @ObservedObject private var model: SessionModel

    public init(model: SessionModel) {
        self.model = model
    }

    public var body: some View {
        Form {
            Section("Recordings") {
                TextField("Directory", text: $model.recordingsDirectory)
                    .textFieldStyle(.roundedBorder)
                    .accessibilityIdentifier(SessionAccessibilityID.recordingsDirectory)
                Text("The native shell stores no audio yet; capture is a later milestone.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
        }
        .formStyle(.grouped)
        .padding()
        .frame(width: 460)
        .preferredColorScheme(.dark)
    }
}

// Internal rather than private: `displayName` and `systemImage` are the two
// switches where a phase can render as another phase, and a `private` extension
// is invisible even to `@testable import`.
extension SessionPhase {
    var displayName: String {
        switch self {
        case .ready: "Ready"
        case .idle: "Idle"
        case .recording: "Recording"
        case .paused: "Paused"
        case .degraded: "Degraded"
        case .postprocessing: "Post-processing"
        }
    }

    var systemImage: String {
        switch self {
        case .ready, .idle: "circle"
        case .recording: "record.circle"
        case .paused: "pause.circle"
        case .degraded: "exclamationmark.triangle"
        case .postprocessing: "gearshape"
        }
    }
}
