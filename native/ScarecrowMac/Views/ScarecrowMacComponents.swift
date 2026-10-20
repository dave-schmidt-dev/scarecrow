import AppKit
import AVFAudio
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import ScarecrowShared

/// The Mac app's action buttons. AppKit's `.borderedProminent` and `.bordered`
/// paint the *system* accent, which lands as blue inside a warm palette, so
/// every deliberate control uses this style instead.
struct ScarecrowMacActionButtonStyle: ButtonStyle {
    enum Emphasis {
        /// The one affirmative action in a rail.
        case prominent
        /// A secondary action that must stay legible but not compete.
        case standard
        /// An action that discards work.
        case destructive
    }

    var emphasis: Emphasis = .standard
    @Environment(\.isEnabled) private var isEnabled

    func makeBody(configuration: Configuration) -> some View {
        let background: Color
        let foreground: Color
        switch emphasis {
        case .prominent:
            background = Color.scarecrowAccent
            foreground = Color.scarecrowAccentInk
        case .standard:
            background = Color.scarecrowSurface
            foreground = Color.scarecrowTextPrimary
        case .destructive:
            background = Color.scarecrowSurface
            foreground = Color.scarecrowError
        }
        let border: Color = emphasis == .prominent ? Color.scarecrowAccent : Color.scarecrowControlBorder
        return configuration.label
            .scarecrowFont(ScarecrowFont.label)
            .padding(.horizontal, ScarecrowDesign.Spacing.m)
            .padding(.vertical, ScarecrowDesign.Spacing.s)
            .frame(minHeight: ScarecrowDesign.Metrics.minimumHitTarget)
            .background(
                RoundedRectangle(
                    cornerRadius: ScarecrowDesign.Metrics.controlCornerRadius,
                    style: .continuous
                )
                .fill(isEnabled ? background : Color.scarecrowDisabledBackground)
                .overlay(
                    RoundedRectangle(
                        cornerRadius: ScarecrowDesign.Metrics.controlCornerRadius,
                        style: .continuous
                    )
                    .strokeBorder(isEnabled ? border : Color.scarecrowBorder)
                )
            )
            .foregroundStyle(isEnabled ? foreground : Color.scarecrowDisabledForeground)
            .opacity(configuration.isPressed ? 0.75 : 1)
            .contentShape(Rectangle())
    }
}

/// Artifact chips on a recording row. SwiftUI's link button style and a bare
/// `Link` both paint the system accent, which is the one colour the warm
/// palette does not contain. The chip keeps link affordance -- accent text,
/// underline on hover -- without the blue.
struct ScarecrowMacArtifactChipStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        Chip(configuration: configuration)
    }

    /// The hover state lives in a real `View`. A `ButtonStyle` is not part of
    /// the view graph, so `@State` declared on the style itself has no storage
    /// to attach to and the hover never redraws.
    private struct Chip: View {
        let configuration: Configuration
        @State private var isHovering = false

        var body: some View {
            configuration.label
                .scarecrowFont(.system(.caption, design: .default, weight: .medium))
                .foregroundStyle(Color.scarecrowAccent)
                .underline(isHovering)
                .opacity(configuration.isPressed ? 0.6 : 1)
                .onHover { isHovering = $0 }
        }
    }
}

/// Settings detail rows share one label column so values line up down the
/// card. A bare `LabeledContent` outside a `Form` lets every row negotiate its
/// own gutter, which is why the device and library fields never aligned.
struct ScarecrowSettingsRowStyle: LabeledContentStyle {
    static let labelColumnWidth: CGFloat = 132

    func makeBody(configuration: Configuration) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: ScarecrowDesign.Spacing.m) {
            configuration.label
                .scarecrowFont(ScarecrowFont.label)
                .foregroundStyle(Color.scarecrowTextMuted)
                .frame(width: Self.labelColumnWidth, alignment: .leading)
            configuration.content
                .scarecrowFont(ScarecrowFont.body)
                .foregroundStyle(Color.scarecrowTextPrimary)
                .frame(maxWidth: .infinity, alignment: .leading)
        }
    }
}

struct ScarecrowMacAccessRow: View {
    let label: String
    let detail: String
    let symbolName: String
    let identifier: String

