import Foundation
#if canImport(SwiftUI)
import SwiftUI
#endif

/// Scarecrow design tokens and palette shared across iOS and macOS platforms.
public enum ScarecrowDesign: Sendable {
    /// The ordered Settings composition shared by both native apps.
    public enum SettingsCard: CaseIterable, Identifiable, Sendable {
        case deviceAndTransfer
        case recordings
        case access

        public var id: String { title }

        public var title: String {
            switch self {
            case .deviceAndTransfer: return "Device & transfer"
            case .recordings: return "Recordings"
            case .access: return "Access"
            }
        }

        public var symbolName: String {
            switch self {
            case .deviceAndTransfer: return "arrow.left.arrow.right.circle"
            case .recordings: return "tray.full"
            case .access: return "checkmark.shield"
            }
        }
    }

    public static let settingsCards = SettingsCard.allCases

    /// The shared information architecture for both native shells.
    public enum Destination: String, CaseIterable, Identifiable, Sendable {
        case capture
        case recordings
        case settings

        public var id: String { rawValue }
        public var title: String { rawValue.capitalized }
        public var navigationIdentifier: String { "scarecrow.nav.\(rawValue)" }
        public var pageIdentifier: String { "scarecrow.page.\(rawValue)" }

        public var symbolName: String {
            switch self {
            case .capture: return "waveform"
            case .recordings: return "tray.full"
            case .settings: return "gearshape"
            }
        }
    }

    public enum Colors: Sendable {
        // Dark is the native product default. Keep these semantic names in one
        // module so iOS and macOS cannot drift into separate palettes.
        public static let backgroundHex = "#17191c"
        public static let surfaceHex = "#232529"
        public static let cardHex = surfaceHex
        public static let primaryTextHex = "#e9e7e2"
        public static let secondaryTextHex = "#a7a6a2"
        public static let mutedTextHex = "#919398"
        public static let borderHex = "#36393e"
        /// Outline of an interactive control or input. Dividers and card edges are
        /// decorative and keep `border`; a control's boundary must stay visible, so
        /// this holds 3:1 against the background and the surface (WCAG 1.4.11).
        public static let controlBorderHex = "#6e7177"
        public static let accentHex = "#daa520"
        public static let accentStrongHex = "#e8c84a"
        public static let accentInkHex = "#100d0a"
        public static let recordingHex = "#db7059"
        public static let successHex = "#8cb055"
        public static let warningHex = "#da9236"
        public static let errorHex = "#e08872"
        public static let infoHex = "#5b94bf"
        public static let disabledForegroundHex = "#777a80"
        public static let disabledBackgroundHex = "#2b2d32"
        public static let textHex = primaryTextHex

        public static let backgroundRGB = (r: 0x17 / 255.0, g: 0x19 / 255.0, b: 0x1c / 255.0)
        public static let surfaceRGB = (r: 0x23 / 255.0, g: 0x25 / 255.0, b: 0x29 / 255.0)
        public static let cardRGB = surfaceRGB
        public static let primaryTextRGB = (r: 0xe9 / 255.0, g: 0xe7 / 255.0, b: 0xe2 / 255.0)
        public static let secondaryTextRGB = (r: 0xa7 / 255.0, g: 0xa6 / 255.0, b: 0xa2 / 255.0)
        public static let mutedTextRGB = (r: 0x91 / 255.0, g: 0x93 / 255.0, b: 0x98 / 255.0)
        public static let borderRGB = (r: 0x36 / 255.0, g: 0x39 / 255.0, b: 0x3e / 255.0)
        public static let controlBorderRGB = (r: 0x6e / 255.0, g: 0x71 / 255.0, b: 0x77 / 255.0)
        public static let accentRGB = (r: 0xda / 255.0, g: 0xa5 / 255.0, b: 0x20 / 255.0)
        public static let accentStrongRGB = (r: 0xe8 / 255.0, g: 0xc8 / 255.0, b: 0x4a / 255.0)
        public static let accentInkRGB = (r: 0x10 / 255.0, g: 0x0d / 255.0, b: 0x0a / 255.0)
        public static let recordingRGB = (r: 0xdb / 255.0, g: 0x70 / 255.0, b: 0x59 / 255.0)
        public static let successRGB = (r: 0x8c / 255.0, g: 0xb0 / 255.0, b: 0x55 / 255.0)
        public static let warningRGB = (r: 0xda / 255.0, g: 0x92 / 255.0, b: 0x36 / 255.0)
        public static let errorRGB = (r: 0xe0 / 255.0, g: 0x88 / 255.0, b: 0x72 / 255.0)
        public static let infoRGB = (r: 0x5b / 255.0, g: 0x94 / 255.0, b: 0xbf / 255.0)
        public static let disabledForegroundRGB = (r: 0x77 / 255.0, g: 0x7a / 255.0, b: 0x80 / 255.0)
        public static let disabledBackgroundRGB = (r: 0x2b / 255.0, g: 0x2d / 255.0, b: 0x32 / 255.0)
        public static let textRGB = primaryTextRGB
    }

