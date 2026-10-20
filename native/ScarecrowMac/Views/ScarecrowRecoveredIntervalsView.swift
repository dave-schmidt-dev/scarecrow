import SwiftUI
import ScarecrowShared

struct ScarecrowRecoveredIntervalsView: View {
    let intervals: [ScarecrowRecoveredInterval]

    var body: some View {
        if !intervals.isEmpty {
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
                HStack {
                    Label("Recovered after Stop", systemImage: "waveform.badge.mic")
                        .scarecrowFont(.headline)
                    Spacer()
                    Text("\(intervals.count) recovered")
                        .scarecrowFont(.caption.monospaced())
                        .foregroundStyle(Color.scarecrowTextMuted)
                }
                ForEach(intervals) { interval in
                    ScarecrowSessionCard(padding: ScarecrowDesign.Spacing.m) {
                        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                            HStack(spacing: ScarecrowDesign.Spacing.s) {
                                Text("Recovered")
                                    .scarecrowFont(.caption.weight(.semibold))
                                    .foregroundStyle(Color.scarecrowAccent)
                                Text(Self.time(interval.startSeconds))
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
        }
    }

    private static func time(_ seconds: Double) -> String {
        guard seconds <= 2_147_483_647 else { return "Time unavailable" }
        let whole = max(0, Int(seconds))
        return String(format: "%02d:%02d", whole / 60, whole % 60)
    }
}
