import Foundation
import ScarecrowShared

extension ScarecrowLocalRecorderViewModel {
    /// Whether Start can run now. Exactly "no gate reason", so the disabled ring
    /// and the caption explaining it can never disagree.
    public var canStart: Bool { !isStarting && startGateReason == nil }

    /// Why Start can't record from the capture screen, with one inline fix when
    /// there is one.
    ///
    /// Nil while Start can run, while a Start is already under way (the ring and
    /// status capsule say Starting…), and while a recording or its processing owns
    /// the screen. Denied microphone access is reported here but leaves Start
    /// pressable: pressing it re-reads the permission, so a fix made in System
    /// Settings is never locked out by a stale state.
    public var startBlockedReason: ScarecrowStartBlockedReason? {
        guard !isStarting, !Self.activeRuntimeStates.contains(runtimeState) else { return nil }
        if let reason = startGateReason { return reason }
        if microphonePermissionState == .denied {
            return .init("Microphone access is off.", remedy: .openMicrophoneSettings)
        }
        return nil
    }

    /// The conditions that disable Start, first match wins.
    var startGateReason: ScarecrowStartBlockedReason? {
        switch connectionState {
        case .connected: break
        case .connecting, .restarting: return .init("Connecting to the recorder…")
        case .disconnected: return .init("The recorder isn’t connected.", remedy: .retryRecorder)
        case .degraded:
            return .init(degradedFailureKind?.plainSentence ?? "The recorder isn’t available.",
                         remedy: .retryRecorder)
        }
        switch runtimeState {
        case .idle, .stopped, .discarded: break
        case .recording, .paused: return .init("A recording is in progress.")
        case .processing: return .init("Finishing the last recording…")
        case .error: return .init("The recorder hit an error.", remedy: .restartRecorder)
        }
        if isRequestingMicrophonePermission { return .init("Waiting for microphone access…") }
        if isCheckingLegacyRecording { return .init("Checking a recording before reprocessing…") }
        if let notice = captureRoutingStartNotice {
            let canRefresh = !isLoadingCapturePreferences
                && (captureRefreshRequired || !canEditCapturePreferences)
                && capabilities.contains("capture_snapshot")
            return .init(notice, remedy: canRefresh ? .refreshAudioState : nil)
        }
        return nil
    }

    /// The reason as the capture caption shows it: nil wherever another surface
    /// on the same screen already says it (the recovery banner while degraded,
    /// the progress capsule while connecting or asking for the microphone, the
    /// legacy admission spinner, the microphone banner), so no text repeats.
    public var startCaptionReason: ScarecrowStartBlockedReason? {
        guard let reason = startBlockedReason else { return nil }
        if case .degraded = connectionState { return nil }
        if showsConnectionProgress || isRequestingMicrophonePermission || isCheckingLegacyRecording {
            return nil
        }
        if reason.remedy == .openMicrophoneSettings, showsMicrophoneDeniedNotice { return nil }
        return reason
    }

    /// The Capture header's readiness badge, derived here beside the Start gate.
    ///
    /// It is a separate derivation from `canStart` and `startGateReason`, so the badge and Start
    /// can differ; `ScarecrowCaptureReadinessCharacterizationTests` pins each such case.
    /// Precedence, first match wins: connection state, then any error text, then runtime state,
    /// then Start or the microphone prompt in flight, then the routing notice, then the routing mode.
    public var recorderAccess: ScarecrowRecorderAccess {
        switch connectionState {
        case .connected:
            if let error = errorMessage, !error.isEmpty {
                return .init("NEEDS ACTION", error, "exclamationmark.triangle")
            }
            switch runtimeState {
            case .recording: return .init("ACTIVE", status, "record.circle")
            case .paused: return .init("PAUSED", status, "pause.circle")
            case .processing: return .init("PROCESSING", status, "gearshape.2")
            case .error: return .init("NEEDS ACTION", status, "exclamationmark.triangle")
            default: break
            }
            if isStarting || isRequestingMicrophonePermission {
                return .init("PREPARING", status, "hourglass")
            }
            if let notice = captureRoutingStartNotice {
                return .init("CHECK AUDIO", notice, "slider.horizontal.3")
            }
            if !supportsCapturePreferences {
                return .init("CONNECTED", "Capture readiness unverified", "link")
            }
            if needsCaptureRoutingReset {
                return .init("MIC ONLY", Self.routingUnavailableNotice, "mic")
            }
            if desiredRoutingMode == .include, selectedCaptureApps(mode: .include).isEmpty {
                return .init("MIC ONLY", "System audio off: no apps selected", "mic")
            }
            if desiredRoutingMode != .all, captureSnapshot?.routing?.state != "active" {
                return .init("CHECK AUDIO", captureRoutingScopeNotice ?? captureRoutingLabel, "slider.horizontal.3")
            }
            return .init("READY", status, "checkmark.circle")
        case .connecting, .restarting:
            return .init("CONNECTING", status, "arrow.triangle.2.circlepath")
        case .disconnected:
            return .init("NEEDS ACTION", status, "bolt.horizontal.circle")
        case .degraded:
            return .init("NEEDS ACTION", errorMessage ?? status, "exclamationmark.triangle")
        }
    }

    /// The empty transcript's next step. It points at the fix rather than
    /// repeating the reason, which the caption or a banner already shows.
    public var startHint: String {
        if isStarting { return "Your transcript will appear here." }
        guard let reason = startBlockedReason else { return "Press Start to capture this Mac." }
        guard let remedy = reason.remedy else { return "Start will be available shortly." }
        return "Select \(remedy.title), then press Start."
    }

    /// Runs a blocked reason's fix. Opening System Settings belongs to the view,
    /// which owns the workspace, so it is passed in.
    public func performStartRemedy(
        _ remedy: ScarecrowStartBlockedReason.Remedy,
        openMicrophoneSettings: () -> Void
    ) {
        switch remedy {
        case .retryRecorder, .restartRecorder: retryConnection()
        case .openMicrophoneSettings: openMicrophoneSettings()
        case .refreshAudioState: requestCaptureSnapshot()
        }
    }

    static let microphoneDeniedCopy =
        "Microphone access is required to record. Allow Scarecrow in System Settings, then try again."

    /// Hides the microphone banner and the error it explains.
    public func dismissMicrophoneDeniedNotice() {
        showsMicrophoneDeniedNotice = false
        if errorMessage == Self.microphoneDeniedCopy { errorMessage = nil }
    }
}
