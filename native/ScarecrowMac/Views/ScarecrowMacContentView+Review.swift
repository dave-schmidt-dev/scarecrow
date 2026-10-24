import AppKit
import SwiftUI
import ScarecrowShared

extension ScarecrowMacContentView {
    /// Read-only completion surface: keep generated prose visible after expiry.
    var expiredReviewPage: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
            ScarecrowReviewTimeoutNotice()
            if let summary = model.reviewTimedOutSummary {
                ScrollView { ScarecrowSummaryMarkdownView(markdown: summary) }
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
    }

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

    /// The one after-Stop review. A new request id is a new round, so the page's own
    /// state (rendered or editing) starts over; the owner's draft lives on the model.
    func summaryReviewPage(_ request: ScarecrowBridgeDecisionRequest) -> some View {
        ScarecrowReviewPage(model: model, request: request)
            .id(request.id)
    }

    func decisionCard(_ request: ScarecrowBridgeDecisionRequest) -> some View {
        ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                Text("\(request.kind.uppercased()) DECISION").scarecrowFont(ScarecrowFont.eyebrow).foregroundStyle(Color.scarecrowAccent)
                inlineMarkdown(request.prompt).foregroundStyle(Color.scarecrowTextPrimary)
                if request.kind.caseInsensitiveCompare("speaker") == .orderedSame {
                    if let evidence = request.speakerEvidence {
                        ScarecrowSpeakerDecisionEvidenceView(evidence: evidence)
                    }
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
                    if let notice = model.pendingDecisionNotice {
                        HStack(alignment: .firstTextBaseline, spacing: ScarecrowDesign.Spacing.s) {
                            Image(systemName: "exclamationmark.triangle.fill")
                                .foregroundStyle(Color.scarecrowWarning)
                            Text(notice)
                                .foregroundStyle(Color.scarecrowTextPrimary)
                                .fixedSize(horizontal: false, vertical: true)
                        }
                        .scarecrowFont(.callout)
                        .accessibilityElement(children: .ignore)
                        .accessibilityLabel(notice)
                        .accessibilityIdentifier("scarecrow.decision.correction-failed")
                    }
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

/// Informational completion feedback, using the same typography and colour on both destinations.
struct ScarecrowReviewTimeoutNotice: View {
    var body: some View {
        Label(ScarecrowLocalRecorderViewModel.reviewTimedOutCopy, systemImage: "clock")
            .scarecrowFont(.caption)
            .foregroundStyle(Color.scarecrowTextSecondary)
            .fixedSize(horizontal: false, vertical: true)
    }
}
