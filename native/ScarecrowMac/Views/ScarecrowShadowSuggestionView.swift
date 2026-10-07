import SwiftUI
import ScarecrowShared

/// One compact read-only marker for a shadow candidate. It never applies,
/// renames or hides anything; the detail popover holds the explanation.
struct ScarecrowShadowSuggestionBadge: View {
    let suggestion: ScarecrowShadowSuggestion
    @State private var showsDetail = false

    var body: some View {
        Button { showsDetail.toggle() } label: {
            HStack(spacing: ScarecrowDesign.Spacing.xs) {
                Image(systemName: "questionmark.circle")
                Text("\(suggestion.headline) — \(ScarecrowShadowSuggestion.notApplied)")
            }
            .font(ScarecrowDesign.Typography.label)
            .foregroundStyle(Color.scarecrowTextSecondary)
            .padding(.horizontal, ScarecrowDesign.Spacing.s)
            .padding(.vertical, ScarecrowDesign.Spacing.xs)
            .overlay(
                RoundedRectangle(cornerRadius: ScarecrowDesign.Metrics.controlCornerRadius, style: .continuous)
                    .strokeBorder(Color.scarecrowBorder))
        }
        .buttonStyle(.plain)
        .popover(isPresented: $showsDetail) {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                Text(suggestion.reasonText)
                    .font(ScarecrowDesign.Typography.body)
                if let score = suggestion.score {
                    Text("Match \(Int((score * 100).rounded()))%")
                        .font(ScarecrowDesign.Typography.caption)
                        .foregroundStyle(Color.scarecrowTextMuted)
                }
                if suggestion.visibilityPinned {
                    Text("Visibility is pinned by your restore.")
                        .font(ScarecrowDesign.Typography.caption)
                        .foregroundStyle(Color.scarecrowTextMuted)
                }
            }
            .padding(ScarecrowDesign.Spacing.m)
            .frame(maxWidth: 280, alignment: .leading)
        }
        .accessibilityLabel("\(suggestion.headline), \(ScarecrowShadowSuggestion.notApplied)")
        .accessibilityIdentifier("scarecrow.shadow.\(suggestion.kind.rawValue)")
    }
}

/// Every candidate for one entry or label, read-only.
struct ScarecrowShadowSuggestionList: View {
    let suggestions: [ScarecrowShadowSuggestion]

    var body: some View {
        if !suggestions.isEmpty {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                ForEach(suggestions) { ScarecrowShadowSuggestionBadge(suggestion: $0) }
            }
        }
    }
}
