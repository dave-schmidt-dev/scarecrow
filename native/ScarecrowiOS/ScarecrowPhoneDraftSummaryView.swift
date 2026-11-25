import Foundation
import ScarecrowShared
import SwiftUI

public struct ScarecrowDraftSummaryProgress: Equatable, Sendable {
    public let completedChunks: Int
    public let totalChunks: Int
}

public enum ScarecrowDraftSummaryAvailability: Equatable, Sendable {
    case available
    case unavailable(String)
}

public enum ScarecrowPhoneDraftSummaryError: Error, LocalizedError, Equatable {
    case captureActive
    case incompleteRecording
    case transcriptUnavailable
    case transcriptTooLong
    case lineTooLong
    case invalidSelection
    case selectionEmpty
    case storage(String)
    case generationFailed

    public var errorDescription: String? {
        switch self {
        case .captureActive: return "Stop the current recording before generating a draft."
        case .incompleteRecording: return "A draft is available after the recording is complete."
        case .transcriptUnavailable: return "This transcript does not have complete, verified audio alignment."
        case .transcriptTooLong: return "This transcript is too long to review in one draft."
        case .lineTooLong: return "One transcript passage is too long to review safely."
        case .invalidSelection: return "The on-device model returned an invalid passage selection. Try again."
        case .selectionEmpty: return "The on-device model did not select any passages. Try again."
        case .storage: return "The iPhone draft could not be saved. Try again."
        case .generationFailed: return "The iPhone draft could not be generated. Try again."
        }
    }
}

public struct ScarecrowPhoneDraftSummarySection: View {
    @Environment(\.scenePhase) private var scenePhase
    @StateObject private var controller: ScarecrowPhoneDraftSummaryController
    private let detail: ScarecrowSavedRecordingDetail
    private let isCaptureActive: Bool
    private let shouldBlockGeneration: @MainActor () -> Bool

    public init(
        detail: ScarecrowSavedRecordingDetail,
        isCaptureActive: Bool,
        shouldBlockGeneration: @escaping @MainActor () -> Bool,
        controller: ScarecrowPhoneDraftSummaryController? = nil
    ) {
        self.detail = detail
        self.isCaptureActive = isCaptureActive
        self.shouldBlockGeneration = shouldBlockGeneration
        _controller = StateObject(wrappedValue: controller ?? ScarecrowPhoneDraftSummaryController())
    }

    public var body: some View {
        let excerpts = controller.draft?.excerpts(in: detail) ?? []
        ScarecrowSessionCard {
            VStack(alignment: .leading, spacing: 8) {
                Label("iPhone draft", systemImage: "text.quote")
                    .font(ScarecrowDesign.Typography.section)
                    .foregroundStyle(Color.scarecrowTextPrimary)
                if !excerpts.isEmpty {
                    Text("Selected passages")
                        .font(.caption)
                        .foregroundStyle(Color.scarecrowTextMuted)
                    ForEach(excerpts) { line in
                        Text(line.text)
                            .font(ScarecrowDesign.Typography.body)
                            .foregroundStyle(Color.scarecrowTextSecondary)
                            .accessibilityIdentifier("scarecrow.recording.draftSummary.excerpt.\(line.id)")
                    }
                }
                if controller.isGenerating {
                    ProgressView("Reviewing transcript passages")
                        .font(.caption)
                        .accessibilityIdentifier("scarecrow.recording.draftSummary.progress")
                    if let progress = controller.progress {
                        Text("Passage group \(min(progress.completedChunks + 1, progress.totalChunks)) of \(progress.totalChunks)")
                            .font(.caption)
                            .foregroundStyle(Color.scarecrowTextMuted)
                    }
                    Button("Cancel", action: controller.cancel)
                        .buttonStyle(.bordered)
                        .accessibilityIdentifier("scarecrow.recording.draftSummary.cancel")
                } else {
                    Button(excerpts.isEmpty ? "Generate draft" : "Regenerate draft") {
                        controller.generate(
                            detail: detail,
                            isCaptureActive: isCaptureActive,
                            shouldBlockGeneration: shouldBlockGeneration)
                    }
                    .buttonStyle(.borderedProminent)
                    .tint(Color.scarecrowAccent)
                    .disabled(isCaptureActive || !ScarecrowPhoneDraftSummaryEngine.isEligible(detail))
                    .accessibilityIdentifier("scarecrow.recording.draftSummary.generate")
                }
                if let message = controller.unavailableMessage {
                    Text(message)
                        .font(.caption)
                        .foregroundStyle(Color.scarecrowTextSecondary)
                        .accessibilityIdentifier("scarecrow.recording.draftSummary.unavailable")
                }
                if let message = controller.errorMessage {
                    Text(message)
                        .font(.caption)
                        .foregroundStyle(Color.scarecrowError)
                        .accessibilityIdentifier("scarecrow.recording.draftSummary.error")
                }
                if !ScarecrowPhoneDraftSummaryEngine.isEligible(detail) && !detail.isIncomplete {
                    Text(ScarecrowPhoneDraftSummaryError.transcriptUnavailable.localizedDescription)
                        .font(.caption)
                        .foregroundStyle(Color.scarecrowTextMuted)
                } else if detail.isIncomplete {
                    Text(ScarecrowPhoneDraftSummaryError.incompleteRecording.localizedDescription)
                        .font(.caption)
                        .foregroundStyle(Color.scarecrowTextMuted)
                }
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.recording.draftSummary")
        .onAppear { controller.load(detail: detail) }
        .onChange(of: detail) { _, updated in controller.load(detail: updated) }
        .onChange(of: isCaptureActive) { _, active in
            if active { controller.cancel() }
        }
        .onChange(of: scenePhase) { _, phase in
            if phase != .active { controller.cancel() }
        }
        .onDisappear { controller.close() }
    }
}
