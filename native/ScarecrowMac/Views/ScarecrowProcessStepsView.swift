import SwiftUI
import ScarecrowShared

/// The Process run as an ordered list: each step's state, its place in the run,
/// elapsed time, and a plain error when it failed. An approved motif marks the
/// running work while the scarecrow accompanies it; unassigned running work keeps
/// the native spinner. A step waiting on a decision pulses its symbol. Reduce
/// Motion keeps every mark still.
struct ScarecrowProcessStepsView: View {
    let steps: [ScarecrowProcessingStep]
    let reduceMotion: Bool

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
            ForEach(steps) { step in
                ScarecrowProcessStepRow(step: step, reduceMotion: reduceMotion)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .accessibilityElement(children: .contain)
        .accessibilityLabel("Processing steps")
        .accessibilityIdentifier("scarecrow.processing.steps")
    }
}

/// How a row draws its state. The row branches on these helpers, so tests that pin
/// them pin what is drawn.
enum ScarecrowProcessStepIndicator: Equatable {
    case spinner
    case symbol(String, pulses: Bool)
}

struct ScarecrowProcessStepRow: View {
    let step: ScarecrowProcessingStep
    let reduceMotion: Bool

    static let indicatorSize: CGFloat = 20

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: ScarecrowDesign.Spacing.s) {
                if step.state == .running, let motif = ScarecrowMotif.forProcessingStep(step.step) {
                    ScarecrowMotifView(motif: motif, size: Self.indicatorSize,
                                       isDecorative: true, reduceMotionOverride: reduceMotion)
                } else {
                    indicator
                        .frame(width: Self.indicatorSize, height: Self.indicatorSize)
                }
                Text(step.step.title)
                    .scarecrowFont(Self.isActive(step.state) ? ScarecrowFont.callout.weight(.semibold) : .callout)
                    .foregroundStyle(Self.isQuiet(step.state) ? Color.scarecrowTextSecondary : Color.scarecrowTextPrimary)
                    .lineLimit(1)
                if let motion = Self.mark(for: step.state, reduceMotion: reduceMotion) {
                    ScarecrowProcessMark(motion: motion)
                }
                Spacer(minLength: ScarecrowDesign.Spacing.s)
                Text(Self.meta(for: step))
                    .scarecrowFont(ScarecrowFont.caption.monospacedDigit())
                    .foregroundStyle(Color.scarecrowTextSecondary)
                    .lineLimit(1)
                    .fixedSize()
            }
            if let note = Self.note(for: step) {
                Text(note)
                    .scarecrowFont(.caption)
                    .foregroundStyle(step.state == .failed ? Color.scarecrowError : Color.scarecrowTextSecondary)
                    .fixedSize(horizontal: false, vertical: true)
                    .padding(.leading, Self.indicatorSize + ScarecrowDesign.Spacing.s)
                    .help(Self.errorClass(for: step) ?? "")
            }
        }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(Self.accessibilityLabel(for: step))
        .accessibilityIdentifier("scarecrow.processing.step.\(step.step.rawValue)")
    }

    @ViewBuilder
    private var indicator: some View {
        switch Self.indicator(for: step.state, reduceMotion: reduceMotion) {
        case .spinner:
            ProgressView()
                .controlSize(.small)
        case .symbol(let name, let pulses):
            Image(systemName: name)
                .foregroundStyle(Self.tint(for: step.state))
                .symbolEffect(.pulse, isActive: pulses)
        }
    }

    /// Fallback for steps without an approved motif: running spins and waiting pulses.
    static func indicator(for state: ScarecrowProcessingStep.State, reduceMotion: Bool) -> ScarecrowProcessStepIndicator {
        switch state {
        case .pending: return .symbol("circle", pulses: false)
        case .running: return reduceMotion ? .symbol("arrow.triangle.2.circlepath", pulses: false) : .spinner
        case .waiting: return .symbol("hand.raised.fill", pulses: !reduceMotion)
        case .done: return .symbol("checkmark.circle.fill", pulses: false)
        case .failed: return .symbol("xmark.octagon.fill", pulses: false)
        case .skipped: return .symbol("minus.circle", pulses: false)
        }
    }

    /// The scarecrow keeps the running step company and no other.
    static func mark(for state: ScarecrowProcessingStep.State, reduceMotion: Bool) -> ScarecrowProcessMark.Motion? {
        guard state == .running else { return nil }
        return reduceMotion ? .still : .sway
    }

    static func tint(for state: ScarecrowProcessingStep.State) -> Color {
        switch state {
        case .pending, .skipped: return .scarecrowTextMuted
        case .running, .waiting: return .scarecrowAccent
        case .done: return .scarecrowSuccess
        case .failed: return .scarecrowError
        }
    }

    private static func isActive(_ state: ScarecrowProcessingStep.State) -> Bool {
        state == .running || state == .waiting
    }

    private static func isQuiet(_ state: ScarecrowProcessingStep.State) -> Bool {
        state == .pending || state == .skipped
    }

    /// Elapsed time once the step has started, then its place in the run.
    static func meta(for step: ScarecrowProcessingStep) -> String {
        let position = "\(step.index) of \(step.total)"
        guard isActive(step.state) || step.elapsed > 0 else { return position }
        return "\(elapsedLabel(step.elapsed)) · \(position)"
    }

    static func elapsedLabel(_ seconds: Double) -> String {
        let whole = max(0, Int(seconds.rounded(.down)))
        guard whole >= 60 else { return "\(whole) s" }
        let hours = whole / 3600, minutes = whole / 60 % 60, rest = whole % 60
        return hours > 0
            ? String(format: "%d:%02d:%02d", hours, minutes, rest)
            : String(format: "%d:%02d", minutes, rest)
    }

    /// A failure reads in plain words, with the runtime's fixed reason phrase
    /// when it sent one; the exception class stays in the tooltip and the
    /// spoken label for a support question.
    static func note(for step: ScarecrowProcessingStep) -> String? {
        switch step.state {
        case .failed:
            return step.detail.isEmpty
                ? "This step didn’t finish"
                : "This step didn’t finish: \(step.detail)"
        case .waiting:
            return "Waiting for your decision"
        default:
            guard let first = step.detail.first else { return nil }
            return first.uppercased() + step.detail.dropFirst()
        }
    }

    static func accessibilityLabel(for step: ScarecrowProcessingStep) -> String {
        let state: String
        switch step.state {
        case .pending: state = "not started"
        case .running: state = "in progress"
        case .waiting: state = "waiting"
        case .done: state = "done"
        case .failed: state = "failed"
        case .skipped: state = "skipped"
        }
        var parts = ["\(step.step.title), step \(step.index) of \(step.total), \(state)"]
        if isActive(step.state) || step.elapsed > 0 { parts.append(elapsedLabel(step.elapsed)) }
        if let note = note(for: step) { parts.append(note) }
        if let error = errorClass(for: step) { parts.append(error) }
        return parts.joined(separator: ", ")
    }

    /// The failed step's exception class, without the step name the row
    /// already shows, or nil when the step has no error.
    static func errorClass(for step: ScarecrowProcessingStep) -> String? {
        guard step.state == .failed, let error = step.error, !error.isEmpty else { return nil }
        let suffix = " during \(step.step.rawValue)"
        return error.hasSuffix(suffix) ? String(error.dropLast(suffix.count)) : error
    }
}

