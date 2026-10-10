import AppKit
import SwiftUI
import ScarecrowShared

/// Renders a single speaker turn row in Capture's live transcript.
public struct ScarecrowSpeakerTurnRow: View {
    public let turn: ScarecrowSpeakerTurn
    public var onChipTap: () -> Void
    public var otherSpeakers: [ScarecrowLiveSpeaker]
    public var lastHumanOpID: String?
    public var newSpeakerID: String?
    public var onSpeakerOp: ScarecrowSpeakerOpHandler?
    /// A continuation line hides its chip and source tag (kept for alignment)
    /// until hovered, so a run of one speaker reads as one block.
    public var isContinuation: Bool

    @State private var isPresented = false
    @State private var isHovering = false

    public init(
        turn: ScarecrowSpeakerTurn,
        isContinuation: Bool = false,
        onChipTap: @escaping () -> Void = {},
        otherSpeakers: [ScarecrowLiveSpeaker] = [],
        lastHumanOpID: String? = nil,
        newSpeakerID: String? = nil,
        onSpeakerOp: ScarecrowSpeakerOpHandler? = nil
    ) {
        self.turn = turn
        self.isContinuation = isContinuation
        self.onChipTap = onChipTap
        self.otherSpeakers = otherSpeakers
        self.lastHumanOpID = lastHumanOpID
        self.newSpeakerID = newSpeakerID
        self.onSpeakerOp = onSpeakerOp
    }

    public var body: some View {
        HStack(alignment: .firstTextBaseline, spacing: ScarecrowDesign.Spacing.s) {
            Text(Self.formatElapsed(turn.elapsed))
                .scarecrowFont(.caption.monospaced())
                .foregroundStyle(Color.scarecrowTextSecondary)

            Button(action: {
                onChipTap()
                isPresented = true
            }) {
                Text(turn.speakerName)
                    .scarecrowFont(.caption.weight(.medium))
                    .foregroundStyle(Self.speakerColor(turn.speakerName))
                    .padding(.horizontal, 6)
                    .padding(.vertical, 2)
                    .background(
                        Self.speakerColor(turn.speakerName).opacity(0.12),
                        in: RoundedRectangle(cornerRadius: 4)
                    )
            }
            .buttonStyle(.plain)
            .opacity(showsSpeakerLabel ? 1 : 0)
            .accessibilityHidden(!showsSpeakerLabel)
            .accessibilityIdentifier("scarecrow.capture.speakerChip")
            .popover(isPresented: $isPresented, arrowEdge: .bottom) {
                ScarecrowSpeakerPopover(
                    turn: turn,
                    otherSpeakers: otherSpeakers,
                    lastHumanOpID: lastHumanOpID,
                    newSpeakerID: newSpeakerID,
                    onOp: onSpeakerOp,
                    onDismiss: {
                        isPresented = false
                    }
                )
            }

            Text(Self.sourceLabel(turn.source))
                .scarecrowFont(.caption.monospaced())
                .foregroundStyle(Self.sourceColor(turn.source))
                .opacity(showsSpeakerLabel ? 1 : 0)
                .accessibilityHidden(!showsSpeakerLabel)

            Text(turn.text)
                .scarecrowFont(ScarecrowFont.body)
                .foregroundStyle(Color.scarecrowTextPrimary)
                .multilineTextAlignment(.leading)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
        .contentShape(Rectangle())
        .onHover { isHovering = $0 }
        .accessibilityIdentifier("scarecrow.capture.turn.\(turn.id)")
    }

    /// Split segments always show their chip: it is the only way to reach Rejoin.
    private var showsSpeakerLabel: Bool {
        !isContinuation || turn.parentEntryID != nil || isHovering || isPresented
    }

    private static func formatElapsed(_ value: Double?) -> String {
        let seconds = max(0, Int(value ?? 0.0))
        return String(format: "%02d:%02d", seconds / 60, seconds % 60)
    }

    private static func speakerColor(_ speaker: String) -> Color {
        let palette = [
            Color(red: 0.56, green: 0.73, blue: 0.59),
            Color(red: 0.82, green: 0.55, blue: 0.52),
            Color(red: 0.71, green: 0.61, blue: 0.80)
        ]
        let index = speaker.unicodeScalars.reduce(0) { ($0 + Int($1.value)) % palette.count }
        return palette[index]
    }

    private static func sourceLabel(_ source: String?) -> String {
        guard let source, !source.isEmpty else { return "MIC" }
        switch ScarecrowTranscriptLane(source: source) {
        case .microphone: return "MIC"
        case .system: return "SYS"
        case .event: return source.uppercased()
        }
    }

    private static func sourceColor(_ source: String?) -> Color {
        guard let source, !source.isEmpty else { return Color(red: 0.48, green: 0.65, blue: 0.79) }
        switch ScarecrowTranscriptLane(source: source) {
        case .microphone: return Color(red: 0.48, green: 0.65, blue: 0.79)
        case .system: return Color.scarecrowAccent.opacity(0.7)
        case .event: return Color.scarecrowTextMuted
        }
    }
}
