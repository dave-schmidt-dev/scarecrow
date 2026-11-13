import SwiftUI

/// Lays Settings cards out in independent columns.
///
/// Each card goes to the column that is currently shortest, in order, so a
/// short card sits directly under the card above it. A grid row instead takes
/// the height of its tallest card and leaves a gap under the shorter ones.
/// Columns are at least `minimumColumnWidth` wide (one column may be narrower
/// when the window is), at most `maximumColumnWidth`, and never more than
/// `maximumColumns`.
struct ScarecrowSettingsColumnsLayout: Layout {
    var minimumColumnWidth: CGFloat
    var maximumColumnWidth: CGFloat
    var maximumColumns: Int
    var spacing: CGFloat

    struct Arrangement: Equatable {
        var columnWidth: CGFloat
        var columnsUsed: Int
        var origins: [CGPoint]
        var height: CGFloat
    }

    func columnCount(for width: CGFloat) -> Int {
        guard width.isFinite else { return maximumColumns }
        let fitting = Int(((width + spacing) / (minimumColumnWidth + spacing)).rounded(.down))
        return max(1, min(maximumColumns, fitting))
    }

    /// Places cards of the given heights; `heights` is called with the column width.
    func arrange(width: CGFloat, count: Int, heights: (CGFloat) -> [CGFloat]) -> Arrangement {
        let columns = columnCount(for: width)
        let available = width.isFinite
            ? (width - spacing * CGFloat(columns - 1)) / CGFloat(columns)
            : maximumColumnWidth
        let columnWidth = max(0, min(maximumColumnWidth, available))
        var bottoms = Array(repeating: CGFloat(0), count: columns)
        var filled = Array(repeating: false, count: columns)
        var origins: [CGPoint] = []
        for height in heights(columnWidth).prefix(count) {
            // `min(by:)` returns the first of equal minimums, so ties fill left to right.
            let column = bottoms.indices.min { bottoms[$0] < bottoms[$1] } ?? 0
            let y = filled[column] ? bottoms[column] + spacing : 0
            origins.append(CGPoint(x: CGFloat(column) * (columnWidth + spacing), y: y))
            guard height > 0 else { continue }
            bottoms[column] = y + height
            filled[column] = true
        }
        let used = max(1, filled.lastIndex(of: true).map { $0 + 1 } ?? 1)
        return Arrangement(columnWidth: columnWidth, columnsUsed: used, origins: origins,
                           height: bottoms.max() ?? 0)
    }

    private func arrangement(width: CGFloat, subviews: Subviews) -> Arrangement {
        arrange(width: width, count: subviews.count) { columnWidth in
            subviews.map { $0.sizeThatFits(ProposedViewSize(width: columnWidth, height: nil)).height }
        }
    }

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        let width = proposal.width ?? .infinity
        let result = arrangement(width: width, subviews: subviews)
        let used = CGFloat(result.columnsUsed)
        return CGSize(width: used * result.columnWidth + spacing * (used - 1), height: result.height)
    }

    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) {
        let result = arrangement(width: bounds.width, subviews: subviews)
        for (subview, origin) in zip(subviews, result.origins) {
            subview.place(
                at: CGPoint(x: bounds.minX + origin.x, y: bounds.minY + origin.y),
                anchor: .topLeading,
                proposal: ProposedViewSize(width: result.columnWidth, height: nil))
        }
    }
}