/// The brand scarecrow beside the running step: a few degrees of sway about its
/// stake, then a small hop. Decorative only, so VoiceOver never reaches it.
struct ScarecrowProcessMark: View {
    enum Motion: Equatable { case sway, still }

    /// Distinct cases so the animator never mistakes one beat for another.
    enum Phase: CaseIterable {
        case rest, leanLeft, leanRight, leanLeftAgain, leanRightAgain, settle, hop

        var degrees: Double {
            switch self {
            case .leanLeft, .leanLeftAgain: return -5
            case .leanRight, .leanRightAgain: return 5
            case .rest, .settle, .hop: return 0
            }
        }

        var lift: CGFloat { self == .hop ? -3 : 0 }

        var animation: Animation {
            switch self {
            case .hop: return .easeOut(duration: 0.18)
            case .rest: return .spring(duration: 0.4, bounce: 0.55)
            case .settle: return .easeInOut(duration: 0.6)
            default: return .easeInOut(duration: 0.8)
            }
        }
    }

    let motion: Motion

    static let size: CGFloat = 18
    /// The foot of the stake in the BrandMark artwork (x 486-544, bottom 957 of 1024).
    static let stakeBase = UnitPoint(x: 0.5, y: 0.93)

    var body: some View {
        Group {
            switch motion {
            case .still:
                ScarecrowMark(size: Self.size)
            case .sway:
                PhaseAnimator(Phase.allCases) { phase in
                    ScarecrowMark(size: Self.size)
                        .rotationEffect(.degrees(phase.degrees), anchor: Self.stakeBase)
                        .offset(y: phase.lift)
                } animation: { phase in
                    phase.animation
                }
            }
        }
        .accessibilityHidden(true)
    }
}

extension ScarecrowProcessingStep.Step {
    /// Short plain names; the wire keys never reach the screen.
    var title: String {
        switch self {
        case .admission: return "Check recording"
        case .compress: return "Compress audio"
        case .diarize: return "Find speakers"
        case .speakerReview: return "Confirm speakers"
        case .generate: return "Write summary"
        case .review: return "Review summary"
        case .publish: return "Save recording"
        }
    }
}
