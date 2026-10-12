import SwiftUI
import ScarecrowShared

/// The speaker name chip shared by turn and block rows. It is one line: a name too long for the
/// room its row gives the header ends in an ellipsis, and the full name stays in the chip's help
/// and accessibility label.
struct ScarecrowSpeakerChipLabel: View {
    let name: String
    let color: Color

    var body: some View {
        Text(name)
            .scarecrowFont(.caption.weight(.medium))
            .foregroundStyle(color)
            .lineLimit(1)
            .truncationMode(.tail)
            .padding(.horizontal, 6)
            .padding(.vertical, 2)
            .background(color.opacity(0.12), in: RoundedRectangle(cornerRadius: 4))
    }
}

/// A transcript row's header: time, speaker chip and source tag on one text baseline.
///
/// When the chip's name cannot fit beside the other two in the width given, the chip drops to a
/// second line and gets the whole width, so a name that fits the row is never cut. Only a name
/// longer than the row itself ends in an ellipsis.
struct ScarecrowSpeakerHeaderLayout: Layout {
    private struct Plan {
        var frames: [CGRect]
        var size: CGSize
    }

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        guard subviews.count == 3 else { return .zero }
        return plan(width: proposal.width, subviews: subviews).size
    }

    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) {
        guard subviews.count == 3 else { return }
        let plan = plan(width: bounds.width, subviews: subviews)
        for (subview, frame) in zip(subviews, plan.frames) {
            subview.place(
                at: CGPoint(x: bounds.minX + frame.minX, y: bounds.minY + frame.minY),
                anchor: .topLeading,
                proposal: .init(width: frame.width, height: frame.height))
        }
    }

    private func plan(width: CGFloat?, subviews: Subviews) -> Plan {
        let gap = CGFloat(ScarecrowDesign.Spacing.s)
        let time = subviews[0].sizeThatFits(.unspecified)
        let chip = subviews[1].sizeThatFits(.unspecified)
        let source = subviews[2].sizeThatFits(.unspecified)
        let oneLineWidth = time.width + chip.width + source.width + 2 * gap
        if let width, oneLineWidth > width + 0.5 {
            return twoLines(width: width, time: time, source: source, subviews: subviews, gap: gap)
        }
        let sizes = [time, chip, source]
        let baselines = zip(subviews, sizes).map { firstBaseline($0, $1) }
        let ascent = baselines.max() ?? 0
        let tops = baselines.map { ascent - $0 }
        let lefts = [0, time.width + gap, time.width + gap + chip.width + gap]
        let frames = (0..<3).map { CGRect(x: lefts[$0], y: tops[$0], width: sizes[$0].width, height: sizes[$0].height) }
        let height = frames.map(\.maxY).max() ?? 0
        return Plan(frames: frames, size: CGSize(width: oneLineWidth, height: height))
    }

    /// Time and source share the first line; the chip takes the second and truncates only at the
    /// full width it was given.
    private func twoLines(
        width: CGFloat, time: CGSize, source: CGSize, subviews: Subviews, gap: CGFloat
    ) -> Plan {
        let timeBaseline = firstBaseline(subviews[0], time)
        let sourceBaseline = firstBaseline(subviews[2], source)
        let ascent = max(timeBaseline, sourceBaseline)
        let timeFrame = CGRect(x: 0, y: ascent - timeBaseline, width: time.width, height: time.height)
        let sourceFrame = CGRect(
            x: time.width + gap, y: ascent - sourceBaseline, width: source.width, height: source.height)
        let chip = subviews[1].sizeThatFits(.init(width: width, height: nil))
        let chipFrame = CGRect(
            x: 0, y: max(timeFrame.maxY, sourceFrame.maxY) + CGFloat(ScarecrowDesign.Spacing.xs),
            width: chip.width, height: chip.height)
        let size = CGSize(width: max(sourceFrame.maxX, chipFrame.maxX), height: chipFrame.maxY)
        return Plan(frames: [timeFrame, chipFrame, sourceFrame], size: size)
    }

    private func firstBaseline(_ subview: LayoutSubview, _ size: CGSize) -> CGFloat {
        subview.dimensions(in: .init(size))[.firstTextBaseline]
    }
}
