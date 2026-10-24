import SwiftUI
import ScarecrowShared

/// Talk time, source and sample lines for the speaker being named, so the owner
/// can recognise who it is without playing audio.
struct ScarecrowSpeakerDecisionEvidenceView: View {
    let evidence: ScarecrowSpeakerDecisionEvidence

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            if let summary = evidence.summaryLabel {
                Text(summary)
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .accessibilityIdentifier("scarecrow.speaker.evidence.summary")
            }
            ForEach(Array(evidence.samples.enumerated()), id: \.offset) { index, sample in
                Text("\u{201C}\(sample)\u{201D}")
                    .scarecrowFont(.callout)
                    .foregroundStyle(Color.scarecrowTextPrimary)
                    .lineLimit(3)
                    .textSelection(.enabled)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("scarecrow.speaker.evidence.sample.\(index)")
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.speaker.evidence")
    }
}