    /// The only vertical/horizontal rhythm either shell may use. Layout code
    /// that invents its own number breaks the rhythm everywhere else, so these
    /// are the whole vocabulary: there is deliberately no 1/3/5/7/14/18.
    public enum Spacing: Sendable {
        /// Hairline separation inside a single control (4pt).
        public static let xs: Double = 4.0
        /// Related elements in one row or stack (8pt).
        public static let s: Double = 8.0
        /// Default gap between sibling elements (12pt).
        public static let m: Double = 12.0
        /// Separation between groups inside a card (16pt).
        public static let l: Double = 16.0
        /// Separation between cards or major sections (24pt).
        public static let xl: Double = 24.0
        /// Page-level breathing room (32pt).
        public static let xxl: Double = 32.0
    }

    public enum Metrics: Sendable {
        public static let cardCornerRadius: Double = 12.0
        public static let buttonCornerRadius: Double = 6.0
        public static let controlCornerRadius: Double = 8.0
        public static let standardPadding: Double = 16.0
        public static let ringLineWidth: Double = 16.0
        public static let minimumHitTarget: Double = 44.0
        /// iOS capture-ring diameters. The Mac shell sizes its own ring against a
        /// desktop toolbar rather than a thumb, so it does not read these; see
        /// `recordingControl(accessibilityIdentifier:)` in ScarecrowMacContentView+Capture.swift.
        public static let idleCaptureControlDiameter: Double = 152.0
        public static let recordingCaptureControlDiameter: Double = 72.0
    }

    /// The words used by both native shells for a signal's visible state.
    /// Color is supporting information only; every state has a text label.
    public enum FieldSignalState: String, CaseIterable, Sendable {
        case idle
        case recording
        case paused
        case processing
        case pending
        case degraded
        case interrupted
        case error

        public var label: String { rawValue.uppercased() }

        public var title: String {
            switch self {
            case .idle: return "Ready"
            case .recording: return "Recording"
            case .paused: return "Paused"
            case .processing: return "Processing"
            case .pending: return "Pending"
            case .degraded: return "Degraded"
            case .interrupted: return "Interrupted"
            case .error: return "Error"
            }
        }

        public var symbolName: String {
            switch self {
            case .idle: return "waveform"
            case .recording: return "waveform.circle.fill"
            case .paused: return "pause.circle.fill"
            case .processing: return "arrow.triangle.2.circlepath"
            case .pending: return "clock"
            case .degraded: return "exclamationmark.triangle"
            case .interrupted: return "bolt.horizontal.circle"
            case .error: return "xmark.octagon"
            }
        }

