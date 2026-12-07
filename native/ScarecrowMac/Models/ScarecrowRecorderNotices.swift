import Foundation

/// The Capture header's readiness badge: a short label, the line under it, and its SF Symbol.
public struct ScarecrowRecorderAccess: Equatable, Sendable {
    static let microphoneDenied = Self("NEEDS ACTION", "Microphone access is off.", "mic.slash")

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
        case .unknown: "Recorder isn’t available."
        }
    }
}

/// Stable recorder error codes used for behavior; unknown values stay presentation-only.
public enum ScarecrowRecorderErrorCode: String, Equatable, Sendable {
    case busy
    case captureFailure = "capture_failure"
    case documentCapacity = "document_capacity"
    case documentValidation = "document_validation"
    case invalidCommand = "invalid_command"
    case invalidState = "invalid_state"
    case nonundoableAcknowledgementRequired = "nonundoable_acknowledgement_required"
    case shuttingDown = "shutting_down"
    case stale
    case timeout
    case transcriptionGap = "transcription_gap"
    case unavailable
}

public enum ScarecrowProcessingControlAction: String, Equatable, Sendable {
    case skip
    case discard
}

/// Semantic identity paired with the copy currently shown to the owner.
public struct ScarecrowRecorderNotice: Equatable, Sendable {
    public enum Kind: Equatable, Sendable {
        case microphonePermissionDenied
        case connectionUnavailable
        case connectionDegraded(ScarecrowBridgeDiagnostic)
        case interruptedSession
        case legacyRecovery(ScarecrowLegacyRecoveryNotice)
        case transientRecorderBusy(command: String?)
        case transientRecorderTimeout(command: String?)
        case processingControlRefused(ScarecrowProcessingControlAction)
        case agendaWrapUp
    }

    public let kind: Kind
    public let message: String

    public init(kind: Kind, message: String) {
        self.kind = kind
        self.message = message
    }

    public static let microphoneDenied = Self(
        kind: .microphonePermissionDenied,
        message: "Microphone access is required to record. Allow Scarecrow in System Settings, then try again.")

    public static let interruptedSession = Self(
        kind: .interruptedSession,
        message: "Recorder session interrupted — recover it from Recordings.")

    public static let connectionUnavailable = Self(
        kind: .connectionUnavailable,
        message: "Recorder isn’t available. Select Retry to reconnect.")

    public static func connectionDegraded(_ diagnostic: ScarecrowBridgeDiagnostic) -> Self {
        Self(kind: .connectionDegraded(diagnostic),
             message: "\(diagnostic.errorKind.plainSentence) Select Retry to reconnect.")
    }

    public static func legacyRecovery(_ notice: ScarecrowLegacyRecoveryNotice) -> Self {
        Self(kind: .legacyRecovery(notice), message: notice.message)
    }

    public static func transientBusy(command: String?, message: String) -> Self {
        Self(kind: .transientRecorderBusy(command: command), message: message)
    }

    public static func transientTimeout(command: String?, message: String) -> Self {
        Self(kind: .transientRecorderTimeout(command: command), message: message)
    }

    public static func processingControlRefused(_ action: ScarecrowProcessingControlAction) -> Self {
        let message = action == .discard
            ? "This recording can’t be discarded right now. Try again after the current step finishes."
            : "This step can’t be skipped right now. Try again after the current step finishes."
        return Self(kind: .processingControlRefused(action), message: message)
    }

    public static func agendaWrapUp(_ message: String) -> Self {
        Self(kind: .agendaWrapUp, message: message)
    }

    public static func restartingStatus(attempt: Int, maximum: Int) -> String {
        "Recorder interrupted — restart \(attempt) of \(maximum)"
    }
}

public extension ScarecrowBridgeClientError {
    /// Explicit codes take precedence; only the exact uncoded legacy busy reply
    /// is normalized here so every behavior consumer uses the same typed identity.
    var recorderErrorCode: ScarecrowRecorderErrorCode? {
        guard case .commandFailed(let message, let code) = self else { return nil }
        if let code { return ScarecrowRecorderErrorCode(rawValue: code) }
        return message == "command operation is active" ? .busy : nil
    }
}
