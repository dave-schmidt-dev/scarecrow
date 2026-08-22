import SwiftUI

/// Phone-shaped session surface.  Deliberately not the Mac `SessionView`: that
/// one is sized for a window (`minWidth: 520`) and lives beside a `MenuBarExtra`
/// and a `Settings` scene, neither of which exists on iOS.
public struct CaptureView: View {
    @ObservedObject private var model: SessionModel
    @ObservedObject private var capture: CaptureViewModel
    @ObservedObject private var backlog: BacklogViewModel

    public init(model: SessionModel, capture: CaptureViewModel, backlog: BacklogViewModel) {
        self.model = model
        self.capture = capture
        self.backlog = backlog
    }

    public var body: some View {
        VStack(alignment: .leading, spacing: 20) {
            Text("Scarecrow")
                .font(.largeTitle.weight(.semibold))

            Text(model.status.message)
                .foregroundStyle(statusColor)
                .accessibilityIdentifier(SessionAccessibilityID.status)

            if let progress = model.status.progress {
                ProgressView(value: progress)
                    .accessibilityIdentifier(SessionAccessibilityID.progress)
            }

            if let recovery = model.recoveryMessage {
                Label(recovery, systemImage: "exclamationmark.triangle")
                    .font(.footnote)
                    .foregroundStyle(.yellow)
                    .accessibilityIdentifier(SessionAccessibilityID.recoveryMessage)
            }

            NavigationLink {
                BacklogView(
                    backlog: backlog,
                    interrupted: Set(capture.interruptedSessions.map(\.sessionID))
                )
            } label: {
                VStack(alignment: .leading, spacing: 2) {
                    Label("Stored on this phone", systemImage: "externaldrive")
                        .font(.footnote)
                    // A count and a way in, rather than a second list of the
                    // same sessions.  The backlog badges these on the row that
                    // also says where the session is in the queue; two lists
                    // would show one session twice, saying different things
                    // about it, which is what `BacklogViews` refuses to do.
                    if !capture.interruptedSessions.isEmpty {
                        Text(capture.interruptedSessions.count == 1
                            ? "1 session ended without closing"
                            : "\(capture.interruptedSessions.count) sessions ended without closing")
                            .font(.caption)
                            .foregroundStyle(.yellow)
                            .accessibilityIdentifier(SessionAccessibilityID.recoveryMessage + "-count")
                    }
                }
            }
            .accessibilityIdentifier(BacklogAccessibilityID.list + "-link")

            Spacer()

            controls
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .padding(28)
        .preferredColorScheme(.dark)
    }

    @ViewBuilder private var controls: some View {
        if model.canStart {
            Button("Start recording") { capture.start() }
                .buttonStyle(.borderedProminent)
                .controlSize(.large)
                .frame(maxWidth: .infinity)
                .accessibilityIdentifier(SessionAccessibilityID.start)
        } else if model.canRecover {
            Button("Dismiss") { model.recover() }
                .buttonStyle(.bordered)
                .controlSize(.large)
                .frame(maxWidth: .infinity)
                .accessibilityIdentifier(SessionAccessibilityID.recover)
        } else {
            Button("Stop") { capture.stop() }
                .buttonStyle(.borderedProminent)
                .controlSize(.large)
                .frame(maxWidth: .infinity)
                .disabled(!model.canStop)
                .accessibilityIdentifier(SessionAccessibilityID.stop)
        }
    }

    private var statusColor: Color {
        switch model.status.severity {
        case .failure: .red
        case .warning: .yellow
        case .success: .green
        case .neutral: .secondary
        }
    }
}

