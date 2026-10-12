import SwiftUI
import ScarecrowShared

/// One wrapping paragraph with a leading label; its editor exposes every original turn.
struct ScarecrowSpeakerBlockRow: View {
    let block: ScarecrowSpeakerBlock
    let otherSpeakers: [ScarecrowLiveSpeaker]
    let lastHumanOpID: String?
    let newSpeakerID: String?
    let onSpeakerOp: ScarecrowSpeakerOpHandler?
    var onEditSpeaker: (@MainActor ([ScarecrowSpeakerTurn]) -> Void)? = nil
    @State private var editsPresented = false

    var body: some View {
        if block.turns.count == 1 {
            ScarecrowSpeakerTurnRow(turn: block.first, otherSpeakers: otherSpeakers,
                                   lastHumanOpID: lastHumanOpID, newSpeakerID: newSpeakerID,
                                   onSpeakerOp: onSpeakerOp, onEditSpeaker: onEditSpeaker)
        } else {
            paragraph
        }
    }

    private var paragraph: some View {
        ScarecrowTranscriptRowLayout {
            HStack(alignment: .firstTextBaseline, spacing: ScarecrowDesign.Spacing.s) {
                Text(ScarecrowLiveSummary.formatElapsed(block.first.elapsed ?? 0))
                    .scarecrowFont(.caption.monospaced())
                    .foregroundStyle(Color.scarecrowTextSecondary)
                Button { if let onEditSpeaker { onEditSpeaker(block.turns) } else { editsPresented = true } } label: {
                    Text(block.first.speakerName)
                        .scarecrowFont(.caption.weight(.medium))
                        .foregroundStyle(ScarecrowSpeakerTurnRow.speakerColor(block.first.speakerID ?? block.first.speakerName))
                        .padding(.horizontal, 6).padding(.vertical, 2)
                        .background(ScarecrowSpeakerTurnRow.speakerColor(block.first.speakerID ?? block.first.speakerName).opacity(0.12), in: RoundedRectangle(cornerRadius: 4))
                }
                .buttonStyle(.plain)
                .fixedSize(horizontal: true, vertical: false)
                .help("Edit speaker or original turns")
                .accessibilityLabel(block.first.speakerName)
                .accessibilityIdentifier("scarecrow.capture.speakerChip")
                .popover(isPresented: $editsPresented) {
                    ScrollView {
                        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                            Text("Original turns").scarecrowFont(.headline)
                            ForEach(block.turns) { turn in
                                ScarecrowSpeakerTurnRow(
                                    turn: turn,
                                    otherSpeakers: otherSpeakers.filter { $0.id != turn.speakerID },
                                    lastHumanOpID: lastHumanOpID, newSpeakerID: newSpeakerID,
                                    onSpeakerOp: onSpeakerOp)
                            }
                        }.padding(ScarecrowDesign.Spacing.m)
                    }.frame(width: 520, height: min(CGFloat(block.turns.count) * 85 + 60, 420))
                }
                Text(ScarecrowSpeakerTurnRow.sourceLabel(block.first.source))
                    .scarecrowFont(.caption.monospaced())
                    .foregroundStyle(ScarecrowSpeakerTurnRow.sourceColor(block.first.source))
            }
            Text(block.text)
                .scarecrowFont(ScarecrowFont.body)
                .foregroundStyle(Color.scarecrowTextPrimary)
                .fixedSize(horizontal: false, vertical: true)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
        .accessibilityIdentifier("scarecrow.capture.turn.\(block.id)")
    }
}
