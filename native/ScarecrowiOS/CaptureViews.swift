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

            if !capture.interruptedSessions.isEmpty {
                InterruptedSessionList(sessions: capture.interruptedSessions)
            }

            NavigationLink {
                BacklogView(
                    backlog: backlog,
                    interrupted: Set(capture.interruptedSessions.map(\.sessionID))
                )
            } label: {
                Label("Stored on this phone", systemImage: "externaldrive")
                    .font(.footnote)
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

/// Sessions the launch sweep reclaimed.  Shown rather than logged: a phone can
/// kill a background recorder without warning, so an interrupted session is an
/// ordinary outcome the user needs to know about, and INV-6 makes surfacing it
/// an obligation rather than a nicety.
private struct InterruptedSessionList: View {
    let sessions: [InterruptedSession]

    var body: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("Ended without closing")
                .font(.headline)
            ForEach(sessions, id: \.sessionID) { session in
                VStack(alignment: .leading, spacing: 2) {
                    Text(session.sessionID)
                        .font(.subheadline.monospaced())
                    Text(session.summary)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            }
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(.quaternary, in: RoundedRectangle(cornerRadius: 10))
    }

}
