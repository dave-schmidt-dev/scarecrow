import SwiftUI
import ScarecrowShared

/// Places Settings task buttons in left-to-right rows that wrap at the offered
/// width.
///
/// Every button keeps its intrinsic width unless the row cannot hold it, in
/// which case it is proposed the full available width and its label wraps. Rows
/// are as tall as their tallest button, so large text grows the navigation
/// instead of clipping or overlapping it. This is a flow layout for a compact
/// toolbar, not the retired shortest-column Settings masonry.
struct ScarecrowSettingsSectionFlowLayout: Layout {
    var spacing: CGFloat

    private struct Arrangement {
        var sizes: [CGSize]
        var origins: [CGPoint]
        var width: CGFloat
        var height: CGFloat
    }

    func sizeThatFits(
        proposal: ProposedViewSize,
        subviews: Subviews,
        cache: inout ()
    ) -> CGSize {
        let arrangement = arrange(width: proposal.width, subviews: subviews)
        return CGSize(
            width: proposal.width ?? arrangement.width,
            height: arrangement.height)
    }

    func placeSubviews(
        in bounds: CGRect,
        proposal: ProposedViewSize,
        subviews: Subviews,
        cache: inout ()
    ) {
        let arrangement = arrange(width: bounds.width, subviews: subviews)
        for (index, subview) in subviews.enumerated() {
            guard index < arrangement.origins.count else { break }
            let origin = arrangement.origins[index]
            let size = arrangement.sizes[index]
            subview.place(
                at: CGPoint(x: bounds.minX + origin.x, y: bounds.minY + origin.y),
                anchor: .topLeading,
                proposal: ProposedViewSize(width: size.width, height: size.height))
        }
    }

    private func arrange(width: CGFloat?, subviews: Subviews) -> Arrangement {
        let available = width.map { max(0, $0) } ?? .infinity
        var sizes: [CGSize] = []
        var origins: [CGPoint] = []
        sizes.reserveCapacity(subviews.count)
        origins.reserveCapacity(subviews.count)

        for subview in subviews {
            let ideal = subview.sizeThatFits(.unspecified)
            let itemWidth = available.isFinite
                ? min(max(ideal.width, 1), available)
                : max(ideal.width, 1)
            let measured = subview.sizeThatFits(
                ProposedViewSize(width: itemWidth, height: nil))
            sizes.append(CGSize(
                width: max(1, itemWidth),
                height: max(0, measured.height)))
        }

        var y: CGFloat = 0
        var rowWidth: CGFloat = 0
        var rowHeight: CGFloat = 0
        var x: CGFloat = 0
        var maxRowWidth: CGFloat = 0

        func finishRow() {
            maxRowWidth = max(maxRowWidth, rowWidth)
            y += rowHeight + spacing
            x = 0
            rowWidth = 0
            rowHeight = 0
        }

        for size in sizes {
            let needed = x == 0 ? size.width : x + spacing + size.width
            if x > 0, needed > available + 0.5 {
                finishRow()
            }
            let originX = x
            let originY = y
            origins.append(CGPoint(x: originX, y: originY))
            x = originX + size.width + spacing
            rowWidth = originX + size.width
            rowHeight = max(rowHeight, size.height)
        }
        if rowHeight > 0 {
            maxRowWidth = max(maxRowWidth, rowWidth)
            y += rowHeight
        } else if !sizes.isEmpty {
            y = 0
        }

        return Arrangement(
            sizes: sizes,
            origins: origins,
            width: min(maxRowWidth, available),
            height: max(0, y))
    }
}

/// The persistent Settings task selector.
///
/// It sits outside the content scroll view, so the owner can change tasks from
/// any scroll position. Each button keeps a 44pt hit target and the app's own
/// action treatment; at large text the labels wrap inside the flow rows rather
/// than truncating or moving off-window.
struct ScarecrowSettingsSectionNavigation: View {
    @Binding var selection: ScarecrowSettingsSection
    var microphoneDenied = false
    var vertical = false

    var body: some View {
        let layout = vertical
            ? AnyLayout(VStackLayout(alignment: .leading, spacing: ScarecrowDesign.Spacing.s))
            : AnyLayout(ScarecrowSettingsSectionFlowLayout(spacing: ScarecrowDesign.Spacing.s))
        layout {
            ForEach(ScarecrowSettingsSection.allCases) { section in
                let title = section == .access && microphoneDenied ? "Access · Microphone denied" : section.title
                Button {
                    selection = section
                } label: {
                    HStack(alignment: .firstTextBaseline, spacing: ScarecrowDesign.Spacing.s) {
                        Image(systemName: section.symbolName)
                            .accessibilityHidden(true)
                        Text(title)
                            .multilineTextAlignment(.leading)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    .frame(maxWidth: vertical ? .infinity : nil, alignment: .leading)
                }
                .buttonStyle(ScarecrowMacActionButtonStyle(
                    emphasis: section == selection ? .prominent : .standard))
                .accessibilityLabel(title)
                .accessibilityHint("Shows \(section.title) settings")
                .accessibilityAddTraits(section == selection ? [.isSelected] : [])
                .accessibilityIdentifier(section.navigationIdentifier)
                .help(section.title)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.settings.sections")
    }
}
