import SwiftUI

/// Phone-shaped session surface.  Deliberately not the Mac `SessionView`: that
/// one is sized for a window (`minWidth: 520`) and lives beside a `MenuBarExtra`
/// and a `Settings` scene, neither of which exists on iOS.
public struct CaptureView: View {
    @ObservedObject private var model: SessionModel
    @ObservedObject private var capture: CaptureViewModel

    public init(model: SessionModel, capture: CaptureViewModel) {
        self.model = model
        self.capture = capture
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
                    Text(describe(session))
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            }
        }
        .padding(12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(.quaternary, in: RoundedRectangle(cornerRadius: 10))
    }

    private func describe(_ session: InterruptedSession) -> String {
        let phase = session.lastPhase ?? "unknown"
        switch session.disposition {
        case .recordFailed:
            // INV-6: the one outcome the user has to act on, because the
            // session stays protected until it can be written down.
            return "Could not be written down — still held. Last phase: \(phase)."
        case .transcriptUnreadable:
            // Also actionable, and for a worse reason than a failed write: the
            // session is held because nothing could tell whether it had already
            // finished.
            return "Its record could not be read — still held. Last phase: \(phase)."
        case .noTranscript:
            return "Never started recording. Nothing was captured."
        case .alreadyTerminal:
            return "Complete — closed before the app stopped."
        case .abandonmentRecorded:
            if session.hasIncompleteFiles {
                return "Ended without closing; incomplete audio kept as-is. Last phase: \(phase)."
            }
            return "Ended without closing; recorded as abandoned. Last phase: \(phase)."
        }
    }
}
