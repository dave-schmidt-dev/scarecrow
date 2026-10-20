import Foundation
import ScarecrowShared

extension ScarecrowLocalRecorderViewModel {
    var connectionDegradedNotice: ScarecrowRecorderNotice {
        guard case .degraded(let diagnostic) = connectionState else {
            return .connectionUnavailable
        }
        return .connectionDegraded(diagnostic)
    }

    var connectionDegradedCopy: String { connectionDegradedNotice.message }

    func apply(connection: ScarecrowBridgeConnectionState) {
        resetCaptureControls()
        let losesConnectedRecorder: Bool
        switch connection {
        case .disconnected, .restarting, .degraded:
            losesConnectedRecorder = true
        case .connecting, .connected:
            losesConnectedRecorder = false
        }
        if losesConnectedRecorder,
           Self.activeRuntimeStates.contains(runtimeState),
           !recorderSessionInterrupted {
            recorderSessionInterrupted = true
            // Deliberately bounded: no transcript, session path, or child
            // diagnostic reaches the native lifecycle log.
            ScarecrowLog.shared.warning(
                ScarecrowLogCategory.bridge,
                "lifecycle=connected_session_interrupted state=\(runtimeState.rawValue)")
        }
        if losesConnectedRecorder { resetLiveSummaryTransport() }
        connectionState = connection
        if connection == .connected {
            requestCaptureSnapshot()
            liveRecordingsReconnected()
        }
        // A device ID is meaningful only for the bridge connection that
        // supplied it. Do not keep old microphone options visible across a
        // loss or a newly established connection.
        hasLoadedInputDevices = false
        inputDevices = []
        selectedInputID = nil
        if losesConnectedRecorder {
            isPausing = false
            isStarting = false
            startLifecycleLeaseActive = false
            pendingAutomaticAnnotationEpoch = nil
            pendingAutomaticInputEpoch = nil
            requestedAutomaticAnnotationEpoch = nil
            requestedAutomaticInputEpoch = nil
        }
        if case .degraded(let diagnostic) = connection {
            degradedFailureKind = diagnostic.errorKind
        } else {
            degradedFailureKind = nil
        }
        switch connection {
        case .disconnected:
            if recorderSessionInterrupted {
                status = "Recorder session interrupted — reconnecting…"
                setRecorderNotice(.interruptedSession)
            } else {
                if !isRetrying { status = "Local recorder disconnected" }
                setRecorderNotice(nil)
            }
        case .connecting:
            status = recorderSessionInterrupted
                ? "Recorder session interrupted — reconnecting…"
                : "Starting local recorder…"
            isRetrying = true
            if !recorderSessionInterrupted { setRecorderNotice(nil) }
        case .connected:
            status = recorderSessionInterrupted
                ? "Recorder session interrupted — checking recovery…"
                : "Local recorder ready"
            isRetrying = false
            if !recorderSessionInterrupted { setRecorderNotice(nil) }
        case .restarting(let attempt, let maximum):
            status = ScarecrowRecorderNotice.restartingStatus(attempt: attempt, maximum: maximum)
            isRetrying = true
            setRecorderNotice(recorderSessionInterrupted ? .interruptedSession : nil)
        case .degraded(let diagnostic):
            status = recorderSessionInterrupted
                ? "Recorder session interrupted — recovery required"
                : "Recorder unavailable"
            isRetrying = false
            setRecorderNotice(recorderSessionInterrupted
                ? .interruptedSession
                : .connectionDegraded(diagnostic))
            ScarecrowLog.shared.warning(ScarecrowLogCategory.bridge, diagnostic.presentation)
        }
    }


}
