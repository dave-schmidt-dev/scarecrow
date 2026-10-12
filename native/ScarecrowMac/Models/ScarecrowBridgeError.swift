import Foundation

/// Transient metadata admission failures retain the runtime's typed code.
extension ScarecrowBridgeClientError {
    var isRecorderBusy: Bool {
        guard case .commandFailed(let message, let code) = self else { return false }
        return code == "busy" || (code == nil && message == "command operation is active")
    }
    var isRecorderTimeout: Bool {
        guard case .commandFailed(let message, let code) = self else { return false }
        return code == nil && message == "Recorder response timed out."
    }
}

/// Command provenance prevents a successful read from hiding an unrelated failure.
struct ScarecrowRecorderCommandFailure: Equatable {
    let command: String?
    let error: ScarecrowBridgeClientError
    let message: String
    var isTransient: Bool { error.isRecorderBusy || error.isRecorderTimeout }
}

extension ScarecrowLocalRecorderViewModel {
    func recordCommandFailure(_ error: Error, command: String?) {
        errorMessage = error.localizedDescription
        guard let typed = error as? ScarecrowBridgeClientError else {
            recorderCommandFailure = nil
            return
        }
        if let command {
            recorderCommandFailure = .init(command: command, error: typed, message: error.localizedDescription)
        } else if typed.isRecorderBusy {
            recorderCommandFailure = .init(command: nil, error: typed, message: error.localizedDescription)
        } else {
            recorderCommandFailure = nil
        }
    }

    func clearTransientRecorderFailure(command: String?) {
        guard let command, let failure = recorderCommandFailure,
              failure.command == command || (failure.command == nil && failure.error.isRecorderBusy),
              failure.isTransient,
              errorMessage == failure.message else { return }
        errorMessage = nil
        recorderCommandFailure = nil
    }

    func clearTransientRecorderTimeout(command: String) {
        guard let failure = recorderCommandFailure, failure.command == command, failure.error.isRecorderTimeout else { return }
        clearTransientRecorderFailure(command: failure.command)
    }

}