        public var defaultDetail: String {
            switch self {
            case .idle: return "Waiting for a recording"
            case .recording: return "Microphone is live"
            case .paused: return "Recording is paused"
            case .processing: return "Preparing this session"
            case .pending: return "Waiting for sync"
            case .degraded: return "Working with reduced capability"
            case .interrupted: return "Waiting to reconnect"
            case .error: return "Action is required"
            }
        }
    }

    /// The complete fixture set required by the Field Signal contract.
    public static let fieldSignalFixtures: [FieldSignalState] = FieldSignalState.allCases

    #if canImport(SwiftUI)
    /// Motion that honors the system Reduce Motion setting. Every animation in
    /// either shell passes through here, so one rule decides when the UI holds still.
    public enum Motion: Sendable {
        /// The animation to run, or `nil` (an instant change) when Reduce Motion is on.
        public static func animation(_ animation: Animation, reduceMotion: Bool) -> Animation? {
            reduceMotion ? nil : animation
        }

        /// Sidebar width changes: the toggle (0.22 s), and the snap after a drag (0.16 s).
        public static func sidebar(reduceMotion: Bool, snap: Bool = false) -> Animation? {
            animation(.easeInOut(duration: snap ? 0.16 : 0.22), reduceMotion: reduceMotion)
        }
    }

    public enum Typography {
        public static let display = Font.system(.largeTitle, design: .default, weight: .semibold)
        public static let section = Font.system(.title3, design: .default, weight: .semibold)
        public static let body = Font.system(.body, design: .default, weight: .regular)
        public static let eyebrow = Font.system(.caption, design: .monospaced, weight: .bold)
        public static let metric = Font.system(.largeTitle, design: .monospaced, weight: .medium)
        /// A running metric shown inline in a control strip rather than as a
        /// hero number. Monospaced so digits do not reflow while they tick.
        public static let metricInline = Font.system(.headline, design: .monospaced, weight: .semibold)
        /// The name under an icon control, or a field label beside a value.
        public static let label = Font.system(.subheadline, design: .default, weight: .medium)
        /// Supporting text that must not compete with `body`.
        public static let caption = Font.system(.caption, design: .default, weight: .regular)
    }
    #endif
}

#if canImport(SwiftUI)
public extension Color {
    /// Speaker badge inks, in snapshot `color_index` order. The app is dark-only, so every ink is
    /// held to a 4.5:1 contrast ratio on its own 12% badge over the background and surface
    /// (see `testSpeakerBadgeContrastOnActualOpaqueCaptureBackground`), and no two inks sit
    /// closer than a CIE76 distance of about 20.
    static let scarecrowSpeakerPalette = [
        Color(red: 0.56, green: 0.73, blue: 0.59),
        Color(red: 0.82, green: 0.55, blue: 0.52),
        Color(red: 0.71, green: 0.61, blue: 0.80),
        Color(red: 0.40, green: 0.76, blue: 0.78),
        Color(red: 0.88, green: 0.76, blue: 0.46),
        Color(red: 0.45, green: 0.62, blue: 0.93),
        Color(red: 0.90, green: 0.58, blue: 0.76),
        Color(red: 0.74, green: 0.80, blue: 0.42)
    ]
    /// Badge ink for a line with no identified speaker.
    static let scarecrowSpeakerNeutral = Color.scarecrowTextSecondary

    /// The badge ink for a snapshot `color_index`; an index past the palette wraps, a negative one
    /// counts from the end, so every index maps to a color.
    static func scarecrowSpeakerColor(index: Int) -> Color {
        let count = scarecrowSpeakerPalette.count
        return scarecrowSpeakerPalette[((index % count) + count) % count]
    }

    /// Fallback badge ink when a speaker has no snapshot index: stable per name, not unique.
    static func scarecrowSpeakerColor(forName name: String) -> Color {
        let count = scarecrowSpeakerPalette.count
        return scarecrowSpeakerPalette[name.unicodeScalars.reduce(0) { ($0 + Int($1.value)) % count }]
    }
    static let scarecrowMicrophone = Color(red: 0.48, green: 0.65, blue: 0.79)

