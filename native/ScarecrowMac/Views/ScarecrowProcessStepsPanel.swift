import SwiftUI
import ScarecrowShared

/// The Process run as a floating panel over the transcript/review region.
///
/// It is an overlay, so it never participates in layout: the control card does
/// not grow and the transcript below it does not jump when the run starts. The
/// panel shows its list and fallback caption with the conditions the capture
/// card used to own; after the run ends it stays only while a step carries a
/// failure, and its close button retires it until the next run.
struct ScarecrowProcessStepsOverlay: View {
    @ObservedObject var model: ScarecrowLocalRecorderViewModel
    /// The fallback caption, already gated by the capture view's condition.
    let progress: String?
    let reduceMotion: Bool
    @Binding var isHidden: Bool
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

    var body: some View {
        if isVisible {
            GeometryReader { geometry in
                ScarecrowProcessStepsPanel(
                    steps: model.processingSteps,
                    progress: progress,
                    reduceMotion: reduceMotion,
                    showsCloseButton: runEnded,
                    onClose: { isHidden = true },
                    onOpenRecording: runEnded ? onOpenRecording : nil)
                    .frame(width: ScarecrowProcessStepsPanel.resolvedWidth(
                        regionWidth: geometry.size.width))
                    .padding(ScarecrowDesign.Spacing.m)
                    .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topTrailing)
            }
        }
    }
}

/// The panel itself: title, the ordered step list, and the fallback caption a
/// run shows before its first step report.
struct ScarecrowProcessStepsPanel: View {
    /// The fixed width; the caller narrows it when the region is narrower.
    static let preferredWidth: CGFloat = 340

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

    /// The panel's width inside `regionWidth` after the inset on both edges:
    /// never wider than the fixed width, never wider than the room available.
    static func resolvedWidth(regionWidth: CGFloat) -> CGFloat {
        max(0, min(preferredWidth, regionWidth - 2 * CGFloat(ScarecrowDesign.Spacing.m)))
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
        .accessibilityIdentifier("scarecrow.processing.panel")
    }
}
