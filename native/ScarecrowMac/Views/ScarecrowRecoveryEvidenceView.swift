import SwiftUI
import ScarecrowShared

/// What an interrupted recording holds, so the owner can decide whether to recover or trash it.
struct ScarecrowRecoveryEvidenceView: View {
    let row: ScarecrowMacRecordingRow
    let root: URL
    @ObservedObject var player: ScarecrowRecoveryAudioPlayer
    /// The detail page also lists the last transcript lines; the library card stays short.
    var showsTranscriptLines = false
    @State private var evidence: ScarecrowRecoveryEvidence?

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            Text("Started \(row.recordedAt.formatted(date: .abbreviated, time: .shortened))")
                .scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
            if let reason = evidence?.unavailableReason {
                Text(reason).scarecrowFont(.caption)
            } else if let evidence {
                audio(evidence)
                transcript(evidence.transcript)
            } else {
                ProgressView("Reading recording…").scarecrowFont(.caption)
            }
        }
        .task(id: row.id) {
            let session = root.appendingPathComponent(row.canonicalDirectoryName, isDirectory: true)
            evidence = await Task.detached(priority: .userInitiated) {
                ScarecrowRecoveryEvidence.read(session: session)
            }.value
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.recovery.evidence.\(row.id)")
    }

    @ViewBuilder
    private func audio(_ evidence: ScarecrowRecoveryEvidence) -> some View {
        if evidence.sources.isEmpty {
            Text(evidence.unreadableAudioFiles.isEmpty
                 ? "No audio was saved."
                 : "Audio files were found but could not be read.")
                .scarecrowFont(.caption)
        }
        ForEach(evidence.sources) { source in
            HStack(spacing: ScarecrowDesign.Spacing.s) {
                playButton(source)
                Text(ScarecrowRecoveryEvidence.clock(source.duration)).scarecrowFont(.caption.monospacedDigit())
                if source.segments.contains(where: \.unfinalized) {
                    Text("never closed properly").scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextMuted)
                }
            }
        }
        if player.recordingID == row.id {
            switch player.phase {
            case .preparing(let fraction):
                ProgressView("Preparing audio…", value: fraction).scarecrowFont(.caption)
            case .playing, .paused:
                HStack(spacing: ScarecrowDesign.Spacing.s) {
                    Text("\(ScarecrowRecoveryEvidence.clock(player.position)) / \(ScarecrowRecoveryEvidence.clock(player.duration))")
                        .scarecrowFont(.caption.monospacedDigit())
                    Button("Stop", systemImage: "stop.fill") { player.stop() }
                        .buttonStyle(ScarecrowMacArtifactChipStyle())
                        .accessibilityIdentifier("scarecrow.recovery.stop.\(row.id)")
                }
            case .failed(let message):
                Text(message).scarecrowFont(.caption).foregroundStyle(Color.scarecrowError)
            case .idle:
                EmptyView()
            }
        }
    }

    private func playButton(_ source: ScarecrowRecoveryEvidence.Source) -> some View {
        let active = player.isActive(recordingID: row.id, channel: source.channel)
        let playing = active && player.phase == .playing
        let busy = active && { if case .preparing = player.phase { true } else { false } }()
        return Button {
            if playing { player.pause() }
            else if active, player.phase == .paused { player.resume() }
            else { player.play(source, recordingID: row.id) }
        } label: {
            Label(source.title, systemImage: playing ? "pause.fill" : "play.fill")
        }
        .buttonStyle(ScarecrowMacArtifactChipStyle())
        .disabled(busy)
        .help("Play the original \(source.title.lowercased()) audio")
        .accessibilityIdentifier("scarecrow.recovery.play.\(row.id).\(source.channel)")
    }

    @ViewBuilder
    private func transcript(_ transcript: ScarecrowRecoveryEvidence.Transcript?) -> some View {
        if let transcript {
            if transcript.speechLines == 0 {
                Text("No spoken text was saved.").scarecrowFont(.caption)
            } else {
                Text("\(transcript.speechLines) spoken line\(transcript.speechLines == 1 ? "" : "s") saved"
                     + (transcript.isTruncated ? " (more not counted)" : ""))
                    .scarecrowFont(.caption)
            }
            if showsTranscriptLines {
                ForEach(Array(transcript.lastLines.enumerated()), id: \.offset) { _, line in
                    Text("“\(line)”").scarecrowFont(.caption).foregroundStyle(Color.scarecrowTextSecondary)
                        .textSelection(.enabled)
                }
                if let warning = transcript.lastWarning {
                    Text("Last recorder warning: \(warning)").scarecrowFont(.caption)
                        .foregroundStyle(Color.scarecrowTextMuted).textSelection(.enabled)
                }
            }
        } else {
            Text("No transcript was saved.").scarecrowFont(.caption)
        }
    }
}
