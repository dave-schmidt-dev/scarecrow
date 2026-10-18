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
