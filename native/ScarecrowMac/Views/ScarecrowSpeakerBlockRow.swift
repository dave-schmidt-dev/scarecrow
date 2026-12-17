import SwiftUI
import ScarecrowShared

/// One wrapping paragraph with a leading label; its editor exposes every original turn.
struct ScarecrowSpeakerBlockRow: View {
    let block: ScarecrowSpeakerBlock
    let otherSpeakers: [ScarecrowLiveSpeaker]
    let lastHumanOpID: String?
    let newSpeakerID: String?
    let onSpeakerOp: ScarecrowSpeakerOpHandler?
    var onAddPerson: ScarecrowSpeakerAddPersonHandler? = nil
    var onEditSpeaker: (@MainActor ([ScarecrowSpeakerTurn]) -> Void)? = nil
    var onRemoveLine: (@MainActor (String) -> Void)? = nil
    var isQuickAddEligible: ((ScarecrowSpeakerTurn) -> Bool)? = nil
    var onQuickAdd: (@MainActor (ScarecrowSpeakerTurn) -> Void)? = nil
    @State private var editsPresented = false

    var body: some View {
        if block.turns.count == 1 {
            ScarecrowSpeakerTurnRow(turn: block.first, otherSpeakers: otherSpeakers,
                                   lastHumanOpID: lastHumanOpID, newSpeakerID: newSpeakerID,
                                   onSpeakerOp: onSpeakerOp, onAddPerson: onAddPerson, onEditSpeaker: onEditSpeaker,
                                   onRemoveLine: onRemoveLine,
                                   isQuickAddEligible: isQuickAddEligible, onQuickAdd: onQuickAdd)
        } else {
            paragraph
        }
    }

    private var paragraph: some View {
        ScarecrowTranscriptRowLayout {
            ScarecrowSpeakerHeaderLayout {
                Text(ScarecrowSpeakerTurnRow.elapsedLabel(block.first.elapsed))
                    .scarecrowFont(.caption.monospaced())
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .fixedSize()
                Button { if quickAddsOnClick { onQuickAdd?(block.first) } else { openEditor() } } label: {
                    ScarecrowSpeakerChipLabel(
                        name: block.first.speakerName, color: ScarecrowSpeakerTurnRow.badgeColor(for: block.first))
                }
                .buttonStyle(.plain)
                .help(quickAddsOnClick
                      ? ScarecrowQuickAddParticipant.help(name: block.first.speakerName)
                      : "\(block.first.speakerName). Edit speaker or original turns")
                .accessibilityLabel(block.first.speakerName)
                .accessibilityHint(quickAddsOnClick
                                   ? ScarecrowQuickAddParticipant.help(name: block.first.speakerName) : "")
                .accessibilityIdentifier("scarecrow.capture.speakerChip")
                .popover(isPresented: $editsPresented) {
                    ScrollView {
                        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                            Text("Original turns").scarecrowFont(.headline)
                            ForEach(block.turns) { turn in
                                ScarecrowSpeakerTurnRow(
                                    turn: turn,
                                    otherSpeakers: otherSpeakers.filter { $0.isRoster || $0.id != turn.speakerID },
                                    lastHumanOpID: lastHumanOpID, newSpeakerID: newSpeakerID,
                                    onSpeakerOp: onSpeakerOp, onAddPerson: onAddPerson,
                                    onRemoveLine: onRemoveLine)
                            }
                        }.padding(ScarecrowDesign.Spacing.m)
                    }.frame(width: 520, height: min(CGFloat(block.turns.count) * 85 + 60, 420))
                }
                Text(ScarecrowSpeakerTurnRow.sourceLabel(block.first.source))
                    .scarecrowFont(.caption.monospaced())
                    .foregroundStyle(ScarecrowSpeakerTurnRow.sourceColor(block.first.source))
                    .fixedSize()
            }
            Text(block.text)
                .scarecrowFont(ScarecrowFont.body)
                .foregroundStyle(Color.scarecrowTextPrimary)
                .fixedSize(horizontal: false, vertical: true)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
        .contextMenu {
            if quickAddsOnClick {
                Button { openEditor() } label: { Label("Edit speaker…", systemImage: "pencil") }
            }
        }
        .accessibilityIdentifier("scarecrow.capture.turn.\(block.id)")
    }

    private var quickAddsOnClick: Bool { onQuickAdd != nil && isQuickAddEligible?(block.first) == true }

    /// What a chip click opened before quick add: the editor over every original turn.
    private func openEditor() {
        if let onEditSpeaker { onEditSpeaker(block.turns) } else { editsPresented = true }
    }
}
