import SwiftUI
import ScarecrowShared

/// Each quote carries its own source audio; one player owns the decision.
struct ScarecrowSpeakerDecisionEvidenceView: View {
    let evidence: ScarecrowSpeakerDecisionEvidence
    let libraryRoot: URL
    let requestID: String
    @StateObject private var playback = ScarecrowRecordingPlayback()
    @State private var selectedSample: Int?

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            if let summary = evidence.summaryLabel {
                Text(summary)
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .accessibilityIdentifier("scarecrow.speaker.evidence.summary")
            }
            if evidence.samples.isEmpty {
                Text("No transcript lines matched this speaker. Skip if you can't tell who it is.")
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("scarecrow.speaker.evidence.no-samples")
            }
            ForEach(Array(evidence.samples.enumerated()), id: \.offset) { index, sample in
                HStack(alignment: .top, spacing: ScarecrowDesign.Spacing.s) {
                    let audio = evidence.sampleAudio.indices.contains(index) ? evidence.sampleAudio[index] : nil
                    let selected = selectedSample == index
                    let active = selected && (playback.isPlaying || playback.isPreparing)
                    Button {
                        if active { playback.stop(); selectedSample = nil }
                        else if let audio, let recordingID = evidence.recordingID {
                            selectedSample = index
                            playback.playSpeakerSample(audio, recordingID: recordingID, libraryRoot: libraryRoot, requestID: requestID)
                        }
                    } label: {
                        if selected && playback.isPreparing { ProgressView().controlSize(.small) }
                        else { Image(systemName: active ? "stop.fill" : "play.fill") }
                    }
                    .buttonStyle(ScarecrowMacActionButtonStyle())
                    .disabled(audio == nil || evidence.recordingID == nil)
                    .help(audio == nil ? "Audio unavailable for this line" : audio?.isExactQuote == true
                          ? "Play this quoted line" : "Play a diarized excerpt of this speaker")
                    .accessibilityLabel(active ? "Stop playback" : audio?.isExactQuote == true ? "Play quoted line" : "Play speaker excerpt")
                    .accessibilityIdentifier("scarecrow.speaker.evidence.play.\(index)")
                    VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                        Text("\u{201C}\(sample)\u{201D}")
                            .scarecrowFont(.callout)
                            .foregroundStyle(Color.scarecrowTextPrimary)
                            .lineLimit(3)
                            .textSelection(.enabled)
                            .fixedSize(horizontal: false, vertical: true)
                            .accessibilityIdentifier("scarecrow.speaker.evidence.sample.\(index)")
                        if audio == nil || evidence.recordingID == nil {
                            Text("Audio unavailable for this line").scarecrowFont(.caption)
                                .foregroundStyle(Color.scarecrowTextSecondary)
                        } else if audio?.isExactQuote == false {
                            Text("Speaker excerpt").scarecrowFont(.caption)
                                .foregroundStyle(Color.scarecrowTextSecondary)
                        }
                    }
                }
            }
            if let error = playback.error {
                Text(error).scarecrowFont(.caption).foregroundStyle(Color.scarecrowWarning)
                    .accessibilityIdentifier("scarecrow.speaker.evidence.playback-error")
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.speaker.evidence")
        .onDisappear { playback.stop() }
        .onChange(of: evidence) { _, _ in playback.stop(); selectedSample = nil }
        .onChange(of: libraryRoot) { _, _ in playback.stop(); selectedSample = nil }
    }
}
