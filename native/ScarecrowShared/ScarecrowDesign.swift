import Foundation
#if canImport(SwiftUI)
import SwiftUI
#endif

/// Scarecrow design tokens and palette shared across iOS and macOS platforms.
public enum ScarecrowDesign: Sendable {
    /// The shared information architecture for both native shells.
    public enum Destination: String, CaseIterable, Identifiable, Sendable {
        case capture
        case recordings
        case inputs
        case connections
        case settings

        public var id: String { rawValue }
        public var title: String { rawValue.capitalized }
        public var navigationIdentifier: String { "scarecrow.nav.\(rawValue)" }
        public var pageIdentifier: String { "scarecrow.page.\(rawValue)" }

        public var symbolName: String {
            switch self {
            case .capture: return "waveform"
            case .recordings: return "tray.full"
            case .inputs: return "mic"
            case .connections: return "point.3.connected.trianglepath.dotted"
            case .settings: return "gearshape"
            }
        }
    }

    public enum Colors: Sendable {
        public static let backgroundHex = "#151716"
        public static let cardHex = "#20231F"
        public static let borderHex = "#394039"
        public static let accentHex = "#D8B66A"
        public static let successHex = "#6F8B62"
        public static let textHex = "#E8ECE5"
        public static let errorHex = "#C96B4B"

        public static let backgroundRGB = (r: 21.0 / 255.0, g: 23.0 / 255.0, b: 22.0 / 255.0)
        public static let cardRGB = (r: 32.0 / 255.0, g: 35.0 / 255.0, b: 31.0 / 255.0)
        public static let borderRGB = (r: 57.0 / 255.0, g: 64.0 / 255.0, b: 57.0 / 255.0)
        public static let accentRGB = (r: 216.0 / 255.0, g: 182.0 / 255.0, b: 106.0 / 255.0)
        public static let successRGB = (r: 111.0 / 255.0, g: 139.0 / 255.0, b: 98.0 / 255.0)
        public static let textRGB = (r: 232.0 / 255.0, g: 236.0 / 255.0, b: 229.0 / 255.0)
        public static let errorRGB = (r: 201.0 / 255.0, g: 107.0 / 255.0, b: 75.0 / 255.0)
    }

    public enum Metrics: Sendable {
        public static let cardCornerRadius: Double = 18.0
        public static let buttonCornerRadius: Double = 12.0
        public static let standardPadding: Double = 16.0
        public static let ringLineWidth: Double = 16.0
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
    public enum Typography {
        public static let display = Font.system(size: 32, weight: .semibold, design: .rounded)
        public static let section = Font.system(size: 17, weight: .semibold, design: .rounded)
        public static let body = Font.system(size: 15, weight: .regular, design: .default)
        public static let eyebrow = Font.system(size: 11, weight: .bold, design: .monospaced)
        public static let metric = Font.system(size: 34, weight: .medium, design: .monospaced)
    }
    #endif
}

#if canImport(SwiftUI)
public extension Color {
    static let scarecrowSharedBackground = Color(
        red: ScarecrowDesign.Colors.backgroundRGB.r,
        green: ScarecrowDesign.Colors.backgroundRGB.g,
        blue: ScarecrowDesign.Colors.backgroundRGB.b
    )
    static let scarecrowSharedCard = Color(
        red: ScarecrowDesign.Colors.cardRGB.r,
        green: ScarecrowDesign.Colors.cardRGB.g,
        blue: ScarecrowDesign.Colors.cardRGB.b
    )
    static let scarecrowSharedBorder = Color(
        red: ScarecrowDesign.Colors.borderRGB.r,
        green: ScarecrowDesign.Colors.borderRGB.g,
        blue: ScarecrowDesign.Colors.borderRGB.b
    )
    static let scarecrowSharedAccent = Color(
        red: ScarecrowDesign.Colors.accentRGB.r,
        green: ScarecrowDesign.Colors.accentRGB.g,
        blue: ScarecrowDesign.Colors.accentRGB.b
    )
    static let scarecrowSharedSuccess = Color(
        red: ScarecrowDesign.Colors.successRGB.r,
        green: ScarecrowDesign.Colors.successRGB.g,
        blue: ScarecrowDesign.Colors.successRGB.b
    )
    static let scarecrowSharedText = Color(
        red: ScarecrowDesign.Colors.textRGB.r,
        green: ScarecrowDesign.Colors.textRGB.g,
        blue: ScarecrowDesign.Colors.textRGB.b
    )
    static let scarecrowSharedError = Color(
        red: ScarecrowDesign.Colors.errorRGB.r,
        green: ScarecrowDesign.Colors.errorRGB.g,
        blue: ScarecrowDesign.Colors.errorRGB.b
    )
}

/// A small, platform-neutral mark for the app's field observer identity.
public struct ScarecrowMark: View {
    public let size: CGFloat

    public init(size: CGFloat = 42) {
        self.size = size
    }

