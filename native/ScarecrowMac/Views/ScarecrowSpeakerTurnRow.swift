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
    public var onEditSpeaker: (@MainActor ([ScarecrowSpeakerTurn]) -> Void)?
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
        onSpeakerOp: ScarecrowSpeakerOpHandler? = nil,
        onEditSpeaker: (@MainActor ([ScarecrowSpeakerTurn]) -> Void)? = nil
    ) {
        self.turn = turn
        self.isContinuation = isContinuation
        self.onChipTap = onChipTap
        self.otherSpeakers = otherSpeakers
        self.lastHumanOpID = lastHumanOpID
        self.newSpeakerID = newSpeakerID
        self.onSpeakerOp = onSpeakerOp
        self.onEditSpeaker = onEditSpeaker
    }

    public var body: some View {
        ScarecrowTranscriptRowLayout {
            HStack(alignment: .firstTextBaseline, spacing: ScarecrowDesign.Spacing.s) {
                Text(Self.elapsedLabel(turn.elapsed))
                    .scarecrowFont(.caption.monospaced())
                    .foregroundStyle(Color.scarecrowTextSecondary)

                Button(action: {
                    onChipTap()
                    if let onEditSpeaker { onEditSpeaker([turn]) } else { isPresented = true }
                }) {
                    Text(turn.speakerName)
                        .scarecrowFont(.caption.weight(.medium))
                        .foregroundStyle(Self.speakerColor(turn.speakerID ?? turn.speakerName))
                        .padding(.horizontal, 6)
                        .padding(.vertical, 2)
                        .background(
                            Self.speakerColor(turn.speakerID ?? turn.speakerName).opacity(0.12),
                            in: RoundedRectangle(cornerRadius: 4)
                        )
                }
                .buttonStyle(.plain)
                .fixedSize(horizontal: true, vertical: false)
                .opacity(showsSpeakerLabel ? 1 : 0)
                .accessibilityHidden(!showsSpeakerLabel)
                .accessibilityLabel(turn.speakerName)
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

            }
            Text(turn.displayText)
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

    /// Shared by turn and block rows: `MM:SS`, or `H:MM:SS` past an hour.
    static func elapsedLabel(_ value: Double?) -> String {
        ScarecrowTranscriptBucket.elapsedLabel(value ?? 0)
    }

    static func speakerColor(_ speaker: String) -> Color {
        let palette = Color.scarecrowSpeakerPalette
        let index = speaker.unicodeScalars.reduce(0) { ($0 + Int($1.value)) % palette.count }
        return palette[index]
    }

    static func sourceLabel(_ source: String?) -> String {
        guard let source, !source.isEmpty else { return "MIC" }
        switch ScarecrowTranscriptLane(source: source) {
        case .microphone: return "MIC"
        case .system: return "SYS"
        case .event: return source.uppercased()
        }
    }

    static func sourceColor(_ source: String?) -> Color {
        guard let source, !source.isEmpty else { return Color.scarecrowMicrophone }
        switch ScarecrowTranscriptLane(source: source) {
        case .microphone: return Color.scarecrowMicrophone
        case .system: return Color.scarecrowAccent.opacity(0.7)
        case .event: return Color.scarecrowTextMuted
        }
    }
}

/// Narrow paragraphs get the full reading width; roomy panes keep inline labels.
struct ScarecrowTranscriptRowLayout: Layout {
    static let inlineMinimumWidth: CGFloat = 640
    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        guard subviews.count == 2 else { return .zero }
        let width = proposal.width ?? Self.inlineMinimumWidth
        // Reserve the header's intrinsic width so SwiftUI cannot compress the
        // speaker chip into an ellipsis before the transcript text wraps.
        let header = subviews[0].sizeThatFits(.unspecified)
        let stacked = width < Self.inlineMinimumWidth
        let gap = CGFloat(ScarecrowDesign.Spacing.s)
        let textWidth = stacked ? width : max(0, width - header.width - gap)
        let text = subviews[1].sizeThatFits(.init(width: textWidth, height: nil))
        return .init(width: width, height: stacked ? header.height + gap + text.height : max(header.height, text.height))
    }
    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) {
        guard subviews.count == 2 else { return }
        let header = subviews[0].sizeThatFits(.unspecified)
        let gap = CGFloat(ScarecrowDesign.Spacing.s)
        subviews[0].place(at: bounds.origin, proposal: .init(width: header.width, height: header.height))
        if bounds.width < Self.inlineMinimumWidth {
            subviews[1].place(at: .init(x: bounds.minX, y: bounds.minY + header.height + gap),
                              proposal: .init(width: bounds.width, height: nil))
        } else {
            subviews[1].place(at: .init(x: bounds.minX + header.width + gap, y: bounds.minY),
                              proposal: .init(width: max(0, bounds.width - header.width - gap), height: nil))
        }
    }
}
