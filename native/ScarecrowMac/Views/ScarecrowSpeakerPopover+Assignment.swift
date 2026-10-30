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

extension ScarecrowSpeakerPopoverViewModel {
    /// Recognition candidates keep their uncertainty; roster outsiders state the action.
    public func choiceLabel(
        for suggestion: ScarecrowVoiceSuggestion,
        choice: ScarecrowSpeakerNameChoice
    ) -> String {
        if case let .addParticipant(name) = choice {
            return "\(suggestion.confidenceLabel) \(name) · Add to participants"
        }
        return suggestion.displayLabel
    }
}

extension ScarecrowSpeakerPopoverViewModel {
    /// Apply one saved-name choice only while its read evidence remains current.
    public func chooseSavedName(_ name: String) async {
        guard let binding = currentSuggestionBinding else {
            suggestionErrorText = "Refresh saved voice names before choosing one."
            return
        }
        switch nameChoice(for: name) {
        case let .assign(speakerID):
            guard otherSpeakers.contains(where: { $0.id == speakerID }) else {
                suggestionErrorText = "The speaker list changed. Refresh saved voice names."
                return
            }
            await perform(.assignSavedName(
                binding: binding, speakerID: speakerID, name: nil, createNew: false))
        case let .addParticipant(name):
            await addSuggestedParticipant(named: name, binding: binding)
        case let .createSpeaker(name):
            await perform(.assignSavedName(
                binding: binding, speakerID: nil, name: name, createNew: true))
        case .unavailable:
            return
        }
    }

    private var currentSuggestionBinding: ScarecrowVoiceSuggestionBinding? {
        guard let sessionID = lastSuggestionSessionID, !sessionID.isEmpty,
              boundSessionID == nil || boundSessionID == sessionID,
              let source = lastSuggestionSource,
              Self.normalizedSource(source) == Self.normalizedSource(turn.source),
              let fingerprint = lastLibraryFingerprint,
              suggestionStatus != nil, suggestionStatus != .stale else { return nil }
        return ScarecrowVoiceSuggestionBinding(
            sessionID: sessionID,
            entryID: turn.id,
            source: source,
            clusterKey: lastClusterKey,
            libraryFingerprint: fingerprint)
    }
}

extension ScarecrowSpeakerPopover {
    /// Saved-name evidence and manual choices, shared by both speaker modes.
    @ViewBuilder var voiceNameSection: some View {
        if viewModel.showsVoiceNameChoices {
            Divider()
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                HStack(spacing: ScarecrowDesign.Spacing.s) {
                    Text("SAVED VOICE NAMES")
                        .scarecrowFont(ScarecrowFont.label)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                    Spacer(minLength: ScarecrowDesign.Spacing.s)
                    Button {
                        Task { await viewModel.loadSuggestions(force: true) }
                    } label: {
                        Image(systemName: "arrow.clockwise")
                    }
                    .buttonStyle(.plain)
                    .disabled(viewModel.isSuggestionsLoading)
                    .help("Reload saved voice names")
                    .accessibilityLabel("Refresh saved voice names")
                    .accessibilityIdentifier("scarecrow.speakerPopover.suggestionsRefresh")
                }
                if viewModel.isSuggestionsLoading {
                    ProgressView()
                        .controlSize(.small)
                        .accessibilityIdentifier("scarecrow.speakerPopover.suggestionsLoading")
                }
                if let notice = viewModel.suggestionNotice {
                    Text(notice)
                        .scarecrowFont(.caption)
                        .foregroundStyle(Color.scarecrowTextMuted)
                        .fixedSize(horizontal: false, vertical: true)
                        .accessibilityIdentifier("scarecrow.speakerPopover.suggestionsNotice")
                }
                if !viewModel.visibleSuggestions.isEmpty {
                    Text("MATCHES FOR THIS TURN")
                        .scarecrowFont(.caption)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                    ForEach(viewModel.visibleSuggestions) { suggestion in
                        let choice = viewModel.nameChoice(for: suggestion.name)
                        let choiceLabel = viewModel.choiceLabel(for: suggestion, choice: choice)
                        Button {
                            Task { await viewModel.chooseSavedName(suggestion.name) }
                        } label: {
                            HStack(spacing: ScarecrowDesign.Spacing.s) {
                                Text(choiceLabel)
                                    .scarecrowFont(ScarecrowFont.body)
                                Spacer(minLength: ScarecrowDesign.Spacing.s)
                                Text(suggestion.detailLabel)
                                    .scarecrowFont(.caption.monospaced())
                                    .foregroundStyle(Color.scarecrowTextSecondary)
                            }
                            .contentShape(Rectangle())
                        }
                        .buttonStyle(.plain)
                        .disabled(choice.isUnavailable)
                        .help(viewModel.nameChoiceHelp(for: suggestion.name))
                        .accessibilityLabel("\(choiceLabel), \(suggestion.detailLabel)")
                        .accessibilityHint(viewModel.nameChoiceHelp(for: suggestion.name))
                        .accessibilityIdentifier("scarecrow.speakerPopover.suggestion.\(suggestion.name)")
                    }
                }
                if !viewModel.manualSavedNames.isEmpty {
                    Text("SAVED NAMES (MANUAL CHOICE, NOT A MATCH)")
                        .scarecrowFont(.caption)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                    TextField("Search saved names", text: $viewModel.savedNameQuery)
                        .textFieldStyle(.roundedBorder)
                        .scarecrowFont(ScarecrowFont.body)
                        .accessibilityIdentifier("scarecrow.speakerPopover.savedNameSearch")
                    ScrollView(.vertical) {
                        LazyVStack(spacing: 0) {
                            ForEach(viewModel.filteredSavedNames) { item in
                                let choice = viewModel.nameChoice(for: item.name)
                                let actionLabel: String = {
                                    if case let .addParticipant(name) = choice {
                                        return "Add \(name) to participants"
                                    }
                                    return item.name
                                }()
                                Button {
                                    Task { await viewModel.chooseSavedName(item.name) }
                                } label: {
                                    HStack(spacing: ScarecrowDesign.Spacing.s) {
                                        Text(item.name)
                                            .scarecrowFont(ScarecrowFont.body)
                                        Spacer(minLength: ScarecrowDesign.Spacing.s)
                                        if case .addParticipant = choice {
                                            Text("Add")
                                                .scarecrowFont(.caption)
                                                .foregroundStyle(Color.scarecrowTextSecondary)
                                        }
                                    }
                                    .contentShape(Rectangle())
                                }
                                .buttonStyle(.plain)
                                .disabled(choice.isUnavailable)
                                .help(viewModel.nameChoiceHelp(for: item.name))
                                .accessibilityLabel(actionLabel)
                                .accessibilityHint(
                                    "Saved name; manual choice, not a voice match. "
                                        + viewModel.nameChoiceHelp(for: item.name))
                                .accessibilityIdentifier("scarecrow.speakerPopover.savedName.\(item.name)")
                            }
                        }
                    }
                    .frame(
                        height: min(CGFloat(max(viewModel.filteredSavedNames.count, 1)) * 28 * textScale, 140 * textScale),
                        alignment: .top)
                    .accessibilityIdentifier("scarecrow.speakerPopover.savedNames")
                    if viewModel.filteredSavedNames.isEmpty, !viewModel.savedNameQuery.isEmpty {
                        Text("No saved name matches.")
                            .scarecrowFont(.caption)
                            .foregroundStyle(Color.scarecrowTextMuted)
                    }
                }
            }
            .frame(maxWidth: ScarecrowSpeakerPopover.rosterMaximumWidth * textScale, alignment: .leading)
        }
    }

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