    public var body: some View {
        ZStack {
            Capsule()
                .fill(Color.scarecrowSharedAccent)
                .frame(width: size * 0.12, height: size * 0.78)
                .offset(y: size * 0.1)
            Capsule()
                .fill(Color.scarecrowSharedText.opacity(0.85))
                .frame(width: size * 0.72, height: size * 0.08)
                .offset(y: size * 0.02)
            Circle()
                .fill(Color.scarecrowSharedCard)
                .overlay(Circle().stroke(Color.scarecrowSharedAccent, lineWidth: 2))
                .frame(width: size * 0.42, height: size * 0.42)
                .offset(y: -size * 0.22)
            Capsule()
                .fill(Color.scarecrowSharedAccent)
                .frame(width: size * 0.6, height: size * 0.08)
                .rotationEffect(.degrees(-8))
                .offset(x: -size * 0.08, y: -size * 0.43)
            Circle()
                .fill(Color.scarecrowSharedAccent)
                .frame(width: size * 0.08, height: size * 0.08)
                .offset(x: -size * 0.08, y: -size * 0.22)
            Circle()
                .fill(Color.scarecrowSharedAccent)
                .frame(width: size * 0.08, height: size * 0.08)
                .offset(x: size * 0.08, y: -size * 0.22)
        }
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
                    .font(ScarecrowDesign.Typography.eyebrow)
                    .tracking(1.2)
                    .foregroundStyle(tint)
                Text(detail)
                    .font(ScarecrowDesign.Typography.body)
                    .foregroundStyle(Color.scarecrowSharedText.opacity(0.78))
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
        case .idle: return .scarecrowSharedSuccess
        case .recording, .paused, .processing, .pending: return .scarecrowSharedAccent
        case .degraded, .interrupted, .error: return .scarecrowSharedError
        }
    }
}

/// A consistent surface for an individual session or capture concern.
public struct ScarecrowSessionCard<Content: View>: View {
    private let content: Content

    public init(@ViewBuilder content: () -> Content) {
        self.content = content()
    }

    public var body: some View {
        content
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(ScarecrowDesign.Metrics.standardPadding)
            .background(Color.scarecrowSharedCard)
            .overlay(
                RoundedRectangle(cornerRadius: CGFloat(ScarecrowDesign.Metrics.cardCornerRadius))
                    .stroke(Color.scarecrowSharedBorder.opacity(0.7), lineWidth: 1)
            )
            .clipShape(RoundedRectangle(cornerRadius: CGFloat(ScarecrowDesign.Metrics.cardCornerRadius)))
    }
}

/// A fixed recording rail whose center control remains the primary Start/Stop
/// action while scrollable transcript content grows behind it.
public struct ScarecrowRecordingRail<Leading: View, Trailing: View>: View {
    public let isRecording: Bool
    public let isEnabled: Bool
    public let elapsed: String
    public let accessibilityIdentifier: String
    private let action: () -> Void
    private let leading: Leading
    private let trailing: Trailing

    public init(
        isRecording: Bool,
        isEnabled: Bool = true,
        elapsed: String,
        accessibilityIdentifier: String,
        action: @escaping () -> Void,
        @ViewBuilder leading: () -> Leading,
        @ViewBuilder trailing: () -> Trailing
    ) {
        self.isRecording = isRecording
        self.isEnabled = isEnabled
        self.elapsed = elapsed
        self.accessibilityIdentifier = accessibilityIdentifier
        self.action = action
        self.leading = leading()
        self.trailing = trailing()
    }

    public var body: some View {
        HStack(spacing: 18) {
            leading
                .frame(maxWidth: .infinity, alignment: .trailing)
            Button(action: action) {
                VStack(spacing: 3) {
                    Image(systemName: isRecording ? "stop.fill" : "record.circle")
                        .font(.system(size: 20, weight: .bold))
                    Text(isRecording ? "Stop" : "Start")
                        .font(ScarecrowDesign.Typography.eyebrow)
                }
                .foregroundStyle(isRecording ? Color.scarecrowSharedBackground : Color.scarecrowSharedText)
                .frame(width: 72, height: 72)
                .background(isRecording ? Color.scarecrowSharedAccent : Color.scarecrowSharedCard)
                .clipShape(Circle())
                .overlay(Circle().stroke(Color.scarecrowSharedAccent, lineWidth: 2))
            }
            .buttonStyle(.plain)
            .disabled(!isEnabled)
            .opacity(isEnabled ? 1 : 0.45)
            .frame(minWidth: 72, minHeight: 72)
            .accessibilityIdentifier(accessibilityIdentifier)
            .accessibilityLabel(isRecording ? "Stop recording" : "Start recording")
            .accessibilityHint(isRecording ? "Stops and processes the current recording" : "Starts a new recording")
            trailing
                .frame(maxWidth: .infinity, alignment: .leading)
        }
        .padding(.horizontal, ScarecrowDesign.Metrics.standardPadding)
        .padding(.vertical, 10)
        .background(.ultraThinMaterial)
        .overlay(alignment: .top) {
            Rectangle()
                .fill(Color.scarecrowSharedBorder.opacity(0.7))
                .frame(height: 1)
        }
        .accessibilityElement(children: .contain)
        .accessibilityValue(elapsed)
    }
}
#endif
