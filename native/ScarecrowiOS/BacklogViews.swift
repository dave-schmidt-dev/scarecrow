import SwiftUI

public enum BacklogAccessibilityID {
    public static let list = "backlog-list"
    public static let condition = "backlog-condition"
    public static let notice = "backlog-notice"
    public static let delete = "backlog-delete-button"
    public static let empty = "backlog-empty"
}

/// What is on the phone, and how to get rid of it.
///
/// T8 requires the warning to arrive early enough to act on, and acting on it
/// needs somewhere to act. Every sentence here comes from the catalog or from
/// the delete outcome; nothing on this screen re-derives which standings are
/// destructive, because the moment two places know that they can disagree, and
/// the one the user reads is the one that would be wrong.
public struct BacklogView: View {
    @ObservedObject private var backlog: BacklogViewModel
    private let interrupted: Set<String>

    public init(backlog: BacklogViewModel, interrupted: Set<String> = []) {
        self.backlog = backlog
        self.interrupted = interrupted
    }

    public var body: some View {
        List {
            if let condition = backlog.condition {
                Label(condition, systemImage: "exclamationmark.triangle")
                    .font(.footnote)
                    .foregroundStyle(.yellow)
                    .accessibilityIdentifier(BacklogAccessibilityID.condition)
            }
            if let notice = backlog.notice {
                Text(notice)
                    .font(.footnote)
                    .foregroundStyle(.secondary)
                    .accessibilityIdentifier(BacklogAccessibilityID.notice)
            }
            if backlog.entries.isEmpty, backlog.condition == nil {
                // Only when the phone was actually read.  With a condition
                // showing, an empty list means the sessions could not be listed,
                // and "Nothing is waiting" would be a claim rather than a report.
                Text("Nothing is waiting to transfer.")
                    .foregroundStyle(.secondary)
                    .accessibilityIdentifier(BacklogAccessibilityID.empty)
            }
            ForEach(backlog.entries, id: \.sessionID) { entry in
                row(entry)
            }
        }
        .accessibilityIdentifier(BacklogAccessibilityID.list)
        .navigationTitle("Stored on this phone")
        .task { await backlog.refresh(interrupted: interrupted) }
        .refreshable { await backlog.refresh(interrupted: interrupted) }
        .confirmationDialog(
            "Delete this recording?",
            isPresented: Binding(
                get: { backlog.confirming != nil },
                set: { if !$0 { backlog.cancelDelete() } }
            ),
            titleVisibility: .visible,
            presenting: backlog.confirming
        ) { _ in
            Button("Delete", role: .destructive) {
                Task { await backlog.confirmDelete(interrupted: interrupted) }
            }
            Button("Keep", role: .cancel) { backlog.cancelDelete() }
        } message: { pending in
            // The queue's sentence, verbatim.
            Text(pending.consequence)
        }
    }

    @ViewBuilder private func row(_ entry: CatalogEntry) -> some View {
        VStack(alignment: .leading, spacing: 3) {
            Text(entry.sessionID)
                .font(.subheadline.monospaced())
            Text(entry.summaryLine)
                .font(.caption)
                .foregroundStyle(colour(for: entry.standing))
            if entry.endedWithoutClosing {
                // Shown alongside the standing rather than in a list of its own.
                // How a session ended and where it is in the queue are different
                // facts about one session, and two lists would show it twice
                // saying different things.
                Label("Ended without closing", systemImage: "exclamationmark.triangle")
                    .font(.caption2)
                    .foregroundStyle(.yellow)
            }
        }
        .swipeActions(edge: .trailing) {
            if entry.isDeletable {
                Button("Delete", role: .destructive) {
                    Task { await backlog.requestDelete(entry, interrupted: interrupted) }
                }
                .accessibilityIdentifier(BacklogAccessibilityID.delete)
            }
        }
    }

    private func colour(for standing: SessionStanding) -> Color {
        switch standing {
        case .recording: .green
        case .delivered: .secondary
        case .needsDecision: .red
        case let .waiting(_, setAside): setAside ? .yellow : .secondary
        case .uploaded: .secondary
        }
    }
}
