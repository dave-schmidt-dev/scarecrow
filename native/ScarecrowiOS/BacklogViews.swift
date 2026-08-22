import SwiftUI

public enum BacklogAccessibilityID {
    public static let list = "backlog-list"
    public static let condition = "backlog-condition"
    public static let notice = "backlog-notice"
    public static let delete = "backlog-delete-button"
    public static let empty = "backlog-empty"
    public static let transfer = "backlog-transfer"
    public static let quote = "backlog-quote"
    public static let spent = "backlog-spent"
    public static let orphans = "backlog-orphans"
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
            transferSection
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
            orphanSection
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

    /// What the transfer is doing, what it will cost, and what it has cost.
    ///
    /// Three separate `if let`s and not one composed line: each is absent for
    /// its own reason, and a single string built from whichever happened to be
    /// present would make "not on mobile data" and "on mobile data, cost
    /// unknown" arrive at the reader as the same short sentence.
    @ViewBuilder private var transferSection: some View {
        if backlog.transfer.line != nil || backlog.transfer.quote.sentence != nil
            || backlog.transfer.spentLine != nil {
            Section {
                if let line = backlog.transfer.line {
                    Text(line)
                        .font(.footnote)
                        .accessibilityIdentifier(BacklogAccessibilityID.transfer)
                }
                if let quote = backlog.transfer.quote.sentence {
                    // T13.2. Drawn from `sentence` rather than from the payload,
                    // so the case that carries no number still puts a line here.
                    Label(quote, systemImage: "antenna.radiowaves.left.and.right")
                        .font(.caption)
                        .foregroundStyle(.yellow)
                        .accessibilityIdentifier(BacklogAccessibilityID.quote)
                }
                if let spent = backlog.transfer.spentLine {
                    Text(spent)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .accessibilityIdentifier(BacklogAccessibilityID.spent)
                }
            }
        }
    }

    /// T13.1.  Sessions that are gone from this phone and whose chunks iCloud
    /// may still be holding.
    ///
    /// Its own section, never merged into the list above, because nothing here
    /// is a session on this device: none of it can be played, deleted or
    /// retried by hand, so a swipe-to-delete beside one would be a gesture that
    /// does nothing to the storage the row is about.
    @ViewBuilder private var orphanSection: some View {
        if let first = backlog.orphaned.first {
            Section(first.headline) {
                ForEach(backlog.orphaned) { orphan in
                    VStack(alignment: .leading, spacing: 3) {
                        Text(orphan.sessionID)
                            .font(.subheadline.monospaced())
                        Text(orphan.amountLine)
                            .font(.caption)
                            .foregroundStyle(.secondary)
                        Text(orphan.summaryLine)
                            .font(.caption)
                            .foregroundStyle(orphan.asksTheUser ? .yellow : .secondary)
                    }
                }
            }
            .accessibilityIdentifier(BacklogAccessibilityID.orphans)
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
