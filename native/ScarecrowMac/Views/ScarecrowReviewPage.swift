import SwiftUI
import ScarecrowShared

/// The after-Stop review on one page: the rendered summary, its tasks as editable rows,
/// the name fixes already applied, and one Corrections box. Accept saves what the page
/// shows; Apply Corrections asks for a corrected round along with any row or summary edits.
///
/// The draft lives on the model, keyed by request id, so nothing typed here is lost to an
/// acknowledgement, a failure, or a failed correction's re-ask under a new id.
struct ScarecrowReviewPage: View {
    @ObservedObject var model: ScarecrowLocalRecorderViewModel
    let request: ScarecrowBridgeDecisionRequest
    /// Every round opens rendered: the caller's `.id(request.id)` resets this.
    @State private var isEditing = false

    private var isBusy: Bool { model.reviewSubmission != nil }

    private var draft: Binding<ScarecrowReviewDraft> {
        Binding(
            get: {
                if let draft = model.reviewDraft, draft.requestID == request.id { return draft }
                return ScarecrowReviewDraft(request: request)
            },
            set: { model.reviewDraft = $0 })
    }

    /// Roster names offered as one-click owners, in roster order.
    private var ownerNames: [String] {
        var seen = Set<String>()
        return (model.liveSpeakers?.roster ?? []).map(\.name).filter { name in
            !name.trimmingCharacters(in: .whitespaces).isEmpty && seen.insert(name).inserted
        }
    }

    var body: some View {
        ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                titleRow
                ScrollView {
                    VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.l) {
                        summary
                        tasks
                        if !request.substitutions.isEmpty { substitutions }
                    }
                    .padding(10)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .disabled(isBusy)
                }
                .background(Color.scarecrowBackground)
                .clipShape(RoundedRectangle(cornerRadius: 8))
                .overlay(RoundedRectangle(cornerRadius: 8).stroke(Color.scarecrowControlBorder, lineWidth: 1))
                .frame(maxWidth: .infinity, maxHeight: .infinity)
                corrections
                actions
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.summary-review")
    }

    private var titleRow: some View {
        HStack(alignment: .firstTextBaseline) {
            ScarecrowReviewInlineText(markdown: request.prompt)
                .scarecrowFont(ScarecrowFont.section)
                .foregroundStyle(Color.scarecrowTextPrimary)
                .accessibilityAddTraits(.isHeader)
            Spacer()
            // The summary is markdown, so it is rendered by default and edited on
            // request: raw syntax is the wrong default on the page where prose matters.
            Button(isEditing ? "Done" : "Edit") { isEditing.toggle() }
                .buttonStyle(ScarecrowMacActionButtonStyle())
                .help(isEditing ? "Show the summary as it will read" : "Edit the summary and task wording")
                .accessibilityIdentifier("scarecrow.summary-edit-toggle")
                .disabled(isBusy)
        }
    }

    @ViewBuilder
    private var summary: some View {
        if isEditing {
            TextEditor(text: draft.summary)
                .scarecrowFont(ScarecrowFont.body)
                .foregroundStyle(Color.scarecrowTextPrimary)
                .scrollContentBackground(.hidden)
                .padding(8)
                .background(Color.scarecrowSurface)
                .clipShape(RoundedRectangle(cornerRadius: 8))
                .overlay(RoundedRectangle(cornerRadius: 8).stroke(Color.scarecrowControlBorder, lineWidth: 1))
                .frame(minHeight: 240)
                .accessibilityIdentifier("scarecrow.summary-editor")
        } else {
            // Renders the live draft, so an edit round-trips straight into the preview.
            ScarecrowSummaryMarkdownView(markdown: draft.wrappedValue.summary)
                .accessibilityElement(children: .contain)
                .accessibilityIdentifier("scarecrow.summary-preview")
        }
    }

    private var tasks: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            HStack(alignment: .center, spacing: ScarecrowDesign.Spacing.s) {
                Text("Tasks")
                    .scarecrowFont(ScarecrowFont.section)
                    .foregroundStyle(Color.scarecrowTextPrimary)
                    .accessibilityAddTraits(.isHeader)
                Spacer()
                if draft.wrappedValue.hasRowChanges(for: request) {
                    Button("Restore") { model.restoreReviewTasks() }
                        .help("Put back the tasks as proposed")
                        .accessibilityIdentifier("scarecrow.review.restore-tasks")
                }
                Button("No tasks") { model.clearReviewTasks() }
                    .help("Remove every task, so Accept saves none")
                    .disabled(draft.wrappedValue.rows.isEmpty)
                    .accessibilityIdentifier("scarecrow.review.no-tasks")
            }
            .buttonStyle(ScarecrowMacActionButtonStyle())
            if draft.wrappedValue.rows.isEmpty {
                Text("No tasks will be saved.")
                    .scarecrowFont(.callout)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .accessibilityIdentifier("scarecrow.review.tasks-empty")
            } else {
                ForEach(draft.rows) { $row in
                    ScarecrowReviewTaskRow(row: $row, isEditing: isEditing, ownerNames: ownerNames) {
                        model.removeReviewTask(row.id)
                    }
                }
            }
        }
    }

    private var substitutions: some View {
        let fixes = request.substitutions.map { "\($0.from) → \($0.to)" }.joined(separator: ", ")
        return Text("Names corrected: \(fixes)")
            .scarecrowFont(.caption)
            .foregroundStyle(Color.scarecrowTextSecondary)
            .accessibilityIdentifier("scarecrow.review.substitutions")
    }

    private var corrections: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            if request.hasFailedCorrection {
                HStack(alignment: .firstTextBaseline, spacing: ScarecrowDesign.Spacing.s) {
                    Image(systemName: "exclamationmark.triangle.fill")
                        .foregroundStyle(Color.scarecrowWarning)
                    Text(ScarecrowLocalRecorderViewModel.reviewCorrectionFailedCopy)
                        .foregroundStyle(Color.scarecrowTextPrimary)
                        .fixedSize(horizontal: false, vertical: true)
                }
                .scarecrowFont(.callout)
                .accessibilityElement(children: .ignore)
                .accessibilityLabel(ScarecrowLocalRecorderViewModel.reviewCorrectionFailedCopy)
                .accessibilityIdentifier("scarecrow.review.correction-failed")
            }
            Text("Corrections")
                .scarecrowFont(ScarecrowFont.label)
                .foregroundStyle(Color.scarecrowTextSecondary)
            TextEditor(text: draft.corrections)
                .scarecrowFont(ScarecrowFont.body)
                .foregroundStyle(Color.scarecrowTextPrimary)
                .scrollContentBackground(.hidden)
                .padding(8)
                .background(Color.scarecrowBackground)
                .clipShape(RoundedRectangle(cornerRadius: 8))
                .overlay(RoundedRectangle(cornerRadius: 8).stroke(Color.scarecrowControlBorder, lineWidth: 1))
                .frame(minHeight: 64, maxHeight: 96)
                .accessibilityIdentifier("scarecrow.review.corrections")
                .disabled(isBusy)
        }
    }

    private var actions: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            if let submission = model.reviewSubmission {
                ProgressView(submission == .edit ? "Applying corrections…" : "Saving the summary and tasks…")
                    .controlSize(.small)
                    .accessibilityIdentifier("scarecrow.review.progress")
            } else if draft.wrappedValue.hasCorrections {
                Text(ScarecrowLocalRecorderViewModel.reviewUnsentCorrectionsCopy)
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .accessibilityIdentifier("scarecrow.review.unsent-corrections")
            }
            HStack {
                Button("Apply Corrections") { model.applyReviewCorrections() }
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .disabled(!draft.wrappedValue.hasCorrections)
                    .accessibilityIdentifier("scarecrow.review.apply-corrections")
                Spacer()
                Button("Accept") { model.acceptReview() }
                    .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                    .disabled(draft.wrappedValue.hasCorrections)
                    .accessibilityIdentifier("scarecrow.review.accept")
            }
            .disabled(isBusy)
        }
    }
}

