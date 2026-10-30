import SwiftUI
import ScarecrowShared

extension ScarecrowSpeakerPopoverViewModel {
    /// Only the explicitly configured Mic source identity; generic source defaults stay hidden.
    var configuredMicSpeaker: ScarecrowLiveSpeaker? {
        otherSpeakers.first { $0.id == "ls:mic" && $0.isConfigured }
    }

    /// A concrete turn can be corrected to a voice or configured source identity.
    public var assignableSpeakers: [ScarecrowLiveSpeaker] {
        guard !turn.id.isEmpty else { return [] }
        if isRosterMode {
            let members = rosterMembers.filter { $0.id != speakerID }
            guard let configuredMicSpeaker, configuredMicSpeaker.id != speakerID else { return members }
            return members + [configuredMicSpeaker]
        }
        return otherSpeakers.filter {
            $0.id != speakerID
                && (Self.isNumberedVoice($0.id) || ($0.id == "ls:mic" && $0.isConfigured))
        }
    }

    /// Disambiguate same-named identities without treating the name as identity.
    func assignmentDisplayName(for speaker: ScarecrowLiveSpeaker) -> String {
        let identity = ScarecrowParticipantRows.identity(speaker.name)
        let matches = otherSpeakers.filter {
            ScarecrowParticipantRows.identity($0.name) == identity
        }.count
        let currentIsListed = otherSpeakers.contains { $0.id == speakerID }
        let filteredCurrentMatches = !currentIsListed
            && ScarecrowParticipantRows.identity(turn.speakerName) == identity
        guard matches + (filteredCurrentMatches ? 1 : 0) > 1 else {
            return speaker.name
        }
        if speaker.isConfigured, speaker.id == "ls:mic" {
            return "\(speaker.name) · Mic"
        }
        guard speaker.id.hasPrefix("ls:"), let number = Int(speaker.id.dropFirst(3)) else {
            return speaker.name
        }
        return "\(speaker.name) · Voice \(number)"
    }
}

extension ScarecrowSpeakerPopover {
    /// Direct, per-turn choices stay in the popover while a long voice list can scroll.
    var assignmentSection: some View {
        let speakers = viewModel.assignableSpeakers
        let rowHeight = 36 * textScale
        return VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            Text("ASSIGN THIS TURN")
                .scarecrowFont(ScarecrowFont.label)
                .foregroundStyle(Color.scarecrowTextSecondary)

            ScrollView(.vertical) {
                LazyVStack(spacing: 0) {
                    ForEach(speakers) { speaker in
                        let choiceName = viewModel.assignmentDisplayName(for: speaker)
                        Button {
                            Task { await viewModel.assignTurn(to: speaker.id) }
                        } label: {
                            ScarecrowSpeakerRosterMemberLabel(
                                name: speaker.isProvisional ? "\(choiceName) (pending)" : choiceName,
                                colorIndex: speaker.colorIndex,
                                isCurrent: false)
                        }
                        .buttonStyle(.plain)
                        .help("Assign this turn to \(choiceName)")
                        .accessibilityLabel(choiceName)
                        .accessibilityValue(speaker.isProvisional ? "Pending candidate" : "")
                        .accessibilityHint("Assign this turn to this voice only")
                        .accessibilityIdentifier("scarecrow.speakerPopover.assign.\(speaker.id)")
                    }
                }
            }
            .frame(height: min(CGFloat(speakers.count) * rowHeight, 156 * textScale), alignment: .top)
            .accessibilityIdentifier("scarecrow.speakerPopover.assignments")
        }
        .frame(maxWidth: ScarecrowSpeakerPopover.rosterMaximumWidth * textScale, alignment: .leading)
    }
}
