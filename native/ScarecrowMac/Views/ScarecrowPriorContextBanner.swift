import SwiftUI
import ScarecrowShared

/// A passive overlay at the top of the live transcript suggesting one earlier recording.
///
/// It is never a popover, sheet or alert: its controls refuse keyboard focus, so typing,
/// Start and Stop are never interrupted, and closing it decides nothing.
struct ScarecrowPriorContextBanner: View {
    @ObservedObject var model: ScarecrowPriorContextModel

    var body: some View {
        if let candidate = model.suggestion {
            HStack(spacing: ScarecrowDesign.Spacing.s) {
                Image(systemName: "link")
                    .foregroundStyle(Color.scarecrowTextMuted)
                    .accessibilityHidden(true)
                VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                    Text("This looks connected to \(Self.describe(candidate))")
                        .scarecrowFont(ScarecrowFont.label)
                        .foregroundStyle(Color.scarecrowTextPrimary)
                        .lineLimit(2)
                        .truncationMode(.middle)
                    if let error = model.errorMessage {
                        Text(error)
                            .scarecrowFont(ScarecrowFont.caption)
                            .foregroundStyle(Color.scarecrowError)
                            .accessibilityIdentifier("scarecrow.priorContext.banner.error")
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .layoutPriority(1)
                Button("Connect") { Task { await model.connect() } }
                    .fixedSize()
                    .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                    .focusable(false)
                    .disabled(model.isDeciding)
                    .accessibilityIdentifier("scarecrow.priorContext.banner.connect")
                Button("Not related") { Task { await model.notRelated() } }
                    .fixedSize()
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .focusable(false)
                    .disabled(model.isDeciding)
                    .accessibilityIdentifier("scarecrow.priorContext.banner.notRelated")
                Button { model.close() } label: { Image(systemName: "xmark") }
                    .buttonStyle(.plain)
                    .focusable(false)
                    .foregroundStyle(Color.scarecrowTextMuted)
                    .help("Hide for this recording")
                    .accessibilityLabel("Hide suggestion")
                    .accessibilityIdentifier("scarecrow.priorContext.banner.close")
            }
            .padding(.horizontal, ScarecrowDesign.Spacing.m)
            .padding(.vertical, ScarecrowDesign.Spacing.s)
            .background(Color.scarecrowSurface, in: RoundedRectangle(cornerRadius: ScarecrowDesign.Metrics.controlCornerRadius))
            .overlay(RoundedRectangle(cornerRadius: ScarecrowDesign.Metrics.controlCornerRadius).strokeBorder(Color.scarecrowBorder))
            .accessibilityElement(children: .contain)
            .accessibilityIdentifier("scarecrow.priorContext.banner")
        }
    }

    /// "Title, date" with a fallback for an untitled recording.
    static func describe(_ candidate: ScarecrowPriorContextCandidate) -> String {
        let title = candidate.title.isEmpty ? "an earlier recording" : candidate.title
        return candidate.date.isEmpty ? title : "\(title), \(candidate.date)"
    }
}
