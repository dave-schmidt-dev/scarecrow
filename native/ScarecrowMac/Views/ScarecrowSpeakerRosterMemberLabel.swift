import SwiftUI
import ScarecrowShared

/// The exact visual label used by each roster Button, also rendered independently for layout checks.
struct ScarecrowSpeakerRosterMemberLabel: View {
    let name: String
    let colorIndex: Int
    let isCurrent: Bool

    var body: some View {
        HStack(spacing: ScarecrowDesign.Spacing.s) {
            Circle()
                .fill(Color.scarecrowSpeakerColor(index: colorIndex))
                .frame(width: 8, height: 8)
            Text(name)
                .scarecrowFont(isCurrent ? ScarecrowFont.body.weight(.semibold) : ScarecrowFont.body)
                .foregroundStyle(Color.scarecrowTextPrimary)
                .lineLimit(1)
                .truncationMode(.tail)
            if isCurrent {
                Image(systemName: "checkmark")
                    .foregroundStyle(Color.scarecrowAccent)
                    .accessibilityIdentifier("scarecrow.speakerPopover.selectedMark")
            }
            Spacer(minLength: ScarecrowDesign.Spacing.m)
        }
        .padding(.horizontal, ScarecrowDesign.Spacing.s)
        .padding(.vertical, ScarecrowDesign.Spacing.xs)
        .background(
            RoundedRectangle(cornerRadius: 6)
                .fill(isCurrent ? Color.scarecrowAccent.opacity(0.15) : Color.clear)
        )
        .contentShape(Rectangle())
    }
}