    static let scarecrowBackground = Color(
        red: ScarecrowDesign.Colors.backgroundRGB.r,
        green: ScarecrowDesign.Colors.backgroundRGB.g,
        blue: ScarecrowDesign.Colors.backgroundRGB.b
    )
    static let scarecrowSurface = Color(
        red: ScarecrowDesign.Colors.surfaceRGB.r,
        green: ScarecrowDesign.Colors.surfaceRGB.g,
        blue: ScarecrowDesign.Colors.surfaceRGB.b
    )
    static let scarecrowTextPrimary = Color(
        red: ScarecrowDesign.Colors.primaryTextRGB.r,
        green: ScarecrowDesign.Colors.primaryTextRGB.g,
        blue: ScarecrowDesign.Colors.primaryTextRGB.b
    )
    static let scarecrowTextSecondary = Color(
        red: ScarecrowDesign.Colors.secondaryTextRGB.r,
        green: ScarecrowDesign.Colors.secondaryTextRGB.g,
        blue: ScarecrowDesign.Colors.secondaryTextRGB.b
    )
    static let scarecrowTextMuted = Color(
        red: ScarecrowDesign.Colors.mutedTextRGB.r,
        green: ScarecrowDesign.Colors.mutedTextRGB.g,
        blue: ScarecrowDesign.Colors.mutedTextRGB.b
    )
    static let scarecrowBorder = Color(
        red: ScarecrowDesign.Colors.borderRGB.r,
        green: ScarecrowDesign.Colors.borderRGB.g,
        blue: ScarecrowDesign.Colors.borderRGB.b
    )
    /// Outline of an interactive control or input; see `Colors.controlBorderHex`.
    static let scarecrowControlBorder = Color(
        red: ScarecrowDesign.Colors.controlBorderRGB.r,
        green: ScarecrowDesign.Colors.controlBorderRGB.g,
        blue: ScarecrowDesign.Colors.controlBorderRGB.b
    )
    static let scarecrowAccent = Color(
        red: ScarecrowDesign.Colors.accentRGB.r,
        green: ScarecrowDesign.Colors.accentRGB.g,
        blue: ScarecrowDesign.Colors.accentRGB.b
    )
    static let scarecrowAccentStrong = Color(
        red: ScarecrowDesign.Colors.accentStrongRGB.r,
        green: ScarecrowDesign.Colors.accentStrongRGB.g,
        blue: ScarecrowDesign.Colors.accentStrongRGB.b
    )
    static let scarecrowAccentInk = Color(
        red: ScarecrowDesign.Colors.accentInkRGB.r,
        green: ScarecrowDesign.Colors.accentInkRGB.g,
        blue: ScarecrowDesign.Colors.accentInkRGB.b
    )
    static let scarecrowRecording = Color(
        red: ScarecrowDesign.Colors.recordingRGB.r,
        green: ScarecrowDesign.Colors.recordingRGB.g,
        blue: ScarecrowDesign.Colors.recordingRGB.b
    )
    static let scarecrowSuccess = Color(
        red: ScarecrowDesign.Colors.successRGB.r,
        green: ScarecrowDesign.Colors.successRGB.g,
        blue: ScarecrowDesign.Colors.successRGB.b
    )
    static let scarecrowWarning = Color(
        red: ScarecrowDesign.Colors.warningRGB.r,
        green: ScarecrowDesign.Colors.warningRGB.g,
        blue: ScarecrowDesign.Colors.warningRGB.b
    )
    static let scarecrowError = Color(
        red: ScarecrowDesign.Colors.errorRGB.r,
        green: ScarecrowDesign.Colors.errorRGB.g,
        blue: ScarecrowDesign.Colors.errorRGB.b
    )
    static let scarecrowInfo = Color(
        red: ScarecrowDesign.Colors.infoRGB.r,
        green: ScarecrowDesign.Colors.infoRGB.g,
        blue: ScarecrowDesign.Colors.infoRGB.b
    )
    static let scarecrowDisabledForeground = Color(
        red: ScarecrowDesign.Colors.disabledForegroundRGB.r,
        green: ScarecrowDesign.Colors.disabledForegroundRGB.g,
        blue: ScarecrowDesign.Colors.disabledForegroundRGB.b
    )
    static let scarecrowDisabledBackground = Color(
        red: ScarecrowDesign.Colors.disabledBackgroundRGB.r,
        green: ScarecrowDesign.Colors.disabledBackgroundRGB.g,
        blue: ScarecrowDesign.Colors.disabledBackgroundRGB.b
    )

