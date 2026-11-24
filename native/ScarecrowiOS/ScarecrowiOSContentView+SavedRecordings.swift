import Foundation
import ScarecrowShared
import SwiftUI

extension ScarecrowiOSContentView {
    func savedRecordingDetail(_ recording: ScarecrowRecordingCatalogItem) -> some View {
        ScrollView {
            VStack(alignment: .leading, spacing: 12) {
                Text(recording.displayTitle ?? recording.createdAt.formatted(date: .abbreviated, time: .shortened))
                    .font(ScarecrowDesign.Typography.section)
                    .foregroundStyle(Color.scarecrowTextPrimary)
                if model.isLoadingSavedRecordingDetail,
                   model.savedRecordingDetailSessionID == recording.sessionID {
                    ProgressView("Opening recording")
                        .frame(maxWidth: .infinity, alignment: .center)
                        .accessibilityIdentifier("scarecrow.recording.detail.loading")
                } else if let error = model.savedRecordingDetailError,
                          model.savedRecordingDetailSessionID == recording.sessionID {
                    Text(error)
                        .font(ScarecrowDesign.Typography.body)
                        .foregroundStyle(Color.scarecrowError)
                        .accessibilityIdentifier("scarecrow.recording.detail.error")
                } else if let detail = model.savedRecordingDetail,
                          detail.sessionID == recording.sessionID {
                    savedPhoneResultSection(sessionID: recording.sessionID)
                    let localSpeakerNumbers = ScarecrowPhoneResultSpeakerDisplay.localSpeakerNumbers(
                        lines: detail.lines,
                        labels: phoneResults.snapshots[recording.sessionID]?.content.labels ?? [])
                    if detail.lines.isEmpty {
                        Text("No transcript lines yet.")
                            .font(ScarecrowDesign.Typography.body)
                            .foregroundStyle(Color.scarecrowTextSecondary)
                    }
                    ForEach(detail.lines) { line in
                        savedTranscriptLineRow(
                            line,
                            sessionID: recording.sessionID,
                            localSpeakerNumbers: localSpeakerNumbers)
                    }
                    if let playbackError = model.savedLinePlayback.lastError {
                        Text(playbackError)
                            .font(.caption)
                            .foregroundStyle(Color.scarecrowTextSecondary)
                            .accessibilityIdentifier("scarecrow.recording.detail.playbackError")
                    }
                }
            }
            .padding()
        }
        .background(Color.scarecrowBackground.ignoresSafeArea())
        .navigationTitle("Recording")
        .navigationBarTitleDisplayMode(.inline)
        .task(id: recording.sessionID) {
            model.openSavedRecording(sessionID: recording.sessionID)
            await phoneResults.open(sessionID: recording.sessionID)
        }
        .onDisappear {
            phoneResults.close(sessionID: recording.sessionID)
            if model.savedRecordingDetailSessionID == recording.sessionID {
                model.closeSavedRecording()
            }
        }
        .accessibilityIdentifier("scarecrow.recording.detail.\(recording.sessionID)")
    }

    private func savedTranscriptLineRow(
        _ line: ScarecrowSavedTranscriptLine,
        sessionID: String,
        localSpeakerNumbers: [String: Int]
    ) -> some View {
        let isPreparing = model.savedLinePlayback.preparingLineID == line.id
        return ScarecrowSessionCard {
            HStack(alignment: .top, spacing: 12) {
                VStack(alignment: .leading, spacing: 4) {
                    Text(line.text)
                        .font(ScarecrowDesign.Typography.body)
                        .foregroundStyle(Color.scarecrowTextPrimary)
                        .frame(maxWidth: .infinity, alignment: .leading)
                    if let label = phoneResults.speakerLabel(sessionID: sessionID, entryID: line.id) {
                        Text(ScarecrowPhoneResultSpeakerDisplay.caption(
                            for: label.speaker,
                            localSpeakerNumbers: localSpeakerNumbers))
                            .font(.caption)
                            .foregroundStyle(Color.scarecrowTextSecondary)
                            .accessibilityIdentifier("scarecrow.recording.line.speaker.\(line.id)")
                    }
                    if !line.canSeek {
                        Text(line.seekability == .ambiguous
                             ? "Audio alignment unavailable"
                             : "No timed audio")
                            .font(.caption)
                            .foregroundStyle(Color.scarecrowTextMuted)
                    }
                }
                if line.canSeek {
                    Button {
                        if model.savedLinePlayback.playingLineID == line.id {
                            model.stopSavedLinePlayback()
                        } else {
                            model.playSavedLine(line)
                        }
                    } label: {
                        if isPreparing {
                            ProgressView()
                                .controlSize(.small)
                        } else {
                            Image(systemName: model.savedLinePlayback.playingLineID == line.id
                                  ? "stop.fill" : "play.fill")
                        }
                    }
                    .buttonStyle(.borderedProminent)
                    .tint(Color.scarecrowAccent)
                    .disabled(isPreparing)
                    .accessibilityLabel(isPreparing ? "Preparing audio" :
                        model.savedLinePlayback.playingLineID == line.id ? "Stop playback" : "Play transcript line")
                    .accessibilityIdentifier("scarecrow.recording.line.play.\(line.id)")
                }
            }
        }
        .accessibilityIdentifier("scarecrow.recording.line.\(line.id)")
    }

    private func savedPhoneResultSection(sessionID: String) -> some View {
        let snapshot = phoneResults.snapshots[sessionID]
        let isRefreshing = phoneResults.refreshingSessionIDs.contains(sessionID)
        return ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: 8) {
                Label("Mac results", systemImage: "text.magnifyingglass")
                    .font(ScarecrowDesign.Typography.section)
                    .foregroundStyle(Color.scarecrowTextPrimary)
                if let summary = snapshot?.content.summary {
                    Text(summary.text)
                        .font(ScarecrowDesign.Typography.body)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                        .accessibilityIdentifier("scarecrow.recording.results.summary.\(sessionID)")
                    if summary.currency == .stale {
                        Text("This summary may be out of date.")
                            .font(.caption)
                            .foregroundStyle(Color.scarecrowTextMuted)
                    }
                } else if snapshot == nil {
                    Text(!phoneResults.canRequestResult(sessionID: sessionID)
                         ? "Results appear after this recording reaches the paired Mac."
                         : isRefreshing ? "Checking the paired Mac…" : "Mac results have not arrived yet.")
                        .font(.caption)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                } else if snapshot?.content.labels.isEmpty == true {
                    Text("No summary or speaker labels are available.")
                        .font(.caption)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                }
                if let error = phoneResults.errors[sessionID] {
                    Text("Could not refresh: \(error)")
                        .font(.caption)
                        .foregroundStyle(Color.scarecrowTextMuted)
                        .accessibilityIdentifier("scarecrow.recording.results.error.\(sessionID)")
                }
                if phoneResults.canRequestResult(sessionID: sessionID) {
                    Button {
                        phoneResults.retry(sessionID: sessionID)
                    } label: {
                        Label(isRefreshing ? "Checking Mac…" : "Refresh Mac results", systemImage: "arrow.clockwise")
                    }
                    .buttonStyle(.bordered)
                    .disabled(isRefreshing || model.isDeliveringPending || model.pendingDeliveryCount > 0)
                    .accessibilityIdentifier("scarecrow.recording.results.refresh.\(sessionID)")
                }
            }
        }
        .accessibilityIdentifier("scarecrow.recording.results.\(sessionID)")
    }

}
