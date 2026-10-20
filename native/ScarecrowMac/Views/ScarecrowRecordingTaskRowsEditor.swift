import SwiftUI
import ScarecrowShared

/// Recording detail tasks as rows: done, owner, text, Remove and Add below on each row.
///
/// Rows are the tasks draft (see `ScarecrowTaskRows`), so typing autosaves and the edit
/// finishes on blur, Escape cancels it, and Undo reverts it, as in the other inline
/// editors. A change made with no field focused (done, owner, Remove) finishes at once.
struct ScarecrowRecordingTaskRowsEditor: View {
    @ObservedObject var detail: ScarecrowRecordingDetailViewModel
    @FocusState private var focused: Int?
    /// A row to focus once its field exists (after opening the edit or adding a row).
    @State private var pendingFocus: Int?
    @State private var pickingOwner = false

    var body: some View {
        let rows = detail.taskRows
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            ForEach(rows.indices, id: \.self) { index in row(index, rows[index], count: rows.count) }
            if rows.isEmpty {
                Button("Add task", systemImage: "plus") { insert(at: 0) }
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .accessibilityIdentifier("scarecrow.recording.task.add-first")
            }
        }
        .scrollTargetLayout()
        .disabled(!detail.inlineCanType)
        .onChange(of: focused) { _, value in if value == nil { sealAfterBlur() } }
        .onChange(of: rows.count) { _, _ in applyPendingFocus() }
        .onChange(of: detail.isEditingTaskRows) { _, _ in applyPendingFocus() }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.recording.tasks")
    }

    private func row(_ index: Int, _ row: ScarecrowTaskRow, count: Int) -> some View {
        HStack(alignment: .center, spacing: ScarecrowDesign.Spacing.s) {
            ScarecrowTaskRowIconButton(systemImage: row.done ? "checkmark.circle.fill" : "circle",
                                       help: row.done ? "Mark as not done" : "Mark as done",
                                       label: row.done ? "Done" : "Not done",
                                       identifier: "scarecrow.recording.task.done") {
                change(index) { $0.done.toggle() }
            }
            ScarecrowTaskOwnerChip(
                owner: Binding(get: { value(index).owner.isEmpty ? nil : value(index).owner },
                               set: { owner in change(index) { $0.owner = owner ?? "" } }),
                ownerNames: detail.taskOwnerNames, identifier: "scarecrow.recording.task.owner",
                onPicking: { open in
                    pickingOwner = open
                    if !open { sealAfterBlur() }
                })
            if detail.isEditingTaskRows {
                TextField("Task", text: Binding(get: { value(index).text },
                                                set: { text in change(index) { $0.text = text } }))
                    .textFieldStyle(.roundedBorder)
                    .focused($focused, equals: index)
                    .onSubmit { insert(at: index + 1) }
                    .onExitCommand { Task { await detail.escapeInline() } }
                    .onAppear { applyPendingFocus() }
                    .accessibilityLabel("Task")
                    .accessibilityIdentifier("scarecrow.recording.task.text")
            } else {
                ScarecrowReviewInlineText(markdown: row.text.isEmpty ? "Add task text…" : row.text)
                    .scarecrowFont(ScarecrowFont.body)
                    .foregroundStyle(row.text.isEmpty ? Color.scarecrowTextSecondary : Color.scarecrowTextPrimary)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .contentShape(Rectangle())
                    .onTapGesture { open(focus: index) }
                    .focusable()
                    .onKeyPress(keys: [.space, .return]) { _ in
                        open(focus: index)
                        return .handled
                    }
                    .accessibilityAddTraits(.isButton)
                    .accessibilityAction { open(focus: index) }
                    .accessibilityIdentifier("scarecrow.recording.task.text")
            }
            if let item = detail.verifiedTaskItem(index) { ScarecrowRichSourceMark(detail: detail, item: item) }
            ScarecrowTaskRowIconButton(systemImage: "minus.circle", help: "Remove this task",
                                       label: "Remove task", identifier: "scarecrow.recording.task.remove") {
                remove(index)
            }
            ScarecrowTaskRowIconButton(systemImage: "plus.circle", help: "Add a task below",
                                       label: "Add task below", identifier: "scarecrow.recording.task.add") {
                insert(at: index + 1)
            }
            .disabled(count >= ScarecrowTaskRows.rowLimit)
        }
        .background(detail.verifiedTaskItem(index)?.id == detail.richTranscript.highlightedItem ? Color.scarecrowAccent.opacity(0.12) : Color.clear)
        .id(detail.verifiedTaskItem(index).map { "rich.task."+$0.id } ?? "task.editor.\(index)")
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.recording.task")
    }

    private func value(_ index: Int) -> ScarecrowTaskRow {
        let rows = detail.taskRows
        return rows.indices.contains(index) ? rows[index] : ScarecrowTaskRow()
    }

    /// Edits one row. With no field focused and no picker open, the edit finishes at once.
    private func change(_ index: Int, _ edit: @escaping (inout ScarecrowTaskRow) -> Void) {
        let applied = detail.editTaskRows { rows in
            if rows.indices.contains(index) { edit(&rows[index]) }
        }
        if applied, focused == nil, pendingFocus == nil, !pickingOwner {
            Task { await detail.flushInline(seal: true) }
        }
    }

    private func insert(at index: Int) {
        guard detail.editTaskRows({ $0.insert(ScarecrowTaskRow(), at: min(index, $0.count)) }) else { return }
        pendingFocus = index
        applyPendingFocus()
    }

    private func remove(_ index: Int) {
        let hadFocus = focused != nil
        guard detail.editTaskRows({ if $0.indices.contains(index) { $0.remove(at: index) } }) else { return }
        let remaining = detail.taskRows.count
        if hadFocus, remaining > 0 {
            pendingFocus = min(index, remaining - 1)
            applyPendingFocus()
        } else if !hadFocus {
            Task { await detail.flushInline(seal: true) }
        }
    }

    private func open(focus index: Int) {
        detail.beginTaskRows()
        pendingFocus = index
        applyPendingFocus()
    }

    private func applyPendingFocus() {
        guard let index = pendingFocus, detail.isEditingTaskRows else { return }
        // The field for a new row exists only after this update.
        DispatchQueue.main.async {
            guard pendingFocus == index, detail.taskRows.indices.contains(index) else { return }
            focused = index
            pendingFocus = nil
        }
    }

    /// Focus is briefly nil while it moves between rows or into the owner picker, so the
    /// edit finishes only if nothing in the rows takes focus again.
    private func sealAfterBlur() {
        Task { @MainActor in
            try? await Task.sleep(for: .milliseconds(150))
            guard focused == nil, pendingFocus == nil, !pickingOwner, detail.isEditingTaskRows else { return }
            await detail.flushInline(seal: true)
        }
    }
}