    // Compatibility aliases for the recovered native feature overlay. New UI
    // should use the semantic names above.
    static let scarecrowSharedBackground = scarecrowBackground
    static let scarecrowSharedCard = scarecrowSurface
    static let scarecrowSharedBorder = scarecrowBorder
    static let scarecrowSharedAccent = scarecrowAccent
    static let scarecrowSharedSuccess = scarecrowSuccess
    static let scarecrowSharedText = scarecrowTextPrimary
    static let scarecrowSharedError = scarecrowError
}

/// A small, platform-neutral mark for the app's field observer identity.
public struct ScarecrowMark: View {
    public let size: CGFloat

    public init(size: CGFloat = 42) {
        self.size = size
    }

    public var body: some View {
        Image("BrandMark", bundle: .main)
            .resizable()
            .scaledToFit()
        .frame(width: size, height: size)
        .accessibilityHidden(true)
    }
}

/// A reusable status rail. The label and detail are deliberately visible so
/// state remains understandable without relying on tint or icon shape.
public struct ScarecrowFieldSignalRail: View {
    public let state: ScarecrowDesign.FieldSignalState
    public let detail: String
    public let accessibilityIdentifier: String

    public init(
        state: ScarecrowDesign.FieldSignalState,
        detail: String? = nil,
        accessibilityIdentifier: String = "scarecrow.fieldSignal"
    ) {
        self.state = state
        self.detail = detail ?? state.defaultDetail
        self.accessibilityIdentifier = accessibilityIdentifier
    }

    public var body: some View {
        HStack(alignment: .top, spacing: 12) {
            Capsule()
                .fill(tint)
                .frame(width: 4)
            VStack(alignment: .leading, spacing: 3) {
                Text(state.label)
                    .scarecrowFont(.eyebrow)
                    .tracking(1.2)
                    .foregroundStyle(tint)
                Text(detail)
                    .scarecrowFont(.body)
                    .foregroundStyle(Color.scarecrowTextSecondary)
            }
            Spacer(minLength: 0)
            Image(systemName: state.symbolName)
                .foregroundStyle(tint)
                .accessibilityHidden(true)
        }
        .accessibilityElement(children: .combine)
        .accessibilityIdentifier(accessibilityIdentifier)
        .accessibilityLabel("Signal status")
        .accessibilityValue("\(state.label). \(detail)")
    }

    private var tint: Color {
        switch state {
        case .idle: return .scarecrowSuccess
        case .recording: return .scarecrowRecording
        case .paused, .processing, .pending: return .scarecrowAccent
        case .degraded: return .scarecrowWarning
        case .interrupted: return .scarecrowInfo
        case .error: return .scarecrowError
        }
    }
}

/// A consistent surface for an individual session or capture concern.
public struct ScarecrowSessionCard<Content: View>: View {
    private let content: Content
    private let padding: Double

    /// `padding` exists for list rows. A catalog of 149 recordings at the
    /// standard card inset shows six at a time, so the recordings list asks for
    /// a tighter surface without forking the card's border, fill and radius.
    public init(
        padding: Double = ScarecrowDesign.Metrics.standardPadding,
        @ViewBuilder content: () -> Content
    ) {
        self.padding = padding
        self.content = content()
    }

