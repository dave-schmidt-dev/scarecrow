import SwiftUI
import ScarecrowShared

extension ScarecrowSpeakerPopover {
    var rosterContent: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            if !viewModel.rosterMembers.contains(where: { $0.id == viewModel.turn.speakerID }) {
                Text(viewModel.turn.speakerName)
                    .scarecrowFont(ScarecrowFont.section)
                    .foregroundStyle(Color.scarecrowTextPrimary)
                    .accessibilityLabel(viewModel.turn.speakerName)
                    .accessibilityIdentifier("scarecrow.speakerPopover.currentSpeaker")
            }
            Text("PARTICIPANTS")
                .scarecrowFont(ScarecrowFont.label)
                .foregroundStyle(Color.scarecrowTextSecondary)
            ForEach(viewModel.rosterMembers) { member in
                let isCurrent = member.id == viewModel.turn.speakerID
                Button {
                    Task { await viewModel.assignTurn(to: member.id) }
                } label: {
                    ScarecrowSpeakerRosterMemberLabel(
                        name: member.name, colorIndex: member.colorIndex, isCurrent: isCurrent)
                }
                .buttonStyle(.plain)
                .help(member.name)
                .accessibilityLabel(member.name)
                .accessibilityValue(isCurrent ? "Selected" : "")
                .accessibilityIdentifier("scarecrow.speakerPopover.member.\(member.id)")
            }
            if let micSpeaker = viewModel.configuredMicSpeaker {
                Text("DEFAULT MIC")
                    .scarecrowFont(ScarecrowFont.label)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                let isCurrent = micSpeaker.id == viewModel.speakerID
                Button {
                    Task { await viewModel.assignTurn(to: micSpeaker.id) }
                } label: {
                    ScarecrowSpeakerRosterMemberLabel(
                        name: viewModel.assignmentDisplayName(for: micSpeaker),
                        colorIndex: micSpeaker.colorIndex,
                        isCurrent: isCurrent)
                }
                .buttonStyle(.plain)
                .disabled(!viewModel.assignableSpeakers.contains(where: { $0.id == micSpeaker.id }))
                .help("Assign this turn to the configured Mic identity")
                .accessibilityLabel(viewModel.assignmentDisplayName(for: micSpeaker))
                .accessibilityValue(isCurrent ? "Selected configured Mic identity" : "Configured Mic identity")
                .accessibilityIdentifier("scarecrow.speakerPopover.assign.\(micSpeaker.id)")
            }
            if !viewModel.turn.id.isEmpty {
                HStack(spacing: ScarecrowDesign.Spacing.s) {
                    TextField("Add person", text: $viewModel.addPersonText)
                        .textFieldStyle(.roundedBorder)
                        .scarecrowFont(ScarecrowFont.body)
                        .disabled(viewModel.isRosterFull)
                        .help(viewModel.isRosterFull ? "Participants are full" : "")
                        .onSubmit { Task { await viewModel.addPerson() } }
                        .accessibilityIdentifier("scarecrow.speakerPopover.addPerson")
                    Button("Add") {
                        Task { await viewModel.addPerson() }
                    }
                    .scarecrowFont(ScarecrowFont.label)
                    .disabled(viewModel.isRosterFull || viewModel.addPersonText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                    .help(viewModel.isRosterFull ? "Participants are full" : "Add this person and assign the line")
                    .accessibilityIdentifier("scarecrow.speakerPopover.addPersonButton")
                }
            }
        }
        // A long name truncates in its row rather than stretching the popover past the screen.
        .frame(maxWidth: ScarecrowSpeakerPopover.rosterMaximumWidth * textScale, alignment: .leading)
    }
}
