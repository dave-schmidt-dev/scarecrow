import Foundation

/// The Process run's control requests (`Skip Processing` and `Discard
/// Recording`).
///
/// A send can be in flight when the pipeline finishes, and the recorder then
/// rejects it with `invalid_state`. A request token separates that stale
/// completion from a live run's failure: a completion carrying a token from an
/// ended run is dropped whole, so it can neither paint the raw command name on
/// the capture card nor hide the finish outcome or a genuine failure. An
/// `invalid_state` refusal while the run still processes is real, but the wire
/// command name is not owner-facing, so it becomes copy that names the action.
extension ScarecrowLocalRecorderViewModel {
    /// Identifies the Process run a control request belongs to. Every boundary
    /// that ends a run moves at least one component: `pipelineFinishedRevision`
    /// records the finish itself, and `annotationEpoch` records the session
    /// reset that follows a terminal state or begins the next recording.
    struct ProcessingControlRequestToken: Equatable {
        let finishRevision: Int
        let sessionEpoch: Int
    }

    var currentProcessingControlToken: ProcessingControlRequestToken {
        .init(finishRevision: pipelineFinishedRevision, sessionEpoch: annotationEpoch)
    }

    /// Retires any Skip/Discard still owed by a run that has ended, so its late
    /// completion cannot disturb the run on screen now.
    func retireProcessingControlRequest() {
        pendingProcessingControl = nil
    }

    func requestProcessingControl(_ action: String) {
        guard runtimeState == .processing,
              action == "discard" || pendingProcessingControl == nil else { return }
        let token = currentProcessingControlToken
        pendingProcessingControl = action
        processingProgress = action == "discard"
            ? "Discard requested; finishing the current step safely…"
            : "Skip requested; finishing the current step safely…"
        Task { [weak self] in
            guard let self,
                  self.processingControlRequestIsCurrent(token, action: action) else { return }
            do {
                try await self.bridge.send(
                    command: self.processingControlCommand(action), payload: [:])
                guard self.processingControlRequestIsCurrent(token, action: action) else { return }
                self.errorMessage = nil
            } catch {
                self.settleProcessingControlFailure(error, action: action, token: token)
            }
        }
    }

    private func processingControlCommand(_ action: String) -> String {
        action == "discard" ? "discard_processing" : "skip_processing"
    }

    private func processingControlRefusalCopy(_ action: String) -> String {
        action == "discard"
            ? "This recording can’t be discarded right now. Try again after the current step finishes."
            : "This step can’t be skipped right now. Try again after the current step finishes."
    }

    private func isInvalidStateFailure(_ error: Error) -> Bool {
        guard let typed = error as? ScarecrowBridgeClientError,
              case .commandFailed(_, let code) = typed else { return false }
        return code == "invalid_state"
    }

    private func processingControlRequestIsCurrent(
        _ token: ProcessingControlRequestToken, action: String
    ) -> Bool {
        runtimeState == .processing && token == currentProcessingControlToken
            && pendingProcessingControl == action
    }

    /// A rejected `skip_processing` / `discard_processing` reply carried by a
    /// `command_error` event. Returns true when the event was such a refusal
    /// and its owner-facing handling consumed it.
    ///
    /// The reply text names the wire command. A refusal that lands after the
    /// run ended belongs to a request the finish already superseded, so it is
    /// dropped whole and the finish outcome stays authoritative. While the run
    /// still processes the refusal is real, so it becomes copy that names the
    /// action instead of the command. Other command failures keep their path.
    func consumeProcessingControlRefusal(_ event: ScarecrowBridgeEvent) -> Bool {
        guard let command = event.responseCommand,
              command == "skip_processing" || command == "discard_processing",
              event.errorCode == "invalid_state" else { return false }
        guard runtimeState == .processing else { return true }
        let action = command == "discard_processing" ? "discard" : "skip"
        // A late refusal from a superseded control cannot overwrite the newer
        // request's state or an error it already settled.
        if let pendingProcessingControl, pendingProcessingControl != action { return true }
        if pendingProcessingControl == nil, errorMessage != nil { return true }
        pendingProcessingControl = nil
        processingProgress = nil
        errorMessage = processingControlRefusalCopy(action)
        return true
    }

    /// A completion from an older run is ignored: the finish event's outcome
    /// (or a failure the run already reported) stays authoritative. A live
    /// `invalid_state` refusal becomes owner-facing copy without the command
    /// identifier; every other live failure keeps its original message.
    private func settleProcessingControlFailure(
        _ error: Error, action: String, token: ProcessingControlRequestToken
    ) {
        guard processingControlRequestIsCurrent(token, action: action) else { return }
        pendingProcessingControl = nil
        if isInvalidStateFailure(error) {
            processingProgress = nil
            errorMessage = processingControlRefusalCopy(action)
            return
        }
        record(error)
    }
}