/// One line of markdown rendered inline, falling back to the raw text.
struct ScarecrowReviewInlineText: View {
    let markdown: String

    var body: some View {
        if let attributed = ScarecrowSummaryMarkdown.inlineAttributedString(markdown) {
            Text(attributed)
        } else {
            Text(markdown)
        }
    }
}

/// One task: its owner chip, its text (a field while the page edits), and Remove.
struct ScarecrowReviewTaskRow: View {
    @Binding var row: ScarecrowReviewDraft.Row
    let isEditing: Bool
    let ownerNames: [String]
    let onRemove: () -> Void
    @State private var isPickingOwner = false

    var body: some View {
        HStack(alignment: .center, spacing: ScarecrowDesign.Spacing.s) {
            ownerChip
            if isEditing {
                TextField("Task", text: $row.task.text, axis: .vertical)
                    .textFieldStyle(.roundedBorder)
                    .accessibilityIdentifier("scarecrow.review.task-text")
            } else {
                ScarecrowReviewInlineText(markdown: row.task.text)
                    .scarecrowFont(ScarecrowFont.body)
                    .foregroundStyle(Color.scarecrowTextPrimary)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
            Button(action: onRemove) {
                Image(systemName: "minus.circle")
                    .frame(
                        width: ScarecrowDesign.Metrics.minimumHitTarget,
                        height: ScarecrowDesign.Metrics.minimumHitTarget)
                    .contentShape(Rectangle())
            }
            .buttonStyle(.borderless)
            .foregroundStyle(Color.scarecrowTextSecondary)
            .help("Remove this task")
            .accessibilityLabel("Remove task")
            .accessibilityIdentifier("scarecrow.review.remove-task")
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.review.task")
    }

    private var ownerChip: some View {
        Button { isPickingOwner = true } label: {
            Label(row.task.owner ?? "No owner", systemImage: "person")
                .scarecrowFont(.caption)
                .lineLimit(1)
                .padding(.horizontal, ScarecrowDesign.Spacing.s)
                .padding(.vertical, ScarecrowDesign.Spacing.xs)
                .background(Capsule().fill(Color.scarecrowSurface))
                .overlay(Capsule().strokeBorder(Color.scarecrowBorder))
                .contentShape(Capsule())
        }
        .buttonStyle(.plain)
        .foregroundStyle(row.task.owner == nil ? Color.scarecrowTextSecondary : Color.scarecrowTextPrimary)
        .help("Change the owner")
        .accessibilityLabel(row.task.owner.map { "Owner: \($0)" } ?? "No owner")
        .accessibilityIdentifier("scarecrow.review.task-owner")
        .popover(isPresented: $isPickingOwner, arrowEdge: .bottom) { ownerPicker }
    }

    private var ownerPicker: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            TextField("Owner", text: Binding(
                get: { row.task.owner ?? "" },
                set: { row.task.owner = $0.isEmpty ? nil : $0 }))
                .textFieldStyle(.roundedBorder)
                .frame(width: 220)
                .onSubmit { isPickingOwner = false }
            ForEach(ownerNames, id: \.self) { name in
                Button(name) { pick(name) }
                    .buttonStyle(.borderless)
            }
            Divider()
            Button("No owner") { pick(nil) }
                .buttonStyle(.borderless)
        }
        .padding(ScarecrowDesign.Spacing.m)
    }

    private func pick(_ owner: String?) {
        row.task.owner = owner
        isPickingOwner = false
    }
}
