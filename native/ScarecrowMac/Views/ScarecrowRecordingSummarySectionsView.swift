import SwiftUI
import ScarecrowShared

/// The summary body as rendered `## ` sections; clicking one edits just that section.
/// Moving to another section finishes the open edit first (`pendingInlineTarget`).
/// A whole-body draft recovered after relaunch keeps one editor until it finishes.
struct ScarecrowRecordingSummarySectionsView: View {
    @ObservedObject var detail: ScarecrowRecordingDetailViewModel
    let summary: String

    var body: some View {
        let body = ScarecrowRecordingDetailViewModel.summaryBody(summary)
        if let draft = detail.inlineDraft, draft.kind == "summary", draft.sectionFrame == nil {
            ScarecrowRecordingInlineEditor(detail: detail, kind: "summary", text: body)
        } else {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                ForEach(ScarecrowSummarySections.sections(body)) { section in
                    if let items = detail.richItems(sectionText: section.text) {
                        ScarecrowRichSummarySection(detail: detail, section: section, items: items)
                    } else if section.isEditable {
                        ScarecrowRecordingInlineEditor(detail: detail, kind: "summary", text: section.text,
                                                       section: section.index)
                    } else {
                        ScarecrowSummaryMarkdownView(markdown: section.text)
                    }
                }
            }
        }
    }
}
