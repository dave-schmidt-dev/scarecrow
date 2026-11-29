import SwiftUI
import ScarecrowShared

/// Person-first enrollment: add one saved clip from passages already linked to
/// people. Short passages stay usable only for comparisons.
struct ScarecrowVoiceEnrollmentSection: View {
    @ObservedObject var model: ScarecrowVoiceManagementViewModel
    let person: ScarecrowPerson
    var onOpenRecordings: (() -> Void)? = nil

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            if !model.isProfileFull {
                Text("Add a Voice Clip")
                    .scarecrowFont(ScarecrowFont.label)
                    .foregroundStyle(Color.scarecrowTextPrimary)
                    .accessibilityAddTraits(.isHeader)
                Text(ScarecrowPersonEvidenceLimits.explanation)
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowTextMuted)
                    .fixedSize(horizontal: false, vertical: true)
            }

            evidenceBody

            if !model.isProfileFull, let evidence = model.evidence {
                if !evidence.unusable.isEmpty {
                    unusableDisclosure(evidence.unusable)
                }
                if !evidence.unlinked.isEmpty {
                    ScarecrowEnrollmentLinkingSection(
                        model: model,
                        initiallyExpanded: model.candidates(for: .enrollment).isEmpty
                    )
                }
            }
        }
        .confirmationDialog(
            "Confirm this speaker?",
            isPresented: Binding(
                get: { model.pendingPassageLink != nil },
                set: { if !$0 { model.cancelLinkReview() } }
            )
        ) {
            if let request = model.pendingPassageLink {
                Button("Set Speaker to \(request.personName)") {
                    Task { _ = await model.confirmPassageLink() }
                }
                .accessibilityIdentifier(ScarecrowVoiceManagementID.evidenceLinkConfirmApply)
            }
            Button("Cancel", role: .cancel) {
                model.cancelLinkReview()
            }
            .accessibilityIdentifier(ScarecrowVoiceManagementID.evidenceLinkConfirmCancel)
        } message: {
            if let request = model.pendingPassageLink {
                Text(request.confirmationMessage)
            }
        }
    }

    // MARK: - Loading, error, empty, ready

    @ViewBuilder
    private var evidenceBody: some View {
        if model.isProfileFull {
            EmptyView()
        } else if model.isLoadingEvidence {
            HStack(spacing: ScarecrowDesign.Spacing.s) {
                ProgressView().controlSize(.small)
                Text("Finding passages linked to people…")
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowTextSecondary)
            }
            .accessibilityIdentifier(ScarecrowVoiceManagementID.evidenceLoading)
        } else if let error = model.evidenceError {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                Text(error)
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowError)
                    .accessibilityIdentifier(ScarecrowVoiceManagementID.evidenceError)
                Button("Try Again") {
                    Task { await model.retryEvidence() }
                }
                .buttonStyle(ScarecrowMacActionButtonStyle())
                .accessibilityIdentifier(ScarecrowVoiceManagementID.evidenceRetry)
            }
            .padding(ScarecrowDesign.Spacing.s)
            .background(Color.scarecrowSurface, in: RoundedRectangle(cornerRadius: 4))
        } else if let evidence = model.evidence {
            if model.candidates(for: .enrollment).isEmpty {
                if evidence.unlinked.isEmpty {
                    noUsableSpeechState(evidence)
                } else {
                    linkFirstState(evidence)
                }
            } else {
                roleRows
                readiness
                previewControls
                if let preview = model.enrollmentPreview { previewCard(preview) }
            }
        }
    }

    private func noUsableSpeechState(_ evidence: ScarecrowPersonEvidenceResponse) -> some View {
        let hasShortTurns = !evidence.sameSpeaker.isEmpty
        return VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            Text(hasShortTurns
                 ? "No clip is long enough to add yet."
                 : "No voice clip is ready for \(person.preferredName) yet.")
                .scarecrowFont(.caption)
                .foregroundStyle(Color.scarecrowTextSecondary)
                .fixedSize(horizontal: false, vertical: true)
            Text(hasShortTurns
                 ? "Choose a longer clip in Recordings."
                 : "In a recording where \(person.preferredName) speaks, select a passage and confirm \(person.preferredName) as the speaker.")
                .scarecrowFont(.caption2)
                .foregroundStyle(Color.scarecrowTextMuted)
                .fixedSize(horizontal: false, vertical: true)
            if let onOpenRecordings {
                Button("Open Recordings", action: onOpenRecordings)
                    .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                    .accessibilityIdentifier(ScarecrowPersonEvidenceID.openRecordings)
            }
        }
        .padding(ScarecrowDesign.Spacing.s)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color.scarecrowSurface, in: RoundedRectangle(cornerRadius: 4))
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier(ScarecrowVoiceManagementID.evidenceEmpty)
    }

    private func linkFirstState(_ evidence: ScarecrowPersonEvidenceResponse) -> some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            Text(evidence.sameSpeaker.isEmpty
                 ? "No voice clip is ready for \(person.preferredName) yet."
                 : "No clip is long enough to add yet.")
                .scarecrowFont(.caption)
                .foregroundStyle(Color.scarecrowTextSecondary)
                .fixedSize(horizontal: false, vertical: true)
            Text("Choose a clip where \(person.preferredName) speaks, then confirm \(person.preferredName) as the speaker below.")
                .scarecrowFont(.caption2)
                .foregroundStyle(Color.scarecrowTextMuted)
                .fixedSize(horizontal: false, vertical: true)
        }
        .padding(ScarecrowDesign.Spacing.s)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(Color.scarecrowSurface, in: RoundedRectangle(cornerRadius: 4))
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier(ScarecrowVoiceManagementID.evidenceEmpty)
    }

    private var roleRows: some View {
        VStack(spacing: ScarecrowDesign.Spacing.xs) {
            ForEach(ScarecrowEnrollmentEvidenceRole.allCases) { role in
                roleRow(role)
            }
        }
    }

    private func roleRow(_ role: ScarecrowEnrollmentEvidenceRole) -> some View {
        let candidates = model.candidates(for: role)
        let selected = model.selectedCandidate(for: role)
        return VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            ViewThatFits(in: .horizontal) {
                HStack(alignment: .firstTextBaseline, spacing: ScarecrowDesign.Spacing.s) {
                    roleTitle(role)
                    Spacer()
                    candidateMenu(role, candidates: candidates)
                }
                VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                    roleTitle(role)
                    candidateMenu(role, candidates: candidates)
                }
            }
            if let selected {
                Text(selected.contextLabel)
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowTextPrimary)
                    .fixedSize(horizontal: false, vertical: true)
                if let linked = selected.personName, role == .negativeHoldout {
                    Text("Linked to \(linked)")
                        .scarecrowFont(.caption2)
                        .foregroundStyle(Color.scarecrowSuccess)
                }
                if !selected.excerpt.isEmpty, role == .negativeHoldout {
                    Text("“\(selected.excerpt)”")
                        .scarecrowFont(.caption2)
                        .foregroundStyle(Color.scarecrowTextMuted)
                        .lineLimit(2)
                }
            } else {
                Text(candidates.isEmpty
                     ? emptyCandidateReason(role)
                     : "Choose a passage for this comparison.")
                    .scarecrowFont(.caption2)
                    .foregroundStyle(Color.scarecrowWarning)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .padding(ScarecrowDesign.Spacing.xs)
        .background(Color.scarecrowSurface, in: RoundedRectangle(cornerRadius: 4))
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier(ScarecrowVoiceManagementID.evidenceRoleRow(role))
    }

    private func roleTitle(_ role: ScarecrowEnrollmentEvidenceRole) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: ScarecrowDesign.Spacing.xs) {
                Text(role.title)
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                if model.suggestedRoles.contains(role) {
                    Text("Suggested")
                        .scarecrowFont(.caption2)
                        .foregroundStyle(Color.scarecrowAccent)
                }
            }
            Text(role.explanation)
                .scarecrowFont(.caption2)
                .foregroundStyle(Color.scarecrowTextMuted)
                .fixedSize(horizontal: false, vertical: true)
        }
    }

    @ViewBuilder
    private func candidateMenu(
        _ role: ScarecrowEnrollmentEvidenceRole,
        candidates: [ScarecrowPersonEvidenceCandidate]
    ) -> some View {
        if candidates.isEmpty {
            Text("No passages available")
                .scarecrowFont(.caption2)
                .foregroundStyle(Color.scarecrowWarning)
        } else {
            Menu {
                ForEach(candidates) { candidate in
                    Button {
                        _ = model.selectCandidate(candidate, for: role)
                    } label: {
                        Text(menuLabel(candidate, for: role))
                    }
                    .disabled(model.isCandidateTaken(candidate, for: role))
                }
            } label: {
                Label("Choose passage", systemImage: "chevron.up.chevron.down")
                    .scarecrowFont(.caption)
            }
            .menuStyle(.borderlessButton)
            .fixedSize()
            .disabled(model.isEnrolling)
            .accessibilityIdentifier(ScarecrowVoiceManagementID.evidenceRolePicker(role))
        }
    }

    private func menuLabel(
        _ candidate: ScarecrowPersonEvidenceCandidate,
        for role: ScarecrowEnrollmentEvidenceRole
    ) -> String {
        var value = "\(candidate.recordingLabel) · \(candidate.timestampLabel) · \(candidate.durationLabel)"
        if role == .negativeHoldout, let name = candidate.personName {
            value += " · \(name)"
        }
        return value
    }

    private func emptyCandidateReason(_ role: ScarecrowEnrollmentEvidenceRole) -> String {
        switch role {
        case .enrollment:
            if model.evidence?.sameSpeaker.isEmpty == false {
                return "No clip is long enough to add yet."
            }
                return "No passage is available for \(person.preferredName)."
        case .positiveHoldout:
            return "No other passage from \(person.preferredName) is available."
        case .negativeHoldout:
            return "No passage from another saved person is available."
        }
    }

    private var readiness: some View {
        Group {
            if let reason = model.enrollmentBlockingReason {
                if model.evidenceGuidance.isEmpty {
                    Text(reason)
                        .scarecrowFont(.caption2)
                        .foregroundStyle(Color.scarecrowWarning)
                        .fixedSize(horizontal: false, vertical: true)
                        .accessibilityIdentifier(ScarecrowVoiceManagementID.evidenceMissing)
                } else {
                    guidanceLines
                }
            } else {
                Text("Ready to compare. The three passages come from different recordings.")
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowSuccess)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
    }

    private var guidanceLines: some View {
        let guidance = model.evidenceGuidance.map { line in
            line == ScarecrowPersonEvidenceLimits.enrollmentTooShortMessage
                ? "Choose a longer passage or link another passage."
                : line
        }
        return VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            ForEach(guidance, id: \.self) { line in
                Text(line)
                    .scarecrowFont(.caption2)
                    .foregroundStyle(Color.scarecrowWarning)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .accessibilityIdentifier(ScarecrowVoiceManagementID.evidenceMissing)
    }

    private var previewControls: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            HStack(spacing: ScarecrowDesign.Spacing.s) {
                Button("Preview Clip") {
                    Task { await model.requestEnrollmentPreview(personID: person.personID) }
                }
                .buttonStyle(ScarecrowMacActionButtonStyle())
                .disabled(model.enrollmentBlockingReason != nil || model.isEnrolling)
                .accessibilityIdentifier(ScarecrowVoiceManagementID.enrollmentPreviewButton)

                if let preview = model.enrollmentPreview {
                    Button("Add Voice Clip") {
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
                    Text(model.enrollmentProgress ?? "Checking the selected turns…")
                        .scarecrowFont(.caption)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                        .fixedSize(horizontal: false, vertical: true)
                }
                .accessibilityIdentifier("scarecrow.voicemanagement.enrollment.progress")
            }
        }
    }

    // MARK: - Not usable

    private func unusableDisclosure(_ rows: [ScarecrowPersonEvidenceCandidate]) -> some View {
        DisclosureGroup {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                ForEach(rows) { row in
                    VStack(alignment: .leading, spacing: 0) {
                        Text(row.contextLabel)
                            .scarecrowFont(.caption2)
                            .foregroundStyle(Color.scarecrowTextSecondary)
                        Text(ScarecrowPersonEvidenceCopy.unusableReason(row.reason))
                            .scarecrowFont(.caption2)
                            .foregroundStyle(Color.scarecrowTextMuted)
                    }
                }
            }
            .padding(.top, ScarecrowDesign.Spacing.xs)
        } label: {
            Text("Turns that cannot be used (\(rows.count))")
                .scarecrowFont(.caption)
                .foregroundStyle(Color.scarecrowTextSecondary)
        }
        .accessibilityIdentifier(ScarecrowVoiceManagementID.evidenceUnusable)
    }

    // MARK: - Preview result

    private func previewCard(_ preview: ScarecrowManagedEnrollmentPreviewResponse) -> some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            Text(preview.canApply ? "Ready to add this clip" : "This clip needs attention")
                .scarecrowFont(.caption)
                .foregroundStyle(preview.canApply ? Color.scarecrowSuccess : Color.scarecrowError)

            if preview.hasScore {
                Text("Results on the comparison turns")
                    .scarecrowFont(.caption2)
                    .foregroundStyle(Color.scarecrowTextMuted)
                Text("Correct: \(Int(preview.before.correct)) → \(Int(preview.after.correct))  ·  Wrong person: \(Int(preview.before.wrong)) → \(Int(preview.after.wrong))  ·  No confident match: \(Int(preview.before.rejected)) → \(Int(preview.after.rejected))")
                    .scarecrowFont(.caption2)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .fixedSize(horizontal: false, vertical: true)
                if preview.modelCompatibility == "legacy_checkpoint_unverified" {
                    Text("Some older clips could not be checked. This preview covers only the selected turns.")
                        .scarecrowFont(.caption2)
                        .foregroundStyle(Color.scarecrowTextMuted)
                        .fixedSize(horizontal: false, vertical: true)
                }
            } else {
                Text("No score was produced because validation stopped before comparing the turns.")
                    .scarecrowFont(.caption2)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .fixedSize(horizontal: false, vertical: true)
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
