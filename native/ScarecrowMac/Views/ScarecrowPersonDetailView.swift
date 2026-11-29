import SwiftUI
import ScarecrowShared

public struct ScarecrowPersonDetailView: View {
    @ObservedObject var model: ScarecrowVoiceManagementViewModel
    let person: ScarecrowPerson
    var onDismiss: () -> Void = {}
    /// Wired by the Settings owner so the empty evidence state can open the
    /// recordings library. Kept optional so previews and older callers still work.
    var onOpenRecordings: (() -> Void)?
    var onOpenSourceRecording: ((String) -> Void)?

    /// Preserves the existing trailing-closure call site's dismiss action.
    public init(
        model: ScarecrowVoiceManagementViewModel,
        person: ScarecrowPerson,
        onDismiss: @escaping () -> Void = {}
    ) {
        self.model = model
        self.person = person
        self.onDismiss = onDismiss
        self.onOpenRecordings = nil
        self.onOpenSourceRecording = nil
    }

    /// The Settings owner supplies a recordings action with an explicit label.
    public init(
        model: ScarecrowVoiceManagementViewModel,
        person: ScarecrowPerson,
        onOpenRecordings: (() -> Void)?,
        onOpenSourceRecording: ((String) -> Void)? = nil,
        onDismiss: @escaping () -> Void = {}
    ) {
        self.model = model
        self.person = person
        self.onDismiss = onDismiss
        self.onOpenRecordings = onOpenRecordings
        self.onOpenSourceRecording = onOpenSourceRecording
    }

    public var body: some View {
        ScrollView {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
                profileBanner
                if !model.references.isEmpty || model.undoAvailable {
                    Divider()
                    referencesSection
                }
                Divider()
                enrollmentSection
                Divider()
                destructiveSection
                if hasNotices {
                    Divider()
                    noticesSection
                }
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
                if model.isProfileFull {
                    Text(ScarecrowPersonEvidenceLimits.fullMessage(savedClipCount: model.references.count))
                        .scarecrowFont(.caption)
                        .foregroundStyle(Color.scarecrowWarning)
                        .fixedSize(horizontal: false, vertical: true)
                        .accessibilityIdentifier(ScarecrowPersonEvidenceID.full)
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
            return "Loading saved voice clips…"
        }
        if model.references.isEmpty {
            return "No saved voice clips yet."
        }
        return "\(model.references.count) saved clip\(model.references.count == 1 ? "" : "s")"
    }

    // MARK: - References List

    private var referencesSection: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            HStack {
                Text("Saved Voice Clips")
                    .accessibilityAddTraits(.isHeader)
                    .accessibilityIdentifier("scarecrow.voicemanagement.savedClipsHeading")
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

            VStack(spacing: ScarecrowDesign.Spacing.xs) {
                ForEach(Array(model.references.enumerated()), id: \.element.id) { index, ref in
                    referenceRow(ref, clipNumber: index + 1)
                }
            }
        }
    }

