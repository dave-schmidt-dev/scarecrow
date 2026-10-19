import Foundation

/// The Capture header's readiness badge: a short label, the line under it, and its SF Symbol.
public struct ScarecrowRecorderAccess: Equatable, Sendable {
    public let label: String
    public let detail: String
    public let symbolName: String

    public init(_ label: String, _ detail: String, _ symbolName: String) {
        self.label = label
        self.detail = detail
        self.symbolName = symbolName
    }
}

/// Why Start cannot record right now, in plain words, with at most one inline
/// fix. One value drives both the capture caption (message and button) and the
/// empty transcript's subtitle (message only), so the two never disagree.
public struct ScarecrowStartBlockedReason: Equatable, Sendable {
    public enum Remedy: Equatable, Sendable {
        case retryRecorder
        case restartRecorder
        case openMicrophoneSettings
        case refreshAudioState

        public var title: String {
            switch self {
            case .retryRecorder: "Retry"
            case .restartRecorder: "Restart Recorder"
            case .openMicrophoneSettings: "Open Microphone Settings"
            case .refreshAudioState: "Refresh"
            }
        }
    }

    public let message: String
    public let remedy: Remedy?

    public init(_ message: String, remedy: Remedy? = nil) {
        self.message = message
        self.remedy = remedy
    }
}

extension ScarecrowBridgeFailureKind {
    /// One plain sentence for the recorder card and Copy Diagnostics. Built only
    /// from the allowlisted kind, so no path or child output can reach it.
    public var plainSentence: String {
        switch self {
        case .launcherUnavailable: "Scarecrow couldn’t find its recorder. Reinstall the app."
        case .childLaunchFailed: "The recorder couldn’t be launched."
        case .childExitedBeforeBind, .childExitedBeforeAcknowledgement: "The recorder quit while starting."
        case .socketRefused: "The recorder refused the connection."
        case .staleEndpoint: "An earlier recorder was still holding the connection."
        case .socketReadinessTimeout, .acknowledgementTimeout: "The recorder took too long to start."
        case .acknowledgementMissing, .acknowledgementInvalid: "The recorder didn’t confirm it was ready."
        case .peerDisconnected: "The recorder stopped unexpectedly."
        case .heartbeatTimeout: "The recorder stopped responding."
        case .restartExhausted: "The recorder kept stopping, so Scarecrow stopped restarting it."
        }
    }
}

extension ScarecrowBridgeDiagnostic {
    /// The failure kind named by a `presentation` string's `error=` field, or
    /// nil for anything that is not an allowlisted kind.
    public static func failureKind(inPresentation presentation: String) -> ScarecrowBridgeFailureKind? {
        for field in presentation.split(separator: " ") where field.hasPrefix("error=") {
            return ScarecrowBridgeFailureKind(rawValue: String(field.dropFirst("error=".count)))
        }
        return nil
    }
}
