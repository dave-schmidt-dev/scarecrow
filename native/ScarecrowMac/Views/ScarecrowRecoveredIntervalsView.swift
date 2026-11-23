import SwiftUI
import ScarecrowShared

struct ScarecrowRecoveredIntervalsView: View {
    let interval: ScarecrowRecoveredInterval

    var body: some View {
        ScarecrowSessionCard(padding: ScarecrowDesign.Spacing.m) {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                HStack(spacing: ScarecrowDesign.Spacing.s) {
                    Text("Recovered")
                        .scarecrowFont(.caption.weight(.semibold))
                        .foregroundStyle(Color.scarecrowAccent)
                    Text(ScarecrowSpeakerTurnRow.elapsedLabel(interval.startSeconds))
                        .scarecrowFont(.caption.monospaced())
                        .foregroundStyle(Color.scarecrowTextMuted)
                    Text("+\(String(format: "%.1f", interval.durationSeconds))s")
                        .scarecrowFont(.caption.monospaced())
                        .foregroundStyle(Color.scarecrowTextMuted)
                }
                Text(interval.text.isEmpty ? "No speech recovered." : interval.text)
                    .textSelection(.enabled)
            }
        }
        .accessibilityIdentifier("scarecrow.recording.recovered.\(interval.intervalID)")
    }
}
