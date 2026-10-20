import Foundation

extension ScarecrowLocalRecorderViewModel {
    var supportsPriorContext: Bool {
        connectionState == .connected
            && priorContextCapabilitiesConfirmed
            && capabilities.contains(ScarecrowBridgePriorContextService.capability)
    }

    func priorContextConnectionChanged() {
        priorContextCapabilitiesConfirmed = false
        priorContextService.isSupported = false
        priorContextModel.contextChanged(isSupported: false, captureIsActive: false)
    }

    func priorContextCapabilitiesChanged(_ value: Set<String>) {
        priorContextCapabilitiesConfirmed = true
        let supported = connectionState == .connected
            && value.contains(ScarecrowBridgePriorContextService.capability)
        priorContextService.isSupported = supported
        let captureIsActive = supported
            && (runtimeState == .recording || runtimeState == .paused)
            && !recorderSessionInterrupted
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
