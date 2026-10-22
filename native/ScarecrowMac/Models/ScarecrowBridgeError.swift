import Foundation

/// Transient bridge errors are identified by stable code, never localized copy.
extension ScarecrowBridgeClientError {
    var isRecorderBusy: Bool { recorderErrorCode == .busy }

    var isRecorderTimeout: Bool {
        self == .responseTimeout || recorderErrorCode == .timeout
    }

    func transientRecorderNotice(command: String?) -> ScarecrowRecorderNotice? {
        switch self {
        case .responseTimeout:
            return .transientTimeout(command: command, message: errorDescription ?? "Recorder response timed out.")
        case .commandFailed(let message, _):
            switch recorderErrorCode {
            case .busy:
                return .transientBusy(command: command, message: message)
            case .timeout:
                return .transientTimeout(command: command, message: message)
            default:
                return nil
            }
        default:
            return nil
        }
    }
}

/// Command provenance prevents a successful read from hiding an unrelated failure.
struct ScarecrowRecorderCommandFailure: Equatable {
    let command: String?
    let error: ScarecrowBridgeClientError
    let notice: ScarecrowRecorderNotice?
    var isTransient: Bool { notice != nil }
}

extension ScarecrowLocalRecorderViewModel {
    func recordCommandFailure(_ error: Error, command: String?) {
        guard let typed = error as? ScarecrowBridgeClientError else {
            recorderCommandFailure = nil
            setRecorderNotice(nil)
            errorMessage = error.localizedDescription
            return
        }
        let notice = typed.transientRecorderNotice(command: command)
        if let notice {
            setRecorderNotice(notice)
        } else {
            setRecorderNotice(nil)
            errorMessage = error.localizedDescription
        }
        if let command {
            recorderCommandFailure = .init(command: command, error: typed, notice: notice)
        } else if notice?.kind == .transientRecorderBusy(command: nil) {
            recorderCommandFailure = .init(command: nil, error: typed, notice: notice)
        } else if typed.recorderErrorCode == .transcriptionGap {
            // A live-transcription gap has no command. Keep the code so a later
            // transcript can clear this banner without matching its text.
            recorderCommandFailure = .init(command: nil, error: typed, notice: notice)
        } else {
            recorderCommandFailure = nil
        }
    }

    func clearTransientRecorderFailure(command: String?) {
        guard let command, let failure = recorderCommandFailure,
              failure.command == command || (failure.command == nil && failure.error.isRecorderBusy),
              failure.isTransient, let notice = failure.notice,
              recorderNotice == notice else { return }
        setRecorderNotice(nil)
        recorderCommandFailure = nil
    }

    func clearTransientRecorderTimeout(command: String) {
        guard let failure = recorderCommandFailure, failure.command == command, failure.error.isRecorderTimeout else { return }
        clearTransientRecorderFailure(command: failure.command)
    }

}