    var body: some View {
        HStack(alignment: .top, spacing: ScarecrowDesign.Spacing.m) {
            Image(systemName: symbolName)
                .foregroundStyle(Color.scarecrowAccent)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.xs) {
                Text(label)
                    .scarecrowFont(ScarecrowFont.label)
                    .foregroundStyle(Color.scarecrowTextSecondary)
                Text(detail)
                    .scarecrowFont(ScarecrowFont.body)
                    .foregroundStyle(Color.scarecrowTextPrimary)
            }
            Spacer(minLength: 0)
        }
        .accessibilityElement(children: .combine)
        .accessibilityIdentifier(identifier)
        .accessibilityLabel(label)
        .accessibilityValue(detail)
    }
}

struct ScarecrowMacArtifactViewerSelection: Identifiable {
    let artifact: ScarecrowMacRecordingRow.Artifact

    var id: String { "\(artifact.kind.rawValue):\(artifact.url.path)" }
}

struct ScarecrowSummaryMarkdownView: View {
    let blocks: [ScarecrowSummaryMarkdownBlock]

    init(markdown: String) {
        blocks = ScarecrowSummaryMarkdown.blocks(from: markdown)
    }

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.m) {
            ForEach(Array(blocks.enumerated()), id: \.offset) { _, block in
                switch block {
                case .heading(let level, let text):
                    inlineText(text)
                        .scarecrowFont(headingFont(level))
                case .paragraph(let text):
                    inlineText(text)
                        .scarecrowFont(ScarecrowFont.body)
                case .unorderedList(let items):
                    list(items, ordered: false)
                case .orderedList(let items):
                    list(items, ordered: true)
                case .code(_, let text):
                    Text(text)
                        .scarecrowFont(.body.monospaced())
                        .padding(10)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(Color.scarecrowSurface)
                        .clipShape(RoundedRectangle(cornerRadius: 8))
                case .plain(let text):
                    Text(text)
                        .scarecrowFont(ScarecrowFont.body)
                }
            }
        }
        .foregroundStyle(Color.scarecrowTextPrimary)
        .textSelection(.enabled)
        .frame(maxWidth: .infinity, alignment: .topLeading)
    }

    @ViewBuilder
    private func inlineText(_ text: String) -> some View {
        if let attributed = ScarecrowSummaryMarkdown.inlineAttributedString(text) {
            Text(attributed)
        } else {
            Text(text)
        }
    }

    @ViewBuilder
    private func list(_ items: [String], ordered: Bool) -> some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.s) {
            ForEach(Array(items.enumerated()), id: \.offset) { index, item in
                HStack(alignment: .firstTextBaseline, spacing: ScarecrowDesign.Spacing.s) {
                    Text(ordered ? "\(index + 1)." : "•")
                        .foregroundStyle(Color.scarecrowTextSecondary)
                    inlineText(item)
                        .scarecrowFont(ScarecrowFont.body)
                }
            }
        }
    }

    private func headingFont(_ level: Int) -> ScarecrowFont {
        switch level {
        case 1: .title.weight(.bold)
        case 2: .title2.weight(.semibold)
        case 3: .title3.weight(.semibold)
        default: .headline
        }
    }
}

struct ScarecrowMacArtifactViewer: View {
    private enum LoadState {
        case loading
        case loaded(ScarecrowMacArtifactDocument)
        case failed(String)
    }

    let selection: ScarecrowMacArtifactViewerSelection
    let loader: ScarecrowMacArtifactLoader
    @Environment(\.dismiss) private var dismiss
    @State private var loadState: LoadState = .loading

    var body: some View {
        VStack(alignment: .leading, spacing: ScarecrowDesign.Spacing.l) {
            Text(selection.artifact.kind.rawValue.capitalized)
                .scarecrowFont(.title2.weight(.semibold))
            Group {
                switch loadState {
                case .loading:
                    Label {
                        Text("Loading \(selection.artifact.kind.rawValue)…")
                    } icon: {
                        ScarecrowMotifView(motif: .loadingWheatGrowth, size: 64, isDecorative: true)
                    }
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                case .loaded(let document):
                    ScrollView {
                        if document.kind == .transcript {
                            Text(document.text)
                                .scarecrowFont(.body.monospaced())
                                .foregroundStyle(Color.scarecrowTextPrimary)
                                .textSelection(.enabled)
                                .frame(maxWidth: .infinity, alignment: .topLeading)
                        } else {
                            ScarecrowSummaryMarkdownView(markdown: document.text)
                        }
                    }
                    .accessibilityIdentifier("scarecrow.artifact-viewer.content")
                case .failed(let message):
                    ScarecrowSessionCard {
                        Label(message, systemImage: "exclamationmark.triangle")
                            .foregroundStyle(Color.scarecrowError)
                            .frame(maxWidth: .infinity, alignment: .leading)
                    }
                    .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .top)
                    .accessibilityIdentifier("scarecrow.artifact-viewer.error")
                }
            }
            Divider()
            HStack {
                Spacer()
                Button("Done") { dismiss() }
                    .keyboardShortcut(.cancelAction)
                    .accessibilityIdentifier(
                        ScarecrowMacContentView.artifactViewerDismissIdentifier)
            }
            .accessibilityIdentifier(
                ScarecrowMacContentView.artifactViewerFooterIdentifier)
        }
        .padding(24)
        .frame(minWidth: 560, minHeight: 460)
        .background(Color.scarecrowBackground)
        .task(id: selection.id) {
            loadState = .loading
            do {
                loadState = .loaded(try await loader.load(selection.artifact))
            } catch {
                loadState = .failed(error.localizedDescription)
            }
        }
    }
}

