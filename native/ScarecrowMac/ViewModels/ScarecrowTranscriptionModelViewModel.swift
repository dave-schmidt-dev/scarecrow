import Foundation
import SwiftUI

/// Manages transcription model selection. Cohere Nano Q4 is installed from
/// Terminal, never by the app: it is selectable only once the daemon reports its
/// files installed.
@MainActor
final class ScarecrowTranscriptionModelViewModel: ObservableObject {
    @Published private(set) var selected: ScarecrowTranscriptionModelChoice = .parakeet11B
    /// Model of the recording in progress, or `nil` when none is recording.
    @Published private(set) var recordingModel: ScarecrowTranscriptionModelChoice?
    @Published private(set) var cohereAvailability: ScarecrowCohereAvailability = .updateRequired
    @Published private(set) var installCommand: String?
    @Published private(set) var failureCode: String?
    @Published private(set) var revision = 0
    @Published private(set) var isLoaded = false
    @Published private(set) var isBusy = false
    @Published private(set) var statusNotice: String?
    @Published var isDetailsExpanded = false

    private let client: any ScarecrowTranscriptionModelServing
    /// A lifecycle refresh asked for while a request was in flight. The reply
    /// to that request may describe the state before the change, so one more
    /// read runs after it.
    private var refreshQueued = false

    init(client: any ScarecrowTranscriptionModelServing) {
        self.client = client
    }

    /// The model transcribing now: the recording's snapshot while recording,
    /// otherwise the saved choice the next recording will use.
    var activeChoice: ScarecrowTranscriptionModelChoice { recordingModel ?? selected }

    /// The saved choice, labelled "Next recording" while it differs from the
    /// recording in progress.
    var nextRecordingChoice: ScarecrowTranscriptionModelChoice? {
        guard let recordingModel, recordingModel != selected else { return nil }
        return selected
    }

    func canSelect(_ choice: ScarecrowTranscriptionModelChoice) -> Bool {
        guard !isBusy else { return false }
        switch choice {
        case .parakeet11B:
            return true
        case .cohereNanoQ4:
            return selected == .cohereNanoQ4 || cohereAvailability == .ready
        }
    }

    /// Text shown under the Cohere row, `nil` when the files are ready.
    var cohereStateText: String? {
        Self.stateText(for: cohereAvailability, failureCode: failureCode)
    }

    static func stateText(for availability: ScarecrowCohereAvailability, failureCode: String?) -> String? {
        if let failureCode, availability != .ready {
            return "Cohere Nano Q4 failed to load (\(failureCode))."
        }
        switch availability {
        case .ready: return nil
        case .notInstalled: return "Not installed."
        case .partial: return "Partly installed."
        case .invalid: return "Installed files are invalid."
        case .updateRequired: return "Speech worker update required."
        }
    }

    func load() {
        guard !isBusy else {
            refreshQueued = true
            return
        }
        isBusy = true
        client.load { [weak self] result in
            self?.apply(result)
        }
    }

    func recheck() {
        guard !isBusy else { return }
        isBusy = true
        client.recheck { [weak self] result in
            self?.apply(result)
        }
    }

    func select(_ choice: ScarecrowTranscriptionModelChoice) {
        guard !isBusy else { return }
        if choice == selected && isLoaded {
            statusNotice = nil
            return
        }
        isBusy = true
        client.select(choice, expectedRevision: revision) { [weak self] result in
            self?.apply(result)
        }
    }

    private func apply(_ result: Result<ScarecrowTranscriptionModelState, Error>) {
        isBusy = false
        defer {
            if refreshQueued {
                refreshQueued = false
                load()
            }
        }
        switch result {
        case .success(let state):
            isLoaded = true
            revision = state.revision
            selected = state.selected
            recordingModel = state.active
            cohereAvailability = state.cohere
            installCommand = state.installCommand
            failureCode = state.failureCode
            switch state.status {
            case .ok, .saved, .unchanged:
                statusNotice = nil
            case .stale:
                statusNotice = "Settings changed elsewhere. Review the current model and try again."
            case .refused(_, let recovery):
                statusNotice = Self.refusalMessage(recovery: recovery)
            }
        case .failure(let error):
            statusNotice = String(error.localizedDescription.prefix(256))
        }
    }

    private static func refusalMessage(recovery: ScarecrowTranscriptionRecoveryAction?) -> String {
        switch recovery {
        case .updateWorker:
            return "Speech worker update required"
        case .installModel:
            return "Install Cohere Nano Q4 from Terminal before selecting it."
        case nil:
            return "Could not change transcription model."
        }
    }
}
