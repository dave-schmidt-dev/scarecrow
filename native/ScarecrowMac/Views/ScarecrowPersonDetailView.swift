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
        ScrollView {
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
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(ScarecrowDesign.Spacing.m)
        }
        .frame(minWidth: 320, idealWidth: 520, maxWidth: .infinity, minHeight: 360, maxHeight: .infinity)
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
            "\(confirmButtonTitle) for \(person.preferredName)?",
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
                Text(referenceSummary)
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .fixedSize(horizontal: false, vertical: true)
                if model.legacyCount > 0 {
                    Text("\(model.legacyCount) older reference\(model.legacyCount == 1 ? "" : "s") kept for history. They are not used for matching.")
                        .scarecrowFont(.caption2)
                        .foregroundStyle(Color.scarecrowWarning)
                        .fixedSize(horizontal: false, vertical: true)
                }
            }
            Spacer()
            Button("Close") {
                onDismiss()
            }
            .buttonStyle(ScarecrowMacActionButtonStyle())
        }
    }

    private var referenceSummary: String {
        if model.isBusy && model.references.isEmpty {
            return "Loading saved voice references…"
        }
        if model.references.isEmpty {
            return "No saved voice references yet."
        }
        let verified = model.references.filter(\.isVerified).count
        let seconds = String(format: "%.1f", model.exactSeconds)
        if verified == 0 {
            return "No verified references yet."
        }
        return "\(verified) verified reference\(verified == 1 ? "" : "s") · \(seconds) s of verified reference audio"
    }

    // MARK: - References List

    private var referencesSection: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            HStack {
                Text("Saved Voice References")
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
                Text("Link a speaking turn below, then use it to add a voice reference.")
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowTextMuted)
                    .fixedSize(horizontal: false, vertical: true)
            } else {
                VStack(spacing: ScarecrowDesign.Spacing.xs) {
                    ForEach(model.references.filter(\.isVerified)) { ref in
                        referenceRow(ref)
                    }
                    let older = model.references.filter { !$0.isVerified }
                    if !older.isEmpty {
                        DisclosureGroup("Older references (\(older.count))") {
                            ForEach(older) { ref in referenceRow(ref) }
                        }
                        .accessibilityIdentifier("scarecrow.voicemanagement.references.older")
                    }
                }
            }
        }
    }

    private func referenceRow(_ ref: ScarecrowManagedReferenceRow) -> some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            ViewThatFits(in: .horizontal) {
                HStack(spacing: ScarecrowDesign.Spacing.s) {
                    referenceLabel(ref)
                    Spacer()
                    referenceActions(ref)
                }
                VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                    referenceLabel(ref)
                    referenceActions(ref)
                }
            }
            referenceDetails(ref)
        }
        .padding(ScarecrowDesign.Spacing.xs)
        .background(Color.scarecrowSurface, in: RoundedRectangle(cornerRadius: 4))
        .accessibilityIdentifier(ScarecrowVoiceManagementID.referenceRow(ref.referenceID))
    }

    private func referenceLabel(_ ref: ScarecrowManagedReferenceRow) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            Text(ref.isVerified ? "Verified voice sample" : "Older voice sample")
                .scarecrowFont(.body)
                .foregroundStyle(ref.isVerified ? Color.scarecrowTextPrimary : Color.scarecrowTextSecondary)
            HStack(spacing: ScarecrowDesign.Spacing.xs) {
                Text(ref.recordingLabel)
                if let timestamp = ref.timestampLabel {
                    Text("· \(timestamp)")
                }
                if let duration = ref.durationSeconds ?? ref.legacySeconds {
                    Text(String(format: "· %.1f s", duration))
                }
            }
            .scarecrowFont(.caption2)
            .foregroundStyle(Color.scarecrowTextMuted)
        }
    }

    @ViewBuilder
    private func referenceActions(_ ref: ScarecrowManagedReferenceRow) -> some View {
        HStack(spacing: ScarecrowDesign.Spacing.s) {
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
    }

    private func referenceDetails(_ ref: ScarecrowManagedReferenceRow) -> some View {
        DisclosureGroup {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                Text(referenceDetailSummary(ref))
                if let source = ref.sourceLabel {
                    Text("Source: \(source)")
                }
                if let timestamp = ref.timestampLabel {
                    Text("Time: \(timestamp)")
                }
                if let duration = ref.durationSeconds ?? ref.legacySeconds {
                    Text(String(format: "Reference length: %.1f s", duration))
                }
            }
            .scarecrowFont(.caption2)
            .foregroundStyle(Color.scarecrowTextMuted)
            .fixedSize(horizontal: false, vertical: true)
            .padding(.top, ScarecrowDesign.Spacing.xs)
        } label: {
            Text("Details")
                .scarecrowFont(.caption2)
                .foregroundStyle(Color.scarecrowTextMuted)
        }
        .accessibilityIdentifier(ScarecrowVoiceManagementID.referenceDetails(ref.referenceID))
    }

    private func referenceDetailSummary(_ ref: ScarecrowManagedReferenceRow) -> String {
        if ref.isVerified && ref.playable {
            return "This sample has verified source audio and can be played."
        }
        if ref.isVerified {
            return "This sample has verified source audio, but it cannot be played right now."
        }
        return "This older sample has no verified source audio. Its saved history is kept, but it is not used for matching."
    }

    // MARK: - Enrollment Section

    private var enrollmentSection: some View {
        ScarecrowVoiceEnrollmentSection(model: model, person: person)
    }

    // MARK: - Destructive Profile Actions

    private var destructiveSection: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            Button("Delete Profile…", role: .destructive) {
                Task {
                    await model.requestChangePreview(personID: person.personID, operation: "delete_person")
                }
            }
            .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .destructive))
            .accessibilityIdentifier(ScarecrowVoiceManagementID.deletePersonButton)
            Text("You can restore this person from Deleted Profiles.")
                .scarecrowFont(.caption2)
                .foregroundStyle(Color.scarecrowTextMuted)
                .fixedSize(horizontal: false, vertical: true)
        }
    }

    // MARK: - Notices

    private var noticesSection: some View {
        Group {
            if let notice = model.notice {
                Text(notice)
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowError)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if let applied = model.lastAppliedNotice {
                Text(applied)
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowSuccess)
                    .fixedSize(horizontal: false, vertical: true)
            }
            if let reason = model.playerReason {
                Text(reason)
                    .scarecrowFont(.caption2)
                    .foregroundStyle(Color.scarecrowWarning)
                    .fixedSize(horizontal: false, vertical: true)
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
        let impact = prev.affectedReferences == 1 ? "One reference is affected." : "\(references) are affected."
        switch prev.operation {
        case "remove_reference":
            return "This removes the selected saved reference. \(impact) You can undo this action."
        case "delete_person":
            return "This moves \(person.preferredName) and \(references) to recoverable deleted profiles, where you can restore or permanently forget them."
        case "forget":
            return "This permanently erases \(person.preferredName) and \(references) from the local voice library. This cannot be undone."
        case "undo":
            return "This restores \(references) and the saved identity state."
        default:
            return "Confirm this operation on \(person.preferredName)?"
        }
    }
}
