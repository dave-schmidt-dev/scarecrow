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
    public var onAddPerson: ScarecrowSpeakerAddPersonHandler?
    public var onEditSpeaker: (@MainActor ([ScarecrowSpeakerTurn]) -> Void)?
    /// Removes this whole line from the transcript; nil hides the Remove line actions.
    public var onRemoveLine: (@MainActor (String) -> Void)?
    /// True for a recognized speaker who is not a participant yet; the chip then adds them
    /// on one click, and the editor moves to the context menu.
    public var isQuickAddEligible: ((ScarecrowSpeakerTurn) -> Bool)?
    /// Adds the turn's speaker to Participants.
    public var onQuickAdd: (@MainActor (ScarecrowSpeakerTurn) -> Void)?
    /// A continuation line hides its chip and source tag (kept for alignment)
    /// until hovered, so a run of one speaker reads as one block.
    public var isContinuation: Bool

    @State private var isPresented = false
    @State private var isHovering = false
    /// Keyboard focus reveals the same hover-only controls, so Tab reaches them.
    @FocusState private var chipFocused: Bool
    @FocusState private var removeFocused: Bool

    public init(
        turn: ScarecrowSpeakerTurn,
        isContinuation: Bool = false,
        onChipTap: @escaping () -> Void = {},
        otherSpeakers: [ScarecrowLiveSpeaker] = [],
        lastHumanOpID: String? = nil,
        newSpeakerID: String? = nil,
        onSpeakerOp: ScarecrowSpeakerOpHandler? = nil,
        onAddPerson: ScarecrowSpeakerAddPersonHandler? = nil,
        onEditSpeaker: (@MainActor ([ScarecrowSpeakerTurn]) -> Void)? = nil,
        onRemoveLine: (@MainActor (String) -> Void)? = nil,
        isQuickAddEligible: ((ScarecrowSpeakerTurn) -> Bool)? = nil,
        onQuickAdd: (@MainActor (ScarecrowSpeakerTurn) -> Void)? = nil
    ) {
        self.turn = turn
        self.isContinuation = isContinuation
        self.onChipTap = onChipTap
        self.otherSpeakers = otherSpeakers
        self.lastHumanOpID = lastHumanOpID
        self.newSpeakerID = newSpeakerID
        self.onSpeakerOp = onSpeakerOp
        self.onAddPerson = onAddPerson
        self.onEditSpeaker = onEditSpeaker
        self.onRemoveLine = onRemoveLine
        self.isQuickAddEligible = isQuickAddEligible
        self.onQuickAdd = onQuickAdd
    }

    /// The chip adds the person in one click only while that is possible and wired.
    private var quickAddsOnClick: Bool { onQuickAdd != nil && isQuickAddEligible?(turn) == true }

    /// What a chip click opened before quick add: the editor for this turn.
    private func openEditor() {
        onChipTap()
        if let onEditSpeaker { onEditSpeaker([turn]) } else { isPresented = true }
    }

    public var body: some View {
        ScarecrowTranscriptRowLayout {
            ScarecrowSpeakerHeaderLayout {
                Text(Self.elapsedLabel(turn.elapsed))
                    .scarecrowFont(.caption.monospaced())
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .fixedSize()

                Button(action: {
                    if quickAddsOnClick { onQuickAdd?(turn) } else { openEditor() }
                }) {
                    ScarecrowSpeakerChipLabel(name: turn.speakerName, color: Self.badgeColor(for: turn))
                }
                .buttonStyle(.plain)
                .focused($chipFocused)
                .opacity(showsSpeakerLabel ? 1 : 0)
                .help(showsSpeakerLabel ? chipHelp : "")
                .accessibilityHidden(!showsSpeakerLabel)
                .accessibilityLabel(turn.speakerName)
                .accessibilityHint(quickAddsOnClick ? ScarecrowQuickAddParticipant.help(name: turn.speakerName) : "")
                .accessibilityIdentifier("scarecrow.capture.speakerChip")
                .popover(isPresented: $isPresented, arrowEdge: .bottom) {
                    ScarecrowSpeakerPopover(
                        turn: turn,
                        otherSpeakers: otherSpeakers,
                        lastHumanOpID: lastHumanOpID,
                        newSpeakerID: newSpeakerID,
                        onOp: onSpeakerOp,
                        onAddPerson: onAddPerson,
                        onDismiss: {
                            isPresented = false
                        }
                    )
                }

                Text(Self.sourceLabel(turn.source))
                    .scarecrowFont(.caption.monospaced())
                    .foregroundStyle(Self.sourceColor(turn.source))
                    .fixedSize()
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
        .overlay(alignment: .topTrailing) { removeLineButton }
        .contextMenu {
            if quickAddsOnClick {
                Button { openEditor() } label: { Label("Edit speaker…", systemImage: "pencil") }
            }
            if let onRemoveLine {
                Button { onRemoveLine(turn.id) } label: { Label("Remove line", systemImage: "minus.circle") }
                    .disabled(!turn.canRemoveLine)
                    .help(removeLineHelp)
            }
        }
        .accessibilityIdentifier("scarecrow.capture.turn.\(turn.id)")
    }

    private var chipHelp: String {
        quickAddsOnClick ? ScarecrowQuickAddParticipant.help(name: turn.speakerName) : turn.speakerName
    }

    /// Whether the Remove line control is drawn: under the pointer or holding keyboard focus.
    private var showsRemoveLine: Bool { isHovering || removeFocused }

    /// Action beside the line it removes. It stays in the tree while hidden so Tab and
    /// VoiceOver reach it; it only draws, and only takes clicks, once revealed.
    @ViewBuilder private var removeLineButton: some View {
        if let onRemoveLine {
            Button { onRemoveLine(turn.id) } label: {
                // Hidden by color, not opacity: SwiftUI drops a transparent view from
                // the accessibility tree, which is the reach this button exists for.
                Image(systemName: "minus.circle")
                    .foregroundStyle(showsRemoveLine ? Color.scarecrowTextSecondary : Color.clear)
                    .padding(ScarecrowDesign.Spacing.xs)
                    .background(showsRemoveLine ? Color.scarecrowBackground.opacity(0.9) : Color.clear, in: Circle())
            }
            .buttonStyle(.plain)
            .focused($removeFocused)
            .allowsHitTesting(showsRemoveLine)
            .disabled(!turn.canRemoveLine)
            .help(removeLineHelp)
            .accessibilityLabel("Remove line")
            .accessibilityIdentifier("scarecrow.capture.removeLine")
        }
    }

    /// A split part explains how to remove it; a whole line keeps the short action name.
    private var removeLineHelp: String {
        turn.canRemoveLine ? "Remove line" : ScarecrowSpeakerTurn.rejoinToRemoveHelp
    }

    /// Split segments always show their chip: it is the only way to reach Rejoin.
    private var showsSpeakerLabel: Bool {
        !isContinuation || turn.parentEntryID != nil || isHovering || isPresented || chipFocused
    }

    /// Shared by turn and block rows: `MM:SS`, or `H:MM:SS` past an hour.
    static func elapsedLabel(_ value: Double?) -> String {
        ScarecrowTranscriptBucket.elapsedLabel(value ?? 0)
    }

    /// Name-hashed fallback for a speaker the snapshot gave no color index.
    static func speakerColor(_ speaker: String) -> Color {
        Color.scarecrowSpeakerColor(forName: speaker)
    }

    /// The badge ink for a turn: the snapshot's unique index first, then the name hash for an
    /// identified speaker, then neutral for a line nobody has been identified for (no speaker
    /// id, or the placeholder id a trimmed snapshot gives an unassigned line).
    static func badgeColor(for turn: ScarecrowSpeakerTurn) -> Color {
        if let index = turn.colorIndex { return Color.scarecrowSpeakerColor(index: index) }
        guard let speakerID = turn.speakerID, !speakerID.hasPrefix("unidentified:") else {
            return Color.scarecrowSpeakerNeutral
        }
        return speakerColor(speakerID)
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
///
/// The header (time, speaker chip, source) keeps its natural width up to a limit: the whole row
/// when stacked, `inlineHeaderShare` of it when inline. Past that the chip's name truncates, so a
/// long roster name can neither overflow the reading column nor crowd out the transcript text.
struct ScarecrowTranscriptRowLayout: Layout {
    static let inlineMinimumWidth: CGFloat = 640
    static let inlineHeaderShare: CGFloat = 0.6

    private func headerSize(_ header: LayoutSubview, rowWidth: CGFloat) -> CGSize {
        let limit = rowWidth < Self.inlineMinimumWidth ? rowWidth : rowWidth * Self.inlineHeaderShare
        return header.sizeThatFits(.init(width: limit, height: nil))
    }

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        guard subviews.count == 2 else { return .zero }
        let width = proposal.width ?? Self.inlineMinimumWidth
        // Reserve the header's width so SwiftUI cannot compress the speaker chip into an ellipsis
        // before the transcript text wraps, unless the name alone is longer than the header limit.
        let header = headerSize(subviews[0], rowWidth: width)
        let stacked = width < Self.inlineMinimumWidth
        let gap = CGFloat(ScarecrowDesign.Spacing.s)
        let textWidth = stacked ? width : max(0, width - header.width - gap)
        let text = subviews[1].sizeThatFits(.init(width: textWidth, height: nil))
        return .init(width: width, height: stacked ? header.height + gap + text.height : max(header.height, text.height))
    }

    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) {
        guard subviews.count == 2 else { return }
        let header = headerSize(subviews[0], rowWidth: bounds.width)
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
