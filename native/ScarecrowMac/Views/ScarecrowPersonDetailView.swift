import SwiftUI
import ScarecrowShared

public struct ScarecrowPersonDetailView: View {
    @ObservedObject var model: ScarecrowVoiceManagementViewModel
    let person: ScarecrowPerson
    var onDismiss: () -> Void = {}

    public init(
        model: ScarecrowVoiceManagementViewModel,
        person: ScarecrowPerson,
        onDismiss: @escaping () -> Void = {}
    ) {
        self.model = model
        self.person = person
        self.onDismiss = onDismiss
    }

    public var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
            profileBanner
            Divider()
            referencesSection
            Divider()
            enrollmentSection
            Divider()
            destructiveSection
            noticesSection
        }
        .padding(ScarecrowDesign.Spacing.m)
        .frame(minWidth: 420, maxWidth: 640)
        .task {
            await model.selectPerson(personID: person.personID)
        }
        .onDisappear {
            model.stopPlayback()
        }
        .onChange(of: model.selectedPersonID) { _, selectedPersonID in
            if selectedPersonID == nil {
                onDismiss()
            }
        }
        .confirmationDialog(
            "Confirm Operation",
            isPresented: Binding(
                get: { model.pendingPreview != nil },
                set: { if !$0 { model.cancelChangePreview() } }
            )
        ) {
            Button(confirmButtonTitle, role: isDestructivePreview ? .destructive : nil) {
                Task {
                    _ = await model.confirmChange(personID: person.personID)
                }
            }
            .accessibilityIdentifier(ScarecrowVoiceManagementID.confirmDialogApply)

            Button("Cancel", role: .cancel) {
                model.cancelChangePreview()
            }
            .accessibilityIdentifier(ScarecrowVoiceManagementID.confirmDialogCancel)
        } message: {
            if let prev = model.pendingPreview {
                Text(confirmationMessage(for: prev))
            }
        }
    }

    // MARK: - Banner

    private var profileBanner: some View {
        HStack(alignment: .top) {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                HStack(spacing: ScarecrowDesign.Spacing.s) {
                    Text(person.preferredName)
                        .scarecrowFont(ScarecrowFont.section)
                        .foregroundStyle(Color.scarecrowTextPrimary)
                        .accessibilityAddTraits(.isHeader)
                    if model.isBusy {
                        ScarecrowMotifView(motif: .waitCompact, size: 14, isDecorative: true)
                    }
                }
                HStack(spacing: ScarecrowDesign.Spacing.s) {
                    Text(String(format: "%.1fs exact calibrated audio", model.exactSeconds))
                        .scarecrowFont(.caption)
                        .foregroundStyle(Color.scarecrowSuccess)
                    if model.legacyCount > 0 {
                        Text("\(model.legacyCount) legacy (uncalibrated)")
                            .scarecrowFont(.caption)
                            .foregroundStyle(Color.scarecrowWarning)
                    }
                }
                if model.legacyCount > 0 {
                    Text("Legacy references are preserved for history but cannot be used for matching until newly enrolled.")
                        .scarecrowFont(.caption2)
                        .foregroundStyle(Color.scarecrowTextMuted)
                }
            }
            Spacer()
            Button("Close") {
                onDismiss()
            }
            .buttonStyle(ScarecrowMacActionButtonStyle())
        }
    }

    // MARK: - References List

    private var referencesSection: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            HStack {
                Text("Enrolled Voice References")
                    .scarecrowFont(ScarecrowFont.label)
                    .foregroundStyle(Color.scarecrowTextPrimary)
                Spacer()
                if model.undoAvailable {
                    Button("Undo Last Change") {
                        Task { await model.undo(for: person.personID) }
                    }
                    .buttonStyle(.borderless)
                    .accessibilityIdentifier(ScarecrowVoiceManagementID.undoButton)
                }
            }

            if model.references.isEmpty {
                Text("No voice references recorded for this person.")
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowTextMuted)
            } else {
                VStack(spacing: ScarecrowDesign.Spacing.xs) {
                    ForEach(model.references) { ref in
                        referenceRow(ref)
                    }
                }
            }
        }
    }

    private func referenceRow(_ ref: ScarecrowManagedReferenceRow) -> some View {
        HStack(spacing: ScarecrowDesign.Spacing.s) {
            VStack(alignment: .leading, spacing: 0) {
                Text(ref.recordingTitle ?? "Recording Reference")
                    .scarecrowFont(.body)
                    .foregroundStyle(Color.scarecrowTextPrimary)
                HStack(spacing: ScarecrowDesign.Spacing.xs) {
                    Text(ref.sourceKind == "exact" ? "Exact Calibrated" : "Legacy")
                        .scarecrowFont(.caption2)
                        .foregroundStyle(ref.sourceKind == "exact" ? Color.scarecrowSuccess : Color.scarecrowWarning)
                    if let dur = ref.durationSeconds {
                        Text(String(format: "· %.1fs", dur))
                            .scarecrowFont(.caption2)
                            .foregroundStyle(Color.scarecrowTextSecondary)
                    }
                    if let ch = ref.channel {
                        Text("· Ch \(ch)")
                            .scarecrowFont(.caption2)
                            .foregroundStyle(Color.scarecrowTextMuted)
                    }
                }
            }
            Spacer()

            if ref.playable {
                if model.playingReferenceID == ref.referenceID {
                    Button("Stop") {
                        model.stopPlayback()
                    }
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .accessibilityIdentifier(ScarecrowVoiceManagementID.stopRefButton(ref.referenceID))
                } else if model.loadingReferenceID == ref.referenceID {
                    ProgressView()
                        .controlSize(.small)
                        .accessibilityLabel("Loading reference audio")
                } else {
                    Button("Play") {
                        Task { await model.playReference(personID: person.personID, referenceID: ref.referenceID) }
                    }
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .accessibilityIdentifier(ScarecrowVoiceManagementID.playRefButton(ref.referenceID))
                    .disabled(model.isBusy || model.isLoadingReference)
                }
            }

            Button("Remove", role: .destructive) {
                Task {
                    await model.requestChangePreview(
                        personID: person.personID,
                        operation: "remove_reference",
                        referenceID: ref.referenceID
                    )
                }
            }
            .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .destructive))
            .accessibilityIdentifier(ScarecrowVoiceManagementID.removeRefButton(ref.referenceID))
        }
        .padding(ScarecrowDesign.Spacing.xs)
        .background(Color.scarecrowSurface, in: RoundedRectangle(cornerRadius: 4))
        .accessibilityIdentifier(ScarecrowVoiceManagementID.referenceRow(ref.referenceID))
    }

    // MARK: - Enrollment Section

    private var enrollmentSection: some View {
        ScarecrowVoiceEnrollmentSection(model: model, person: person)
    }

    // MARK: - Destructive Profile Actions

    private var destructiveSection: some View {
        HStack(spacing: ScarecrowDesign.Spacing.s) {
            Button("Delete Person Profile…", role: .destructive) {
                Task {
                    await model.requestChangePreview(personID: person.personID, operation: "delete_person")
                }
            }
            .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .destructive))
            .accessibilityIdentifier(ScarecrowVoiceManagementID.deletePersonButton)

            Button("Permanently Forget…", role: .destructive) {
                Task {
                    await model.requestChangePreview(personID: person.personID, operation: "forget")
                }
            }
            .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .destructive))
            .accessibilityIdentifier(ScarecrowVoiceManagementID.forgetButton)
        }
    }

    // MARK: - Notices

    private var noticesSection: some View {
        Group {
            if let notice = model.notice {
                Text(notice)
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowError)
            }
            if let applied = model.lastAppliedNotice {
                Text(applied)
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowSuccess)
            }
            if let reason = model.playerReason {
                Text(reason)
                    .scarecrowFont(.caption2)
                    .foregroundStyle(Color.scarecrowWarning)
            }
        }
    }

    // MARK: - Dialog Details

    private var isDestructivePreview: Bool {
        model.pendingPreview?.operation != "undo"
    }

    private var confirmButtonTitle: String {
        switch model.pendingPreview?.operation {
        case "remove_reference": return "Remove Reference"
        case "delete_person": return "Delete Profile"
        case "forget": return "Permanently Forget"
        case "undo": return "Undo"
        default: return "Confirm"
        }
    }

    private func confirmationMessage(for prev: ScarecrowReferenceChangePreviewResponse) -> String {
        let references = "\(prev.affectedReferences) reference\(prev.affectedReferences == 1 ? "" : "s")"
        let impact = prev.affectedReferences == 1 ? "1 reference is affected." : "\(references) are affected."
        switch prev.operation {
        case "remove_reference":
            return "This will remove the selected reference. \(impact) You can undo this action."
        case "delete_person":
            return "This will remove \(person.preferredName) and \(references). The profile moves to Recoverable Deleted Profiles, where you can restore or permanently forget it."
        case "forget":
            return "This permanently erases \(person.preferredName) and \(references) from the local voice library. This cannot be undone."
        case "undo":
            return "This restores \(references) and the saved identity state."
        default:
            return "Confirm this operation on \(person.preferredName)?"
        }
    }
}
