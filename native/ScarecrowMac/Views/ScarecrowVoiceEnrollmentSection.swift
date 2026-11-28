import SwiftUI
import ScarecrowShared

struct ScarecrowVoiceEnrollmentSection: View {
    @ObservedObject var model: ScarecrowVoiceManagementViewModel
    let person: ScarecrowPerson

    @State private var pendingBinding: BindingRequest?

    private struct BindingRequest: Identifiable {
        let role: ScarecrowEnrollmentEvidenceRole
        let selection: ScarecrowEnrollmentEvidenceSelection
        let personID: String
        let expectedRevision: Int

        var id: String { "\(role.rawValue):\(selection.recordingID):\(selection.entryID):\(personID)" }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            Text("Enroll Voice Excerpt")
                .scarecrowFont(ScarecrowFont.label)
                .foregroundStyle(Color.scarecrowTextPrimary)

            ForEach(ScarecrowEnrollmentEvidenceRole.allCases) { role in
                evidencePicker(role)
            }

            HStack(spacing: ScarecrowDesign.Spacing.s) {
                Button("Preview Enrollment") {
                    Task { await model.requestEnrollmentPreview(personID: person.personID) }
                }
                .buttonStyle(ScarecrowMacActionButtonStyle())
                .disabled(!canPreview || model.isEnrolling)
                .accessibilityIdentifier(ScarecrowVoiceManagementID.enrollmentPreviewButton)

                if let preview = model.enrollmentPreview {
                    Button("Confirm Enrollment") {
                        Task { _ = await model.confirmEnrollment(personID: person.personID) }
                    }
                    .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                    .disabled(!preview.canApply || model.enrollmentTargetPersonID != person.personID || model.isEnrolling)
                    .accessibilityIdentifier(ScarecrowVoiceManagementID.enrollmentConfirmButton)
                }
            }

            if model.isEnrolling {
                HStack(spacing: ScarecrowDesign.Spacing.s) {
                    ProgressView().controlSize(.small)
                    Text(model.enrollmentProgress ?? "Checking selected voice evidence…")
                        .scarecrowFont(.caption)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
                .accessibilityIdentifier("scarecrow.voicemanagement.enrollment.progress")
            }

            if let preview = model.enrollmentPreview {
                previewCard(preview)
            }
        }
        .disabled(model.isEnrolling)
        .confirmationDialog(
            "Link Corrected Speaker Turn",
            isPresented: Binding(
                get: { pendingBinding != nil },
                set: { if !$0 { pendingBinding = nil } }
            )
        ) {
            Button("Link This Turn to Saved Person") {
                guard let request = pendingBinding else { return }
                Task {
                    _ = await model.bindPassage(
                        for: request.role,
                        personID: request.personID,
                        expectedRevision: request.expectedRevision,
                        confirmed: true
                    )
                    pendingBinding = nil
                }
            }
            Button("Cancel", role: .cancel) { pendingBinding = nil }
        } message: {
            if let request = pendingBinding {
                let name = model.availablePeople.first(where: { $0.personID == request.personID })?.preferredName ?? "the selected person"
                let recording = model.recordings.first(where: { $0.recordingID == request.selection.recordingID })?.title ?? "the selected recording"
                Text("Confirm that \(name) spoke in the entire corrected turn from \(recording). This links the whole turn to that saved person and allows it to be selected as voice-reference evidence.")
            }
        }
    }

    private var canPreview: Bool {
        let roles = ScarecrowEnrollmentEvidenceRole.allCases
        guard roles.allSatisfy({ model.selection(for: $0) != nil }) else { return false }
        return Set(roles.compactMap { model.selection(for: $0)?.recordingID }).count == roles.count
    }

    private func evidencePicker(_ role: ScarecrowEnrollmentEvidenceRole) -> some View {
        let selection = model.selection(for: role)
        let recordingID = model.selectedRecordingIDs[role]
        let passages = model.passages(for: recordingID)
        let selectedPassage = model.selectedPassage(for: role)
        return VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            Text(role.title)
                .scarecrowFont(.caption)
                .foregroundStyle(Color.scarecrowTextSecondary)

            ViewThatFits(in: .horizontal) {
                HStack(spacing: ScarecrowDesign.Spacing.s) { recordingPicker(role, recordingID: recordingID); passagePicker(role, selection: selection, passages: passages, recordingID: recordingID) }
                VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) { recordingPicker(role, recordingID: recordingID); passagePicker(role, selection: selection, passages: passages, recordingID: recordingID) }
            }

