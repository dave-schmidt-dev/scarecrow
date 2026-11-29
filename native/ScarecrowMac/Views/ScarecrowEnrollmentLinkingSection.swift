import SwiftUI
import ScarecrowShared

/// Explicitly confirmed linking for turns without a saved speaker.
/// Kept separate from enrollment so changing who spoke is clearly distinct.
struct ScarecrowEnrollmentLinkingSection: View {
    @ObservedObject var model: ScarecrowVoiceManagementViewModel

    @State private var showAdvanced: Bool

    init(model: ScarecrowVoiceManagementViewModel, initiallyExpanded: Bool = false) {
        self.model = model
        _showAdvanced = State(initialValue: initiallyExpanded)
    }

    var body: some View {
        DisclosureGroup(isExpanded: $showAdvanced) {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                Text("Choose who spoke in this passage. This changes the speaker label only; it does not add a saved voice clip or change the transcript. Transcript text cannot identify the speaker.")
                    .scarecrowFont(.caption2)
                    .foregroundStyle(Color.scarecrowTextMuted)
                    .fixedSize(horizontal: false, vertical: true)
                if model.evidence?.truncated == true {
                    Text(ScarecrowPersonEvidenceCopy.missing("scan_truncated"))
                        .scarecrowFont(.caption2)
                        .foregroundStyle(Color.scarecrowTextMuted)
                        .fixedSize(horizontal: false, vertical: true)
                }
                if model.isLoadingPeople {
                    HStack(spacing: ScarecrowDesign.Spacing.xs) {
                        ProgressView().controlSize(.mini)
                        Text("Loading saved people…")
                            .scarecrowFont(.caption2)
                            .foregroundStyle(Color.scarecrowTextMuted)
                    }
                } else if let error = model.peopleError {
                    Text(error)
                        .scarecrowFont(.caption2)
                        .foregroundStyle(Color.scarecrowError)
                    Button("Try Again") {
                        Task { await model.loadSavedPeople() }
                    }
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                }
                unlinkedRows
            }
            .padding(.top, ScarecrowDesign.Spacing.xs)
        } label: {
            Text("Set the speaker for a passage")
                .scarecrowFont(.caption)
                .foregroundStyle(Color.scarecrowTextSecondary)
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier(ScarecrowVoiceManagementID.evidenceAdvanced)
    }

    @ViewBuilder
    private var unlinkedRows: some View {
        let rows = model.evidence?.unlinked ?? []
        ForEach(rows) { row in
            unlinkedRow(row)
        }
    }

    private func unlinkedRow(_ row: ScarecrowPersonEvidenceCandidate) -> some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            ViewThatFits(in: .horizontal) {
                HStack(alignment: .firstTextBaseline, spacing: ScarecrowDesign.Spacing.s) {
                    unlinkedLabel(row)
                    Spacer()
                    linkButton(row)
                }
                VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                    unlinkedLabel(row)
                    linkButton(row)
                }
            }
            if !row.excerpt.isEmpty {
                Text("“\(row.excerpt)”")
                    .scarecrowFont(.caption2)
                    .foregroundStyle(Color.scarecrowTextMuted)
                    .lineLimit(2)
            }
            if model.linkCandidate?.id == row.id {
                linkReviewControls(row)
            }
        }
        .padding(ScarecrowDesign.Spacing.xs)
        .background(Color.scarecrowSurface, in: RoundedRectangle(cornerRadius: 4))
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier(ScarecrowVoiceManagementID.evidenceUnlinkedRow(row.id))
    }

    private func unlinkedLabel(_ row: ScarecrowPersonEvidenceCandidate) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            Text(row.contextLabel)
                .scarecrowFont(.caption)
                .foregroundStyle(Color.scarecrowTextPrimary)
            Text("Speaker not assigned")
                .scarecrowFont(.caption2)
                .foregroundStyle(Color.scarecrowWarning)
        }
    }

    @ViewBuilder
    private func linkButton(_ row: ScarecrowPersonEvidenceCandidate) -> some View {
        if model.linkCandidate?.id != row.id {
            Button("Set Speaker…") {
                model.beginLink(row)
            }
            .buttonStyle(ScarecrowMacActionButtonStyle())
            .disabled(model.isLinking || model.isEnrolling)
            .accessibilityIdentifier(ScarecrowVoiceManagementID.evidenceLinkButton(row.id))
        }
    }

    private func linkReviewControls(_ row: ScarecrowPersonEvidenceCandidate) -> some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            Picker("Choose person", selection: Binding(
                get: { model.linkTargetPersonID ?? "" },
                set: { id in model.setLinkTargetPersonID(id.isEmpty ? nil : id) }
            )) {
                Text("Choose a person").tag("")
                ForEach(model.availablePeople) { saved in
                    Text(model.personLabel(saved)).tag(saved.personID)
                }
            }
            .accessibilityIdentifier(ScarecrowVoiceManagementID.evidenceLinkPersonPicker)

            HStack(spacing: ScarecrowDesign.Spacing.s) {
                Button("Review Speaker") {
                    _ = model.reviewPassageLink()
                }
                .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                .disabled(model.linkTargetPersonID == nil || model.isLinking)
                .accessibilityIdentifier(ScarecrowVoiceManagementID.evidenceLinkReview)
                Button("Cancel") {
                    model.cancelPassageLink()
                }
                .buttonStyle(ScarecrowMacActionButtonStyle())
            }
        }
    }
}
