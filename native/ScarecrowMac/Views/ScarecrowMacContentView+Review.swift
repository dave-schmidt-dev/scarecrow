import AppKit
import SwiftUI
import ScarecrowShared

extension ScarecrowMacContentView {
    /// Renders a single line of markdown inline, falling back to the raw text.
    /// Used where a block renderer would impose paragraph spacing on one line.
    @ViewBuilder
    func inlineMarkdown(_ text: String) -> some View {
        if let attributed = ScarecrowSummaryMarkdown.inlineAttributedString(text) {
            Text(attributed)
        } else {
            Text(text)
        }
    }

    func summaryReviewPage(_ request: ScarecrowBridgeDecisionRequest) -> some View {
        ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                HStack(alignment: .firstTextBaseline) {
                    Text("SUMMARY REVIEW")
                        .scarecrowFont(ScarecrowFont.eyebrow)
                        .foregroundStyle(Color.scarecrowAccent)
                    Spacer()
                    // The summary is markdown, so it is rendered by default and
                    // edited on request: a bare TextEditor showed the owner raw
                    // syntax on the one screen where the prose matters most.
                    Button(isEditingSummary ? "Done" : "Edit") {
                        isEditingSummary.toggle()
                    }
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .accessibilityIdentifier("scarecrow.summary-edit-toggle")
                    .disabled(model.isAwaitingSummaryRevision)
                }
                inlineMarkdown(request.prompt)
                    .scarecrowFont(ScarecrowFont.body)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                if isEditingSummary {
                    TextEditor(text: $model.decisionText)
                        .scarecrowFont(ScarecrowFont.body)
                        .foregroundStyle(Color.scarecrowTextPrimary)
                        .scrollContentBackground(.hidden)
                        .padding(10)
                        .background(Color.scarecrowBackground)
                        .clipShape(RoundedRectangle(cornerRadius: 8))
                        .overlay(RoundedRectangle(cornerRadius: 8).stroke(
                            Color.scarecrowBorder, lineWidth: 1))
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                        .accessibilityIdentifier("scarecrow.summary-editor")
                        .disabled(model.isAwaitingSummaryRevision)
                } else {
                    ScrollView {
                        // Renders the live editable body, so an edit made in the
                        // editor round-trips straight into the preview.
                        ScarecrowSummaryMarkdownView(markdown: model.decisionText)
                            .padding(10)
                    }
                    .background(Color.scarecrowBackground)
                    .clipShape(RoundedRectangle(cornerRadius: 8))
                    .overlay(RoundedRectangle(cornerRadius: 8).stroke(
                        Color.scarecrowBorder, lineWidth: 1))
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                    .accessibilityIdentifier("scarecrow.summary-preview")
                }
                Text("Revision instructions")
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                TextEditor(text: $model.summaryRevisionInstructions)
                    .scarecrowFont(ScarecrowFont.body)
                    .foregroundStyle(Color.scarecrowTextPrimary)
                    .scrollContentBackground(.hidden)
                    .padding(8)
                    .background(Color.scarecrowBackground)
                    .clipShape(RoundedRectangle(cornerRadius: 8))
                    .overlay(RoundedRectangle(cornerRadius: 8).stroke(
                        Color.scarecrowBorder, lineWidth: 1))
                    .frame(minHeight: 64, maxHeight: 96)
                    .accessibilityIdentifier("scarecrow.summary-revision.instructions")
                    .disabled(model.isAwaitingSummaryRevision)
                if model.isAwaitingSummaryRevision {
                    ProgressView("Generating revised summary…")
                        .accessibilityIdentifier("scarecrow.summary-revision.progress")
                }
                HStack {
                    Button("Send for Revision") { model.sendSummaryForRevision() }
                        .buttonStyle(ScarecrowMacActionButtonStyle())
                    Spacer()
                    Button("Accept") { model.acceptSummary() }
                        .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                }
                .disabled(model.isAwaitingSummaryRevision)
            }
        }
        .accessibilityIdentifier("scarecrow.summary-review")
        // Every summary review opens rendered, never in whatever mode the
        // previous review was left in.
        .onAppear { isEditingSummary = false }
    }

    func decisionCard(_ request: ScarecrowBridgeDecisionRequest) -> some View {
        ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                Text("\(request.kind.uppercased()) DECISION").scarecrowFont(ScarecrowFont.eyebrow).foregroundStyle(Color.scarecrowAccent)
                inlineMarkdown(request.prompt).foregroundStyle(Color.scarecrowTextPrimary)
                if request.kind.caseInsensitiveCompare("task") == .orderedSame {
                    if let tasks = request.tasks, !tasks.isEmpty {
                        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                            ForEach(Array(tasks.enumerated()), id: \.offset) { _, task in
                                HStack(alignment: .firstTextBaseline, spacing: ScarecrowDesign.Spacing.s) {
                                    Text("•").foregroundStyle(Color.scarecrowTextSecondary)
                                    inlineMarkdown(task)
                                }
                            }
                        }
                    } else {
                        Text("No task candidates were provided.")
                            .foregroundStyle(Color.scarecrowTextSecondary)
                    }
                    Text("Corrections for the tasks")
                        .scarecrowFont(.caption)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                    Text("Describe what to change; the model will revise the list.")
                        .scarecrowFont(.caption)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                    TextEditor(text: $model.decisionText)
                        .frame(minHeight: 72, maxHeight: 120)
                        .overlay(RoundedRectangle(cornerRadius: 6).stroke(Color.scarecrowTextSecondary.opacity(0.3)))
                    HStack {
                        Button("Accept") { model.acceptTasks() }
                        Button("Apply Corrections") { model.replaceTasks() }
                    }.buttonStyle(ScarecrowMacActionButtonStyle())
                } else if request.kind.caseInsensitiveCompare("speaker") == .orderedSame {
                    if let suggestion = request.suggestion {
                        HStack {
                            Text(suggestion.displayLabel)
                                .scarecrowFont(.caption)
                                .foregroundStyle(Color.scarecrowTextSecondary)
                                .accessibilityIdentifier("scarecrow.speaker.suggestion")
                            Spacer()
                            Button("Accept Suggestion") {
                                model.acceptSpeakerSuggestion()
                            }
                            .buttonStyle(ScarecrowMacActionButtonStyle())
                            .accessibilityIdentifier("scarecrow.speaker.accept-suggestion")
                        }
                    }
                    TextField("Speaker name", text: $model.decisionText)
                        .textFieldStyle(.roundedBorder)
                        .accessibilityIdentifier("scarecrow.speaker.name")
                    HStack {
                        Button("Accept") { model.resolveDecision(accepted: true) }
                        Button("Skip") { model.resolveDecision(accepted: false) }
                    }.buttonStyle(ScarecrowMacActionButtonStyle())
                } else {
                    TextField("Decision", text: $model.decisionText).textFieldStyle(.roundedBorder)
                    HStack {
                        Button("Accept") { model.resolveDecision(accepted: true) }
                        Button("Reject") { model.resolveDecision(accepted: false) }
                    }.buttonStyle(ScarecrowMacActionButtonStyle())
                }
            }
        }
    }
}
