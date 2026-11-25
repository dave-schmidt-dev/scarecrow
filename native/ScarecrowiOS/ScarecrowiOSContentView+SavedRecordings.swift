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
                    ScarecrowPhoneDraftSummarySection(
                        detail: detail,
                        isCaptureActive: blocksSavedDraftGeneration,
                        shouldBlockGeneration: {
                            blocksSavedDraftGeneration || model.savedRecordingDetail != detail
                        })
                    ScarecrowSavedRecordingParticipantsView(
                        detail: detail,
                        phoneResults: phoneResults,
                        model: model)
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

    private var blocksSavedDraftGeneration: Bool {
        model.captureState == .recording || model.isRecordingPaused ||
            model.isClosingCapture || startControlPolicy.isPending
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
