import SwiftUI
import ScarecrowShared

/// Inline, collapsible processing status never covers transcript or review controls.
struct ScarecrowProcessStepsOverlay: View {
    @ObservedObject var model: ScarecrowLocalRecorderViewModel
    /// The fallback caption, already gated by the capture view's condition.
    let progress: String?
    let reduceMotion: Bool
    @Binding var isHidden: Bool
    @State private var expanded = false
    /// Lands on the failed recording in Recordings, where it can be recovered.
    let onOpenRecording: () -> Void

    /// An interactive summary always owns the review surface. During Processing,
    /// an expired review also suppresses the overlay; after the run, failures stay visible.
    private var isVisible: Bool {
        guard !isHidden,
              model.pendingDecision?.kind.caseInsensitiveCompare("summary") != .orderedSame
        else { return false }
        if model.runtimeState == .processing {
            guard !model.reviewTimedOut else { return false }
            return !model.processingSteps.isEmpty || progress != nil
        }
        return model.processingSteps.contains { $0.state == .failed }
    }

    /// The runtime leaves Processing only on success, so a failed run is over
    /// once its recording is marked failed and every step has ended.
    private var runEnded: Bool {
        guard model.runtimeState == .processing else { return true }
        return model.failedRecordingAddress != nil
            && !model.processingSteps.contains { [.pending, .running, .waiting].contains($0.state) }
    }

    private var hasFailure: Bool { model.processingSteps.contains { $0.state == .failed } }

    /// A stale waiting step can outlive the decision acknowledgement. Keep
    /// activity visible through that gap until the next runtime stage arrives.
    private var isWorking: Bool {
        model.runtimeState == .processing && !runEnded
            && (model.pendingDecision == nil || model.reviewSubmission != nil)
    }

    var body: some View {
        if isVisible {
            DisclosureGroup(isExpanded: $expanded) {
                ScrollView {
                    ScarecrowProcessStepsPanel(
                        steps: model.processingSteps,
                        progress: progress,
                        reduceMotion: reduceMotion,
                        showsCloseButton: true,
                        onClose: { isHidden = true },
                        onOpenRecording: runEnded ? onOpenRecording : nil)
                }
                .frame(maxHeight: 160)
            } label: {
                HStack {
                    if isWorking {
                        ScarecrowMotifView(motif: .loadingWheatGrowth, size: 20,
                                           isDecorative: false, reduceMotionOverride: reduceMotion)
                        .accessibilityElement(children: .ignore)
                        .accessibilityLabel("Processing in progress")
                        .accessibilityIdentifier("scarecrow.processing.activity")
                    }
                    Text(model.pendingDecision == nil || isWorking ? "Processing" : "Waiting for your decision")
                    Spacer()
                    if let step = model.processingSteps.first(where: { $0.state == .running || $0.state == .waiting }) {
                        Text(step.step.title).foregroundStyle(Color.scarecrowTextSecondary)
                        if isWorking {
                            Text(ScarecrowProcessStepRow.elapsedLabel(step.elapsed))
                                .monospacedDigit()
                                .foregroundStyle(Color.scarecrowTextSecondary)
                                .accessibilityIdentifier("scarecrow.processing.elapsed")
                        }
                    }
                }
                .scarecrowFont(.caption)
            }
            .accessibilityIdentifier("scarecrow.processing.panel")
            // Steps are open while work runs so activity stays visible; a
            // pending decision collapses them to keep review clear, and they
            // reopen once it is answered.
            .onAppear { expanded = model.pendingDecision == nil || hasFailure }
            .onChange(of: hasFailure) { _, failed in
                if failed { expanded = true }
            }
            .onChange(of: model.pendingDecision?.id) { _, id in expanded = id == nil || hasFailure }

        }
    }
}

/// The panel itself: title, the ordered step list, and the fallback caption a
/// run shows before its first step report.
struct ScarecrowProcessStepsPanel: View {
    let steps: [ScarecrowProcessingStep]
    let progress: String?
    let reduceMotion: Bool
    let showsCloseButton: Bool
    let onClose: () -> Void
    /// Offered once the run is over and a step failed; nil hides the action.
    var onOpenRecording: (() -> Void)?

    private var showsFailureAction: Bool {
        onOpenRecording != nil && steps.contains { $0.state == .failed }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            HStack(spacing: ScarecrowDesign.Spacing.s) {
                Text("Processing")
                    .scarecrowFont(ScarecrowFont.label)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                Spacer(minLength: 0)
                if showsCloseButton {
                    Button(action: onClose) {
                        Image(systemName: "xmark")
                            .scarecrowFont(ScarecrowFont.label)
                            .foregroundStyle(Color.scarecrowTextSecondary)
                            .frame(
                                width: ScarecrowDesign.Metrics.minimumHitTarget,
                                height: ScarecrowDesign.Metrics.minimumHitTarget)
                            .contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .help("Hide processing steps")
                    .accessibilityLabel("Hide processing steps")
                    .accessibilityIdentifier("scarecrow.processing.panel.close")
                }
            }
            if !steps.isEmpty {
                ScarecrowProcessStepsView(steps: steps, reduceMotion: reduceMotion)
            }
            if let progress {
                HStack(spacing: ScarecrowDesign.Spacing.xs) {
                    ScarecrowMotifView(motif: .loadingWheatGrowth, size: 20, isDecorative: true)
                    Text(progress).scarecrowFont(.caption)
                }
                .accessibilityIdentifier("scarecrow.processing.progress")
            }
            if showsFailureAction, let onOpenRecording {
                Text("Processing stopped early. Your recording is kept and can be finished from Recordings.")
                    .scarecrowFont(.caption)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .fixedSize(horizontal: false, vertical: true)
                Button("Open in Recordings", action: onOpenRecording)
                    .buttonStyle(ScarecrowMacActionButtonStyle(emphasis: .prominent))
                    .accessibilityIdentifier("scarecrow.processing.open-recording")
            }
        }
        .padding(ScarecrowDesign.Spacing.m)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(
            Color.scarecrowSurface,
            in: RoundedRectangle(cornerRadius: CGFloat(ScarecrowDesign.Metrics.cardCornerRadius)))
        .overlay(
            RoundedRectangle(cornerRadius: CGFloat(ScarecrowDesign.Metrics.cardCornerRadius))
                .stroke(Color.scarecrowBorder, lineWidth: 1))
        .shadow(color: Color.black.opacity(0.35), radius: 12, y: 6)
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("scarecrow.processing.details")
    }
}