/// What the capture ring does in the current runtime state.
///
/// Stop is deliberately absent. A recording ends by pausing first, then choosing
/// an explicit terminal action, rather than by a standalone Stop that competed
/// with Start for the same control.
public enum ScarecrowMacCaptureRingAction: Equatable, Sendable {
    case start
    case pause
    case resume

    public var title: String {
        switch self {
        case .start: "Start"
        case .pause: "Pause"
        case .resume: "Resume"
        }
    }

    public var symbolName: String {
        switch self {
        case .start: "record.circle"
        case .pause: "pause.fill"
        case .resume: "play.fill"
        }
    }

    public var accessibilityLabel: String {
        switch self {
        case .start: "Start recording"
        case .pause: "Pause recording"
        case .resume: "Resume recording"
        }
    }

    /// The capture rail retains one stable footprint across lifecycle states.
    public var controlDiameter: CGFloat { 92 }

    /// Resolves the ring's action from the capability flags the view model
    /// already publishes. `nil` means the ring is inert (for example while
    /// processing, where the rail owns the available actions, or while a Start
    /// is pending: the ring keeps its Start look and reads Starting…, but offers
    /// nothing until `canStart` allows it again).
    public static func resolve(
        canPause: Bool, canResume: Bool, canStart: Bool, isPausePending: Bool = false
    ) -> ScarecrowMacCaptureRingAction? {
        if canPause || isPausePending { return .pause }
        if canResume { return .resume }
        if canStart { return .start }
        return nil
    }
}

/// Pure presentation rules for the fixed-width microphone ladder.
public enum ScarecrowMacLevelMeterBehavior {
    public static let segmentCount = 12
    /// Segment fractions above these switch the ladder into caution and clip.
    public static let cautionFraction = 0.7
    public static let clipFraction = 0.85
    /// The gain label and ladder width, and the row's cap, at the default text size.
    public static let gaugeWidth: CGFloat = 184
    public static let gaugeMaxWidth: CGFloat = 280

    /// Larger text widens the gauge in step so its label never truncates;
    /// smaller text keeps the default ladder rather than shrinking it.
    public static func gaugeScale(textScale: CGFloat) -> CGFloat {
        max(1, textScale / ScarecrowMacTextSize.defaultChoice.scaleFactor)
    }

    /// A square-root curve makes ordinary speech levels visible without
    /// over-emphasizing the top of the meter.
    public static func scaledLevel(_ level: Double, muted: Bool = false) -> Double {
        guard !muted else { return 0 }
        let clamped = min(max(level, 0), 1)
        return clamped == 0 ? 0 : sqrt(clamped)
    }

    public static func litSegments(_ level: Double, muted: Bool = false) -> Int {
        Int((scaledLevel(level, muted: muted) * Double(segmentCount)).rounded(.up))
    }

    /// A peak marker is only valid while there is a current nonzero signal.
    /// This keeps silence visually silent even when the input settles at zero.
    public static func peakIndex(_ level: Double, muted: Bool = false) -> Int? {
        let scaled = scaledLevel(level, muted: muted)
        guard scaled > 0 else { return nil }
        return min(segmentCount - 1, Int((scaled * Double(segmentCount)).rounded(.up)) - 1)
    }

    /// The spoken reading names the band the top lit segment shows, so
    /// VoiceOver and the ladder's colors always agree.
    public static func accessibilityValue(_ level: Double, muted: Bool = false) -> String {
        guard !muted else { return "Muted" }
        let lit = litSegments(level)
        guard lit > 0 else { return "Silent" }
        let top = Double(lit) / Double(segmentCount)
        if top > clipFraction { return "Clipping" }
        if top > cautionFraction { return "Loud" }
        return "Normal"
    }
}