            if model.loadingPassageRecordings.contains(recordingID ?? "") {
                HStack(spacing: ScarecrowDesign.Spacing.xs) {
                    ProgressView().controlSize(.mini)
                    Text("Loading corrected turns…").scarecrowFont(.caption2).foregroundStyle(Color.scarecrowTextMuted)
                }
            } else if let selectedPassage {
                if let linkedPersonID = selectedPassage.libraryPersonID {
                    let linkedName = model.availablePeople.first(where: { $0.personID == linkedPersonID })?.preferredName ?? "saved person"
                    Text("Linked to \(linkedName)")
                        .scarecrowFont(.caption2)
                        .foregroundStyle(Color.scarecrowSuccess)
                } else if model.availablePeople.isEmpty {
                    Text("No saved people are available to link this turn.")
                        .scarecrowFont(.caption2)
                        .foregroundStyle(Color.scarecrowWarning)
                } else {
                    HStack(spacing: ScarecrowDesign.Spacing.s) {
                        Picker("Saved person", selection: Binding(
                            get: { model.bindingPersonIDs[role] ?? "" },
                            set: { id in if !id.isEmpty { model.setBindingPersonID(id, for: role) } }
                        )) {
                            Text("Choose a saved person").tag("")
                            ForEach(model.availablePeople) { savedPerson in
                                Text(savedPerson.preferredName).tag(savedPerson.personID)
                            }
                        }
                        .accessibilityIdentifier(ScarecrowVoiceManagementID.enrollmentLinkPersonPicker(role))

                        Button("Link Speaker") {
                            guard let selection,
                                  let personID = model.bindingPersonIDs[role],
                                  let passage = model.selectedPassage(for: role) else { return }
                            pendingBinding = BindingRequest(
                                role: role,
                                selection: selection,
                                personID: personID,
                                expectedRevision: passage.expectedRevision
                            )
                        }
                        .buttonStyle(ScarecrowMacActionButtonStyle())
                        .disabled(model.bindingPersonIDs[role] == nil)
                        .accessibilityIdentifier(ScarecrowVoiceManagementID.enrollmentBindButton(role))
                    }
                }
            }
        }
        .padding(ScarecrowDesign.Spacing.xs)
        .background(Color.scarecrowSurface, in: RoundedRectangle(cornerRadius: 4))
    }

    private func recordingPicker(
        _ role: ScarecrowEnrollmentEvidenceRole,
        recordingID: String?
    ) -> some View {
        Picker("Recording", selection: Binding(
            get: { recordingID ?? "" },
            set: { id in
                guard !id.isEmpty else { return }
                Task { await model.selectRecording(for: role, recordingID: id) }
            }
        )) {
            Text("Choose a recording").tag("")
            ForEach(model.recordings) { recording in
                Text(recording.title).tag(recording.recordingID)
            }
        }
        .accessibilityIdentifier(ScarecrowVoiceManagementID.enrollmentRecordingPicker(role))
    }

    private func passagePicker(
        _ role: ScarecrowEnrollmentEvidenceRole,
        selection: ScarecrowEnrollmentEvidenceSelection?,
        passages: [ScarecrowManagedPassage],
        recordingID: String?
    ) -> some View {
        Picker("Corrected turn", selection: Binding(
            get: { selection?.entryID ?? "" },
            set: { id in if !id.isEmpty { model.selectPassage(for: role, entryID: id) } }
        )) {
            Text("Choose a corrected turn").tag("")
            ForEach(passages) { passage in
                Text("\(passage.displayName) (\(passage.label))").tag(passage.entryID)
            }
        }
        .disabled(recordingID == nil || passages.isEmpty || model.loadingPassageRecordings.contains(recordingID ?? ""))
        .accessibilityIdentifier(ScarecrowVoiceManagementID.enrollmentPassagePicker(role))
    }

    private func previewCard(_ preview: ScarecrowManagedEnrollmentPreviewResponse) -> some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            Text(preview.canApply ? "Ready to Add Reference" : "Reference Needs Review")
                .scarecrowFont(.caption)
                .foregroundStyle(preview.canApply ? Color.scarecrowSuccess : Color.scarecrowError)

            if preview.hasScore {
                Text("Selected holdout results")
                    .scarecrowFont(.caption2)
                    .foregroundStyle(Color.scarecrowTextMuted)
                Text("Before: \(Int(preview.before.correct)) correct, \(Int(preview.before.wrong)) wrong, \(Int(preview.before.rejected)) no confident match  →  After: \(Int(preview.after.correct)) correct, \(Int(preview.after.wrong)) wrong, \(Int(preview.after.rejected)) no confident match")
                    .scarecrowFont(.caption2)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .fixedSize(horizontal: false, vertical: true)
                if preview.modelCompatibility == "legacy_checkpoint_unverified" {
                    Text("Older references lack checkpoint provenance, so this comparison is limited to the selected recordings.")
                        .scarecrowFont(.caption2)
                        .foregroundStyle(Color.scarecrowTextMuted)
                        .fixedSize(horizontal: false, vertical: true)
                }
            } else {
                Text("No score was produced because validation stopped before holdout scoring.")
                    .scarecrowFont(.caption2)
                    .foregroundStyle(Color.scarecrowTextSecondary)
            }

            ForEach(preview.conflicts, id: \.self) { conflict in
                Text(ScarecrowEnrollmentCopy.conflict(conflict))
                    .scarecrowFont(.caption2)
                    .foregroundStyle(Color.scarecrowError)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if let reason = preview.reason, !preview.conflicts.contains(reason),
               let text = ScarecrowEnrollmentCopy.reason(reason) {
                Text(text)
                    .scarecrowFont(.caption2)
                    .foregroundStyle(Color.scarecrowWarning)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .padding(ScarecrowDesign.Spacing.s)
        .background(Color.scarecrowSurface, in: RoundedRectangle(cornerRadius: 4))
    }
}
