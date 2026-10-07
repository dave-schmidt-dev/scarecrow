import AVFAudio

@MainActor
public protocol ScarecrowMacMicrophonePermissionProviding: AnyObject {
    var recordingPermission: ScarecrowMacMicrophonePermissionState { get }
    func requestRecordingPermission() async -> Bool
}

public enum ScarecrowMacMicrophonePermissionState: Equatable {
    case allowed
    case notRequested
    case denied

    public var label: String {
        switch self {
        case .allowed: "Allowed"
        case .notRequested: "Not requested"
        case .denied: "Denied"
        }
    }

    public var detail: String {
        switch self {
        case .allowed: "Scarecrow can use this Mac’s microphone."
        case .notRequested: "Allow microphone access before recording."
        case .denied: "Microphone access is off. Allow Scarecrow in System Settings."
        }
    }

    public var symbolName: String {
        switch self {
        case .allowed: "checkmark.circle"
        case .notRequested: "mic.badge.plus"
        case .denied: "mic.slash"
        }
    }
}

@MainActor
public final class LiveScarecrowMacMicrophonePermissionProvider: ScarecrowMacMicrophonePermissionProviding {
    public init() {}

    public var recordingPermission: ScarecrowMacMicrophonePermissionState {
        switch AVAudioApplication.shared.recordPermission {
        case .granted: .allowed
        case .undetermined: .notRequested
        case .denied: .denied
        @unknown default: .denied
        }
    }

    public func requestRecordingPermission() async -> Bool {
        switch recordingPermission {
        case .allowed:
            return true
        case .denied:
            return false
        case .notRequested:
            return await AVAudioApplication.requestRecordPermission()
        }
    }
}
