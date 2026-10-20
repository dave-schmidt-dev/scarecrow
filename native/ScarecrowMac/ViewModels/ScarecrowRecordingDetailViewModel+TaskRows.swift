import Foundation

/// Task rows over the shared inline transaction: every row change becomes the tasks
/// draft's text through `setInlineText`, so autosave, the seal triggers, Escape and
/// Undo behave as they do for the summary and transcript editors.
extension ScarecrowRecordingDetailViewModel {
    /// Task text as stored, owner prefix included, from the first Action Items section.
    static func taskLines(_ summary: String) -> [String] {
        ScarecrowTaskRows.rows(summary: summary).map(\.task)
    }

    var isEditingTaskRows: Bool { inlineDraft?.kind == "tasks" }

    /// The open draft's rows, or the selected summary's rows at rest.
    var taskRows: [ScarecrowTaskRow] {
        if let draft = inlineDraft, draft.kind == "tasks" { return ScarecrowTaskRows.rows(draftText: draft.text) }
        return ScarecrowTaskRows.rows(summary: document?.summaryText ?? "")
    }

    /// Participants first, then transcript speakers, each name once.
    var taskOwnerNames: [String] {
        let participants = document?.participantMetadata?.participants.map(\.name) ?? []
        var seen = Set<String>()
        return (participants + entries.compactMap(\.speaker))
            .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty && seen.insert($0).inserted }
    }

    func beginTaskRows() {
        beginInline(kind: "tasks", text: ScarecrowTaskRows.draftText(summary: document?.summaryText ?? ""))
    }

    /// Applies one row change, opening the tasks draft first when needed. Returns false
    /// when no tasks draft could open (read-only, or another edit is still finishing).
    @discardableResult
    func editTaskRows(_ change: (inout [ScarecrowTaskRow]) -> Void) -> Bool {
        if !isEditingTaskRows { beginTaskRows() }
        guard isEditingTaskRows, inlineCanType else { return false }
        var rows = taskRows
        change(&rows)
        setInlineText(ScarecrowTaskRows.draftText(Array(rows.prefix(ScarecrowTaskRows.rowLimit))))
        return true
    }
}