    private func referenceRow(_ ref: ScarecrowManagedReferenceRow, clipNumber: Int) -> some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            ViewThatFits(in: .horizontal) {
                HStack(spacing: ScarecrowDesign.Spacing.s) {
                    referenceLabel(ref, clipNumber: clipNumber)
                    Spacer()
                    referenceActions(ref)
                }
                VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                    referenceLabel(ref, clipNumber: clipNumber)
                    referenceActions(ref)
                }
            }
            referenceDetails(ref)
        }
        .padding(ScarecrowDesign.Spacing.xs)
        .background(Color.scarecrowSurface, in: RoundedRectangle(cornerRadius: 4))
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier(ScarecrowVoiceManagementID.referenceRow(ref.referenceID))
    }

    private func referenceLabel(_ ref: ScarecrowManagedReferenceRow, clipNumber: Int) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            Text(referenceTitle(ref, clipNumber: clipNumber))
                .scarecrowFont(.body)
                .foregroundStyle(ref.isVerified ? Color.scarecrowTextPrimary : Color.scarecrowTextSecondary)
            HStack(spacing: ScarecrowDesign.Spacing.xs) {
                if let timestamp = ref.timestampLabel {
                    Text(timestamp)
                }
                if let duration = ref.durationSeconds {
                    Text(String(format: "%.1f s", duration))
                }
            }
            .scarecrowFont(.caption2)
            .foregroundStyle(Color.scarecrowTextMuted)
            if !ref.playable {
                Text("Original clip unavailable")
                    .scarecrowFont(.caption2)
                    .foregroundStyle(Color.scarecrowTextMuted)
            }
        }
    }

    private func referenceTitle(_ ref: ScarecrowManagedReferenceRow, clipNumber: Int) -> String {
        if let title = ref.recordingTitle, !title.isEmpty { return title }
        return "Clip \(clipNumber)"
    }

    @ViewBuilder
    private func referenceActions(_ ref: ScarecrowManagedReferenceRow) -> some View {
        HStack(spacing: ScarecrowDesign.Spacing.s) {
            if let sourceRecordingID = ref.sourceRecordingID, onOpenSourceRecording != nil {
                Button("Open Recording") {
                    guard let onOpenSourceRecording else { return }
                    onDismiss()
                    onOpenSourceRecording(sourceRecordingID)
                }
                .buttonStyle(ScarecrowMacActionButtonStyle())
                .accessibilityIdentifier("scarecrow.voicemanagement.openSourceRecording.\(ref.referenceID)")
            }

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
                        .accessibilityLabel("Loading clip audio")
                } else {
                    Button("Play") {
                        Task { await model.playReference(personID: person.personID, referenceID: ref.referenceID) }
                    }
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .accessibilityIdentifier(ScarecrowVoiceManagementID.playRefButton(ref.referenceID))
                    .disabled(model.isBusy || model.isLoadingReference)
                }
            }

            Menu {
                Button("Remove Clip…", role: .destructive) {
                    Task {
                        await model.requestChangePreview(
                            personID: person.personID,
                            operation: "remove_reference",
                            referenceID: ref.referenceID
                        )
                    }
                }
                .accessibilityIdentifier(ScarecrowVoiceManagementID.removeRefButton(ref.referenceID))
            } label: {
                Image(systemName: "ellipsis.circle")
                    .accessibilityLabel("More actions for this clip")
            }
            .menuStyle(.borderlessButton)
            .fixedSize()
            .disabled(model.isBusy || model.isEnrolling)
            .accessibilityIdentifier("scarecrow.voicemanagement.ref.\(ref.referenceID).menu")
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
                if let duration = ref.durationSeconds {
                    Text(String(format: "Clip length: %.1f s", duration))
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
            return "This clip has verified source audio and can be played."
        }
        if ref.isVerified {
            return "This clip has verified source audio, but it cannot be played right now."
        }
        return "This entry links speech to this person. Its exact start and end were never verified."
    }

    // MARK: - Enrollment Section

    private var enrollmentSection: some View {
        let openRecordingsAction: (() -> Void)? = onOpenRecordings.map { callback in
            { onDismiss(); callback() }
        }
        return ScarecrowVoiceEnrollmentSection(
            model: model,
            person: person,
            onOpenRecordings: openRecordingsAction
        )
    }

    // MARK: - Secondary Profile Actions

    private var destructiveSection: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            Menu {
                Button("Delete Profile…", role: .destructive) {
                    Task {
                        await model.requestChangePreview(personID: person.personID, operation: "delete_person")
                    }
                }
                .accessibilityIdentifier(ScarecrowVoiceManagementID.deletePersonButton)
            } label: {
                Label("Profile Actions", systemImage: "ellipsis.circle")
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowTextSecondary)
            }
            .menuStyle(.borderlessButton)
            .fixedSize()
            .accessibilityIdentifier(ScarecrowPersonEvidenceID.profileActions)
        }
    }

    // MARK: - Notices

    private var hasNotices: Bool {
        model.notice != nil || model.lastAppliedNotice != nil || model.playerReason != nil
    }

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
        case "remove_reference": return "Remove Clip"
        case "delete_person": return "Delete Profile"
        case "undo": return "Undo"
        default: return "Confirm"
        }
    }

    private func confirmationMessage(for prev: ScarecrowReferenceChangePreviewResponse) -> String {
        let clips = "\(prev.affectedReferences) clip\(prev.affectedReferences == 1 ? "" : "s")"
        let impact = prev.affectedReferences == 1 ? "One clip is affected." : "\(clips) are affected."
        switch prev.operation {
        case "remove_reference":
            return "This removes the selected saved clip. \(impact) You can undo this action."
        case "delete_person":
            return "This moves \(person.preferredName) and \(clips) to recoverable deleted profiles, where you can restore or permanently forget them."
        case "undo":
            return "This restores \(clips) and the saved identity state."
        default:
            return "Confirm this operation on \(person.preferredName)?"
        }
    }
}
