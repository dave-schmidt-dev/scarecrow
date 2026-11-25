import SwiftUI
import ScarecrowShared

/// Owns the saved transcript's local assignment controls and roster sheet.
public struct ScarecrowSavedRecordingParticipantsView: View {
    public let detail: ScarecrowSavedRecordingDetail
    @ObservedObject public var phoneResults: ScarecrowPhoneResultsController
    @ObservedObject public var model: ScarecrowiOSViewModel
    @StateObject private var controller: ScarecrowPhoneParticipantsController

    public init(
        detail: ScarecrowSavedRecordingDetail,
        phoneResults: ScarecrowPhoneResultsController,
        model: ScarecrowiOSViewModel,
        controller: ScarecrowPhoneParticipantsController? = nil
    ) {
        self.detail = detail
        self.phoneResults = phoneResults
        self.model = model
        _controller = StateObject(wrappedValue: controller ?? ScarecrowPhoneParticipantsController(detail: detail))
    }

    public var body: some View {
        let localSpeakerNumbers = ScarecrowPhoneResultSpeakerDisplay.localSpeakerNumbers(
            lines: detail.lines,
            labels: phoneResults.snapshots[detail.sessionID]?.content.labels ?? [])
        let labels = phoneResults.snapshots[detail.sessionID]?.content.labels ?? []
        let macCaptions = Dictionary(
            labels.map { label in
                (label.entryID, ScarecrowPhoneResultSpeakerDisplay.caption(
                for: label.speaker,
                localSpeakerNumbers: localSpeakerNumbers))
            },
            uniquingKeysWith: { first, _ in first })
        VStack(alignment: .leading, spacing: 12) {
            ScarecrowPhoneParticipantRosterView(controller: controller)
            if detail.lines.isEmpty {
                Text("No transcript lines yet.")
                    .font(ScarecrowDesign.Typography.body)
                    .foregroundStyle(Color.scarecrowTextSecondary)
            }
            ForEach(detail.lines) { line in
                transcriptLine(line, macCaption: macCaptions[line.id])
            }
            if let playbackError = model.savedLinePlayback.lastError {
                Text(playbackError)
                    .font(.caption)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .accessibilityIdentifier("scarecrow.recording.detail.playbackError")
            }
        }
        .onChange(of: detail) { _, updated in controller.update(detail: updated) }
        .accessibilityIdentifier("scarecrow.recording.phoneReview.\(detail.sessionID)")
    }

    private func transcriptLine(_ line: ScarecrowSavedTranscriptLine, macCaption: String?) -> some View {
        let isPreparing = model.savedLinePlayback.preparingLineID == line.id
        let captions = ScarecrowPhoneParticipantLineCaptions(
            macCaption: macCaption,
            phoneParticipantName: controller.participant(for: line.id)?.name)

        return ScarecrowSessionCard {
            HStack(alignment: .top, spacing: 12) {
                VStack(alignment: .leading, spacing: 4) {
                    Text(line.text)
                        .font(ScarecrowDesign.Typography.body)
                        .foregroundStyle(Color.scarecrowTextPrimary)
                        .frame(maxWidth: .infinity, alignment: .leading)
                    if let primary = captions.primary {
                        Text(primary)
                            .font(.caption)
                            .foregroundStyle(Color.scarecrowTextSecondary)
                            .accessibilityIdentifier("scarecrow.recording.line.speaker.\(line.id)")
                    }
                    if let secondary = captions.secondary {
                        Text(secondary)
                            .font(.caption)
                            .foregroundStyle(Color.scarecrowTextMuted)
                    }
                    if !line.canSeek {
                        Text(line.seekability == .ambiguous ? "Audio alignment unavailable" : "No timed audio")
                            .font(.caption)
                            .foregroundStyle(Color.scarecrowTextMuted)
                    }
                }
                if line.canSeek {
                    ScarecrowPhoneParticipantAssignmentMenu(lineID: line.id, controller: controller)
                    Button {
                        if model.savedLinePlayback.playingLineID == line.id {
                            model.stopSavedLinePlayback()
                        } else {
                            model.playSavedLine(line)
                        }
                    } label: {
                        if isPreparing {
                            ProgressView().controlSize(.small)
                        } else {
                            Image(systemName: model.savedLinePlayback.playingLineID == line.id
                                  ? "stop.fill" : "play.fill")
                        }
                    }
                    .buttonStyle(.borderedProminent)
                    .tint(Color.scarecrowAccent)
                    .disabled(isPreparing)
                    .accessibilityLabel(isPreparing ? "Preparing audio" :
                        model.savedLinePlayback.playingLineID == line.id ? "Stop playback" : "Play transcript line")
                    .accessibilityIdentifier("scarecrow.recording.line.play.\(line.id)")
                }
            }
        }
        .accessibilityIdentifier("scarecrow.recording.line.\(line.id)")
    }
}

/// Roster actions remain available when a recording has no verified transcript yet.
public struct ScarecrowPhoneParticipantRosterView: View {
    @ObservedObject public var controller: ScarecrowPhoneParticipantsController

    public init(controller: ScarecrowPhoneParticipantsController) {
        self.controller = controller
    }

