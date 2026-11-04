import Foundation

extension ScarecrowLocalRecorderViewModel {
    var shouldShowPriorContextBanner: Bool {
        connectionState == .connected
            && priorContextCapabilitiesConfirmed
            && supportsPriorContext
            && [.recording, .paused].contains(runtimeState)
            && pendingDecision == nil
            && !reviewTimedOut
    }

    var supportsPriorContext: Bool {
        connectionState == .connected
            && priorContextCapabilitiesConfirmed
            && capabilities.contains(ScarecrowBridgePriorContextService.capability)
    }

    func priorContextConnectionChanged() {
        priorContextCapabilitiesConfirmed = false
        priorContextService.isSupported = false
        priorContextService.supportsChainMetadata = false
        if !isStarting && !Self.activeRuntimeStates.contains(runtimeState) {
            priorContextModel.seriesModel.startFailed()
        }
        priorContextModel.contextChanged(isSupported: false, captureIsActive: false)
    }

    func priorContextCapabilitiesChanged(_ value: Set<String>) {
        priorContextCapabilitiesConfirmed = true
        priorContextService.supportsChainMetadata = value.contains(
            ScarecrowBridgePriorContextService.chainCapability)
        let supported = connectionState == .connected
            && value.contains(ScarecrowBridgePriorContextService.capability)
        priorContextService.isSupported = supported
        let captureIsActive = supported
            && (runtimeState == .recording || runtimeState == .paused)
            && !recorderSessionInterrupted
        if !isStarting && !captureIsActive {
            priorContextModel.seriesModel.startFailed()
        }
        priorContextModel.contextChanged(isSupported: supported, captureIsActive: captureIsActive)
    }

    func priorContextCaptureStarted() {
        priorContextModel.captureStarted()
    }

    func priorContextCaptureEnded() {
        priorContextModel.captureEnded()
    }

    func priorContextMetadataSaved(command: String) {
        guard ["name", "context", "speaker"].contains(command) else { return }
        priorContextModel.metadataSaved()
    }
}