    public var body: some View {
        content
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(padding)
            .background(Color.scarecrowSurface)
            .overlay(
                RoundedRectangle(cornerRadius: CGFloat(ScarecrowDesign.Metrics.cardCornerRadius))
                    .stroke(Color.scarecrowBorder, lineWidth: 1)
            )
            .clipShape(RoundedRectangle(cornerRadius: CGFloat(ScarecrowDesign.Metrics.cardCornerRadius)))
    }
}

/// A fixed recording rail whose center control remains the primary Start/Stop
/// action while scrollable transcript content grows behind it.
public struct ScarecrowRecordingRail<Leading: View, Trailing: View>: View {
    public let isRecording: Bool
    public let isExpanded: Bool
    public let isEnabled: Bool
    public let elapsed: String
    public let accessibilityIdentifier: String
    private let action: () -> Void
    private let leading: Leading
    private let trailing: Trailing

    /// The elapsed value rendered inside the active recording control.
    public var visibleElapsedText: String? { isRecording ? elapsed : nil }

    public init(
        isRecording: Bool,
        isExpanded: Bool = false,
        isEnabled: Bool = true,
        elapsed: String,
        accessibilityIdentifier: String,
        action: @escaping () -> Void,
        @ViewBuilder leading: () -> Leading,
        @ViewBuilder trailing: () -> Trailing
    ) {
        self.isRecording = isRecording
        self.isExpanded = isExpanded
        self.isEnabled = isEnabled
        self.elapsed = elapsed
        self.accessibilityIdentifier = accessibilityIdentifier
        self.action = action
        self.leading = leading()
        self.trailing = trailing()
    }

    public var body: some View {
        let controlDiameter = isExpanded && !isRecording
            ? ScarecrowDesign.Metrics.idleCaptureControlDiameter
            : ScarecrowDesign.Metrics.recordingCaptureControlDiameter
        HStack(spacing: 18) {
            leading
                .frame(maxWidth: .infinity, alignment: .trailing)
            Button(action: action) {
                VStack(spacing: 3) {
                    Image(systemName: isRecording ? "stop.fill" : "record.circle")
                        .imageScale(.large)
                        .fontWeight(.bold)
                    Text(isRecording ? "Stop" : "Start")
                        .scarecrowFont(.eyebrow)
                    if let visibleElapsedText {
                        Text(visibleElapsedText)
                            .scarecrowFont(.caption2.monospacedDigit())
                            .accessibilityIdentifier("scarecrow.recording.elapsed")
                    }
                }
                .foregroundStyle(isEnabled
                    ? (isRecording ? Color.scarecrowAccentInk : Color.scarecrowTextPrimary)
                    : Color.scarecrowDisabledForeground)
                .frame(width: controlDiameter, height: controlDiameter)
                .background(isEnabled
                    ? (isRecording ? Color.scarecrowAccent : Color.scarecrowSurface)
                    : Color.scarecrowDisabledBackground)
                .clipShape(Circle())
                .overlay(Circle().stroke(
                    isEnabled ? Color.scarecrowAccent : Color.scarecrowDisabledForeground,
                    lineWidth: 2))
            }
            .buttonStyle(.plain)
            .disabled(!isEnabled)
            .frame(minWidth: controlDiameter, minHeight: controlDiameter)
            .accessibilityIdentifier(accessibilityIdentifier)
            .accessibilityLabel(isRecording ? "Stop recording" : "Start recording")
            .accessibilityHint(isRecording ? "Stops and processes the current recording" : "Starts a new recording")
            trailing
                .frame(maxWidth: .infinity, alignment: .leading)
        }
        .padding(.horizontal, ScarecrowDesign.Metrics.standardPadding)
        .padding(.vertical, 10)
        .background(Color.scarecrowBackground)
        .overlay(alignment: .top) {
            Rectangle()
                .fill(Color.scarecrowBorder)
                .frame(height: 1)
        }
        .accessibilityElement(children: .contain)
        .accessibilityValue(elapsed)
    }
}
#endif
