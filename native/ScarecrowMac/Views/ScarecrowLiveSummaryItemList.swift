import ScarecrowShared
import SwiftUI

/// A section heading and its stable, time-aware live-summary item rows.
struct ScarecrowLiveSummaryItemList: View {
    let key: String
    let title: String
    let items: [ScarecrowLiveSummaryItem]

    private var groups: [ScarecrowLiveSummaryItemListGroup] {
        Self.groups(for: items)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            Text(title)
                .scarecrowFont(ScarecrowFont.label)
                .foregroundStyle(Color.scarecrowTextPrimary)
                .accessibilityAddTraits(.isHeader)
            ForEach(groups) { group in
                groupView(group)
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityLabel(title)
        .accessibilityIdentifier("scarecrow.liveSummary.section.\(key)")
    }

    /// Groups adjacent, matching attributions; each section gets its own list.
    static func groups(for items: [ScarecrowLiveSummaryItem]) -> [ScarecrowLiveSummaryItemListGroup] {
        let timed = ScarecrowLiveSummary.labelIndexes(items)
        let identities = ScarecrowLiveSummary.itemIdentities(items)
        var groups: [ScarecrowLiveSummaryItemListGroup] = []

        for (index, item) in items.enumerated() {
            let row = ScarecrowLiveSummaryItemListRow(
                id: identities[index], item: item, showsTime: timed.contains(index))
            if let attribution = item.attribution, !row.showsTime,
               let last = groups.last, let previous = last.attribution,
               previous.speakerIDs == attribution.speakerIDs,
               previous.label == attribution.label {
                groups[groups.count - 1].rows.append(row)
            } else {
                groups.append(.init(id: row.id, attribution: item.attribution, rows: [row]))
            }
        }
        return groups
    }

    @ViewBuilder
    private func groupView(_ group: ScarecrowLiveSummaryItemListGroup) -> some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            if let first = group.rows.first, first.showsTime, let seconds = first.item.t {
                Text(ScarecrowLiveSummary.formatElapsed(seconds))
                    .scarecrowFont(ScarecrowFont.caption.monospacedDigit())
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .padding(.top, ScarecrowDesign.Spacing.xs)
                    .accessibilityHidden(true)
            }
            if let attribution = group.attribution {
                Text(attribution.label)
                    .scarecrowFont(ScarecrowFont.label)
                    .foregroundStyle(Color.scarecrowTextPrimary)
                    .accessibilityAddTraits(.isHeader)
            }
            ForEach(group.rows) { row in
                itemRow(row)
            }
        }
    }

    private func itemRow(_ row: ScarecrowLiveSummaryItemListRow) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: ScarecrowDesign.Spacing.s) {
            Text("•")
                .scarecrowFont(ScarecrowFont.body)
                .foregroundStyle(Color.scarecrowTextSecondary)
            Text(row.visibleText)
                .scarecrowFont(ScarecrowFont.body)
                .foregroundStyle(Color.scarecrowTextPrimary)
                .fixedSize(horizontal: false, vertical: true)
        }
        .accessibilityElement(children: .combine)
        .accessibilityLabel(row.accessibilityText)
    }
}

struct ScarecrowLiveSummaryItemListRow: Identifiable, Equatable {
    let id: String
    let item: ScarecrowLiveSummaryItem
    let showsTime: Bool

    var visibleText: String { item.attribution?.body ?? item.text }

    var accessibilityText: String {
        guard showsTime, let seconds = item.t else { return item.text }
        return "\(ScarecrowLiveSummary.spokenElapsed(seconds)) into the recording: \(item.text)"
    }
}

struct ScarecrowLiveSummaryItemListGroup: Identifiable, Equatable {
    let id: String
    let attribution: ScarecrowLiveSummaryAttribution?
    var rows: [ScarecrowLiveSummaryItemListRow]
}