    public var body: some View {
        ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: 10) {
                HStack {
                    VStack(alignment: .leading, spacing: 3) {
                        Text("Participants on this iPhone")
                            .font(ScarecrowDesign.Typography.section)
                            .foregroundStyle(Color.scarecrowTextPrimary)
                        Text("Names and passage assignments stay on this phone.")
                            .font(.caption)
                            .foregroundStyle(Color.scarecrowTextSecondary)
                    }
                    Spacer(minLength: 8)
                    Button(action: controller.beginAdd) {
                        Label("Add", systemImage: "plus")
                    }
                    .buttonStyle(.bordered)
                    .disabled(!controller.canEdit || controller.participants.count >= ScarecrowPhoneParticipantsController.maximumParticipants)
                    .accessibilityIdentifier("scarecrow.phoneParticipants.add")
                }
                if let error = controller.storageError {
                    Text(error)
                        .font(.caption)
                        .foregroundStyle(Color.scarecrowError)
                        .accessibilityIdentifier("scarecrow.phoneParticipants.storageError")
                }
                if let error = controller.saveError {
                    Text(error)
                        .font(.caption)
                        .foregroundStyle(Color.scarecrowError)
                        .accessibilityIdentifier("scarecrow.phoneParticipants.mutationError")
                }
                ForEach(controller.participants) { participant in
                    HStack {
                        Text(participant.name)
                            .font(ScarecrowDesign.Typography.body)
                            .foregroundStyle(Color.scarecrowTextPrimary)
                            .frame(maxWidth: .infinity, alignment: .leading)
                        Button("Edit") { controller.beginRename(participant) }
                            .buttonStyle(.bordered)
                            .disabled(!controller.canEdit)
                            .accessibilityIdentifier("scarecrow.phoneParticipants.edit.\(participant.id)")
                        Button("Remove", role: .destructive) { controller.requestRemoval(participant) }
                            .buttonStyle(.bordered)
                            .disabled(!controller.canEdit)
                            .accessibilityIdentifier("scarecrow.phoneParticipants.remove.\(participant.id)")
                    }
                }
            }
        }
        .sheet(isPresented: $controller.isEditorPresented) {
            participantEditor.interactiveDismissDisabled()
        }
        .confirmationDialog(
            "Remove participant and phone assignments?",
            isPresented: removalConfirmation,
            titleVisibility: .visible
        ) {
            Button("Remove", role: .destructive, action: controller.confirmRemoval)
            Button("Cancel", role: .cancel, action: controller.cancelRemoval)
        } message: {
            Text("The Mac’s speaker results are not changed.")
        }
        .accessibilityIdentifier("scarecrow.phoneParticipants.roster")
    }

    private var removalConfirmation: Binding<Bool> {
        Binding(
            get: { controller.removalParticipantID != nil },
            set: { if !$0 { controller.cancelRemoval() } })
    }

    private var participantEditor: some View {
        NavigationStack {
            Form {
                TextField("Name", text: $controller.editorName)
                    .textInputAutocapitalization(.words)
                    .accessibilityIdentifier("scarecrow.phoneParticipants.name")
                if let saveError = controller.saveError {
                    Text(saveError)
                        .foregroundStyle(Color.scarecrowError)
                        .accessibilityIdentifier("scarecrow.phoneParticipants.saveError")
                }
            }
            .navigationTitle(controller.editingParticipantID == nil ? "Add participant" : "Edit participant")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Cancel", action: controller.requestCloseEditor)
                }
                ToolbarItem(placement: .confirmationAction) {
                    Button("Save") { _ = controller.saveEditor() }
                        .disabled(!controller.canEdit)
                        .accessibilityIdentifier("scarecrow.phoneParticipants.save")
                }
            }
        }
        .presentationDetents([.medium])
        .confirmationDialog(
            "Discard this participant edit?",
            isPresented: $controller.isDiscardConfirmationPresented,
            titleVisibility: .visible
        ) {
            Button("Discard changes", role: .destructive, action: controller.discardEditor)
            Button("Keep editing", role: .cancel) {}
        }
    }
}

public struct ScarecrowPhoneParticipantAssignmentMenu: View {
    public let lineID: String
    @ObservedObject public var controller: ScarecrowPhoneParticipantsController

    public init(lineID: String, controller: ScarecrowPhoneParticipantsController) {
        self.lineID = lineID
        self.controller = controller
    }

    public var body: some View {
        let assigned = controller.participant(for: lineID)
        Menu {
            ForEach(controller.participants) { participant in
                Button {
                    controller.assign(participant.id, to: lineID)
                } label: {
                    if participant.id == assigned?.id {
                        Label(participant.name, systemImage: "checkmark")
                    } else {
                        Text(participant.name)
                    }
                }
            }
            if assigned != nil {
                Button("Clear assignment", role: .destructive) {
                    controller.clearAssignment(for: lineID)
                }
            }
        } label: {
            Image(systemName: "person.crop.circle")
        }
        .accessibilityLabel(assigned.map { "Assigned to \($0.name)" } ?? "Assign participant")
        .accessibilityIdentifier("scarecrow.phoneParticipants.assign.\(lineID)")
        .disabled(!controller.canEdit || !controller.canAssign(lineID: lineID) || controller.participants.isEmpty)
    }
}
