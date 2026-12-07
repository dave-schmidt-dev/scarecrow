import AppKit
import ScarecrowShared
import SwiftUI

/// Owner-facing instructions for building an agenda: the accepted list format,
/// the priority markers, the limits and a copyable example.
///
/// Every statement here is pinned to `ScarecrowAgendaMarkdown` by
/// `ScarecrowAgendaFormatHelpTests`, so the help cannot drift from the parser.
struct ScarecrowAgendaFormatHelp: View {
    /// Example list the owner can copy, edit and paste back with "Paste list".
    static let example = """
    # Weekly sync
    - ! Approve the Q1 budget
    - Hiring update (priority)
    - [x] Review last week's actions
    - Vendor contract renewal
    1. Roadmap changes
    """

    /// Shown in the empty pane, where the owner starts building an agenda.
    static let emptyStateCopy =
        "Type one topic per item above, or use the options menu to import a Markdown or text list. "
        + "Start an item with ! to mark it priority."

    static let rules: [String] = [
        "One item per line, starting with -, *, + or a number (1. or 1)).",
        "Start an item with ! or end it with (priority) to mark it priority. "
            + "Priority items trigger the wrap-up warning if they are still open near the end.",
        "- [x] imports an item as already done. - [ ] imports it as open.",
        "Headings and blank lines are ignored. Other lines are skipped and counted.",
        "Up to \(ScarecrowAgendaDocument.maxItems) items, "
            + "\(ScarecrowAgendaMarkdown.maxTextCharacters) characters each. "
            + "Files can be .md, .markdown or .txt, up to \(ScarecrowAgendaMarkdown.maxInputBytes / 1024) KB.",
        "Indented sub-items import as ordinary items. Set the meeting end time with Ends at, not in the file.",
        "Name each topic the way people will say it aloud. Coverage is matched against the transcript.",
    ]

    @State private var didCopy = false

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            Text("Agenda format")
                .scarecrowFont(ScarecrowFont.label)
                .foregroundStyle(Color.scarecrowTextPrimary)
            ForEach(Self.rules, id: \.self) { rule in
                Text(rule)
                    .scarecrowFont(.callout)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
            Text(Self.example)
                .scarecrowFont(.system(.callout, design: .monospaced))
                .foregroundStyle(Color.scarecrowTextPrimary)
                .textSelection(.enabled)
                .padding(ScarecrowDesign.Spacing.s)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(Color.scarecrowBackground, in: RoundedRectangle(cornerRadius: CGFloat(ScarecrowDesign.Metrics.buttonCornerRadius)))
                .accessibilityIdentifier("scarecrow.agenda.formatHelp.example")
            Button(didCopy ? "Copied" : "Copy example") {
                Self.copyExample()
                didCopy = true
            }
            .buttonStyle(ScarecrowMacActionButtonStyle())
            .accessibilityIdentifier("scarecrow.agenda.formatHelp.copy")
        }
        .padding(ScarecrowDesign.Spacing.m)
        .frame(width: 340)
        .accessibilityIdentifier("scarecrow.agenda.formatHelp")
    }

    static func copyExample(to pasteboard: NSPasteboard = .general) {
        pasteboard.clearContents()
        pasteboard.setString(example, forType: .string)
    }
}
