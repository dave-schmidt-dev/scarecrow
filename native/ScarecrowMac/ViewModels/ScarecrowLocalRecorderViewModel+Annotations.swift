import AppKit
import AVFAudio
import CloudKit
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import ScarecrowShared

extension ScarecrowLocalRecorderViewModel {
    /// The degraded card's copy: the failure in one plain sentence when the
    /// diagnostic names a known kind, never the diagnostic itself.
    var connectionDegradedCopy: String {
        "\(degradedFailureKind?.plainSentence ?? "Recorder isn’t available.") Select Retry to reconnect."
    }

    func submitAnnotation(_ kind: ScarecrowMacAnnotationCategory) {
        let draft: String
        switch kind {
        case .context: draft = contextText
        case .task: draft = taskText
        case .speakers: draft = speakerHints
        case .notes: draft = noteText
        case .name: draft = sessionName
        }
        createAnnotation(kind, text: draft) { [weak self] _ in
            guard let self else { return }
            switch kind {
            case .context: if self.contextText == draft { self.contextText = "" }
            case .task: if self.taskText == draft { self.taskText = "" }
            case .speakers: if self.speakerHints == draft { self.speakerHints = "" }
            case .notes: if self.noteText == draft { self.noteText = "" }
            // Session name is also the start payload, so it remains available
            // for the active recording after its annotation is confirmed.
            case .name: break
            }
        }
    }

    /// Creates a durable annotation before revealing it in the local session list.
    ///
    /// Returns true when a send began. `retryWhenBusy` resends once if the recorder reports it is
    /// still busy, the case for the first command after a start; `onFailure` runs once when the
    /// recorder did not confirm the annotation.
    @discardableResult
    public func createAnnotation(
        _ category: ScarecrowMacAnnotationCategory,
        text: String,
        retryWhenBusy: Bool = false,
        onSuccess: @escaping @MainActor (ScarecrowMacSavedAnnotation) -> Void = { _ in },
        onFailure: (@MainActor () -> Void)? = nil
    ) -> Bool {
        guard runtimeState == .recording || runtimeState == .paused else { return false }
        let value = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !value.isEmpty || category.flagsMomentWhenEmpty else { return false }
        if category == .name, let existing = savedAnnotations.first(where: { $0.command == "name" }) {
            updateAnnotation(existing, text: text, onSuccess: onSuccess)
            return true
        }
        guard beginAnnotationMutation(label: "Saving…") else { return false }
        annotationNotice = nil
        let payloadValue = value.isEmpty ? "" : value
        let requestEpoch = annotationEpoch
        let annotation = ScarecrowMacSavedAnnotation(
            command: category.command,
            text: payloadValue,
            elapsed: elapsed,
            source: "mac")
        Task {
            defer { finishAnnotationMutation() }
            var attemptsLeft = retryWhenBusy ? 2 : 1
            while true {
                do {
                    try await bridge.send(command: category.command, payload: [
                        "annotation_id": annotation.id.uuidString,
                        "source": annotation.source,
                        "text": payloadValue,
                    ])
                    guard requestEpoch == annotationEpoch else {
                        ScarecrowLog.shared.debug(
                            ScarecrowLogCategory.bridge,
                            "Discarding annotation create from a previous session")
                        return
                    }
                    savedAnnotations.append(annotation)
                    if category == .speakers { participantsNoteConfirmed() }
                    if category == .name {
                        sessionName = payloadValue
                    }
                    showAnnotationSuccessNotice("\(category.title) saved.")
                    onSuccess(annotation)
                    return
                } catch {
                    attemptsLeft -= 1
                    if attemptsLeft > 0, (error as? ScarecrowBridgeClientError)?.isRecorderBusy == true {
                        // The recorder still owns its command slot; the same annotation id makes
                        // the resend safe.
                        try? await Task.sleep(for: .milliseconds(150))
                        if requestEpoch == annotationEpoch, canAnnotate { continue }
                    }
                    if requestEpoch == annotationEpoch {
                        annotationNoticeIsError = true
                        annotationNotice = "Couldn’t save \(category.title.lowercased()). Check the recorder and try Save again."
                        onFailure?()
                    }
                    record(error)
                    return
                }
            }
        }
        return true
    }

    /// Shows a success notice and clears it after `annotationNoticeClearDelay`.
    /// Any later notice assignment (including `nil`) cancels the pending clear.
    func showAnnotationSuccessNotice(_ text: String) {
        annotationNoticeIsError = false
        annotationNotice = text
        let delay = annotationNoticeClearDelay
        annotationNoticeClearTask = Task { [weak self] in
            try? await Task.sleep(for: delay)
            guard !Task.isCancelled, let self else { return }
            self.annotationNotice = nil
        }
    }

    /// Appends an update event, then replaces the local projection on success.
    public func updateAnnotation(
        _ annotation: ScarecrowMacSavedAnnotation,
        text: String,
        onSuccess: @escaping @MainActor (ScarecrowMacSavedAnnotation) -> Void = { _ in },
        onFailure: (@MainActor () -> Void)? = nil
    ) {
        let value = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !value.isEmpty else { return }
        guard beginAnnotationMutation(label: "Updating…") else { return }
        annotationNotice = nil
        let requestEpoch = annotationEpoch
        let updated = annotation.updating(text: value)
        if annotation.command == "speaker" { speakersMutationAwaitingReply = true }
        Task {
            defer { finishAnnotationMutation() }
            do {
                try await bridge.send(command: "annotation_update", payload: [
                    "annotation_id": annotation.id.uuidString,
                    "operation_id": UUID().uuidString,
                    "source": annotation.source,
                    "text": value,
                ])
                guard requestEpoch == annotationEpoch else {
                    ScarecrowLog.shared.debug(
                        ScarecrowLogCategory.bridge,
                        "Discarding annotation update from a previous session")
                    return
                }
                guard let index = savedAnnotations.firstIndex(where: { $0.id == annotation.id }) else {
                    // The update reached the recorder, but this id is no longer
                    // in the local list (e.g. deleted from elsewhere). Silence
                    // here would look like the edit vanished with no cause.
                    annotationNoticeIsError = true
                    annotationNotice = "\(annotation.categoryTitle) was updated, but is no longer in this session’s list."
                    onFailure?()
                    return
                }
                savedAnnotations[index] = updated
                if annotation.command == "speaker" { participantsNoteConfirmed() }
                if annotation.command == "name" {
                    sessionName = value
                }
                showAnnotationSuccessNotice("\(annotation.categoryTitle) updated.")
                onSuccess(updated)
            } catch {
                speakersMutationAwaitingReply = false
                if requestEpoch == annotationEpoch {
                    annotationNoticeIsError = true
                    annotationNotice = "Couldn’t update \(annotation.categoryTitle.lowercased()). Check the recorder and try Save again."
                    onFailure?()
                }
                record(error)
            }
        }
    }

    /// Appends a delete event, then removes the local projection on success.
    public func deleteAnnotation(
        _ annotation: ScarecrowMacSavedAnnotation,
        onSuccess: @escaping @MainActor () -> Void = {}
    ) {
        guard beginAnnotationMutation(label: "Deleting…") else { return }
        annotationNotice = nil
        if annotation.command == "speaker" { speakersMutationAwaitingReply = true }
        Task {
            defer { finishAnnotationMutation() }
            do {
                try await bridge.send(command: "annotation_delete", payload: [
                    "annotation_id": annotation.id.uuidString,
                    "operation_id": UUID().uuidString,
                    "source": annotation.source,
                ])
                savedAnnotations.removeAll { $0.id == annotation.id }
                if annotation.command == "name" {
                    sessionName = ""
                }
                showAnnotationSuccessNotice("\(annotation.categoryTitle) deleted.")
                onSuccess()
            } catch {
                speakersMutationAwaitingReply = false
                annotationNoticeIsError = true
                annotationNotice = "Couldn’t delete \(annotation.categoryTitle.lowercased()). Check the recorder and try Delete again."
                record(error)
            }
        }
    }

    private func beginAnnotationMutation(label: String) -> Bool {
        guard !isAnnotationMutationInFlight else { return false }
        isAnnotationMutationInFlight = true
        annotationMutationLabel = label
        return true
    }

    private func finishAnnotationMutation() {
        isAnnotationMutationInFlight = false
        annotationMutationLabel = nil
        // Staged Participants wait for any other annotation write to finish.
        flushStagedParticipants()
    }

    func command(
        _ name: String,
        payload: [String: String] = [:],
        reportFailure: Bool = true,
        onFailure: (@MainActor () -> Void)? = nil,
        onSuccess: (@MainActor () -> Void)? = nil
    ) {
        let audioEpoch = captureEpoch
        let isAudio = ["switch_input", "mute", "gain"].contains(name)
        Task {
            guard !isAudio || audioEpoch == captureEpoch else { return }
            do {
                try await bridge.send(command: name, payload: payload)
                guard !isAudio || audioEpoch == captureEpoch else { return }
                clearTransientRecorderFailure(command: name)
                onSuccess?()
            }
            catch {
                guard !isAudio || audioEpoch == captureEpoch else { return }
                if name == "pause",
                   error as? ScarecrowBridgeClientError == .commandFailed(
                       "Recorder response timed out.") {
                    if runtimeState == .paused {
                        clearTransientRecorderTimeout(command: name)
                        return
                    }
                    if runtimeState == .recording {
                        // The bridge timeout abandons only its waiter. The
                        // recorder may still own the Pause operation; keep
                        // the control pending so another tap cannot collide.
                        recordCommandFailure(error, command: name)
                        return
                    }
                }
                onFailure?()
                if name == "start",
                   runtimeState == .recording,
                   error as? ScarecrowBridgeClientError == .commandFailed(
                       "Recorder response timed out.") {
                    clearTransientRecorderTimeout(command: name)
                    return
                }
                if reportFailure { recordCommandFailure(error, command: name) }
            }
        }
    }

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
        if case .degraded(let reason) = connection {
            degradedFailureKind = ScarecrowBridgeDiagnostic.failureKind(inPresentation: reason)
        } else {
            degradedFailureKind = nil
        }
        switch connection {
        case .disconnected:
            if recorderSessionInterrupted {
                status = "Recorder session interrupted — reconnecting…"
                errorMessage = "Recorder session interrupted — recover it from Recordings."
            } else {
                if !isRetrying { status = "Local recorder disconnected" }
                errorMessage = nil
            }
        case .connecting:
            status = recorderSessionInterrupted
                ? "Recorder session interrupted — reconnecting…"
                : "Starting local recorder…"
            isRetrying = true
            if !recorderSessionInterrupted { errorMessage = nil }
        case .connected:
            status = recorderSessionInterrupted
                ? "Recorder session interrupted — checking recovery…"
                : "Local recorder ready"
            isRetrying = false
            if !recorderSessionInterrupted { errorMessage = nil }
        case .restarting(let attempt):
            status = "Recorder interrupted — restart \(attempt) of 3"
            isRetrying = true
            errorMessage = recorderSessionInterrupted
                ? "Recorder session interrupted — recover it from Recordings."
                : nil
        case .degraded(let reason):
            status = recorderSessionInterrupted
                ? "Recorder session interrupted — recovery required"
                : "Recorder unavailable"
            isRetrying = false
            errorMessage = recorderSessionInterrupted
                ? "Recorder session interrupted — recover it from Recordings."
                : connectionDegradedCopy
            ScarecrowLog.shared.warning(ScarecrowLogCategory.bridge, reason)
        }
    }

    /// Runtime states in which a capture session owns the on-screen telemetry.
    static let activeRuntimeStates: Set<ScarecrowBridgeRuntimeState> = [
        .recording, .paused, .processing,
    ]
    /// Runtime states that end a capture session. `.error` is deliberately absent:
    /// a failed session keeps its transcript and drafts so a retry is not punitive.
    private static let terminalRuntimeStates: Set<ScarecrowBridgeRuntimeState> = [
        .idle, .stopped, .discarded,
    ]
    private static let diagnosticCommandNames: Set<String> = [
        "annotations", "annotation_create", "annotation_delete", "annotation_update",
        "context", "discard", "discard_processing", "flush", "gain", "input_devices",
        "mute", "note", "pause", "recover", "resume", "skip_processing", "speaker",
        "speaker_recall", "start", "stop", "stop_without_summary", "switch_input", "task",
    ]

    private static func diagnosticErrorCode(_ errorCode: String?) -> String {
        guard let errorCode,
              !errorCode.isEmpty,
              errorCode.count <= 64,
              errorCode.unicodeScalars.allSatisfy({
                  (48...57).contains($0.value)
                      || (65...90).contains($0.value)
                      || (97...122).contains($0.value)
                      || $0.value == 45
                      || $0.value == 95
              }) else {
            return "unknown"
        }
        return errorCode
    }

    func recordRefusedCommandReply(_ event: ScarecrowBridgeEvent) {
        guard event.success == false else { return }
        let command = event.responseCommand.flatMap {
            Self.diagnosticCommandNames.contains($0) ? $0 : nil
        } ?? "unknown"
        let state = event.state?.rawValue ?? runtimeState.rawValue
        // Keep the diagnostic attributable without serializing response text,
        // request IDs, or payload fields into the native log.
        ScarecrowLog.shared.warning(
            ScarecrowLogCategory.bridge,
            "command_refused command=\(command) error_code=\(Self.diagnosticErrorCode(event.errorCode)) state=\(state)")
    }

    /// Applies a runtime state and clears per-session state on session boundaries.
    ///
    /// Without this, the view model accumulated one session's transcript, levels and
    /// drafts into the next: stopping or discarding left the previous session's
    /// transcript on screen, and starting again appended to it.
    func applyRuntimeState(_ state: ScarecrowBridgeRuntimeState) {
        guard runtimeState != state else { return }
        let previous = runtimeState
        runtimeState = state
        if state != .recording { isPausing = false }
        if state == .paused { clearTransientRecorderTimeout(command: "pause") }
        if state == .processing {
            // Reprocessing/recovery can begin without a new recording state. An
            // expired review belongs to the previous run and must not hide this one.
            reviewTimedOut = false
            reviewTimedOutSummary = nil
        }
        if state == .recording || Self.terminalRuntimeStates.contains(state) {
            isStarting = false
        }
        let wasActive = Self.activeRuntimeStates.contains(previous)
        if state == .recording && !wasActive {
            // Defensive: a fresh session never inherits stale telemetry, even if the
            // previous session ended without a terminal event reaching us.
            resetSessionTelemetry()
            processingSteps = []
            // A review draft kept after a failed run belongs to that recording only.
            reviewDraft = nil
            finishedRecordingAddress = nil
            failedRecordingAddress = nil
            reviewTimedOut = false
            reviewTimedOutSummary = nil
            sessionStart = Date()
            recorderSessionInterrupted = false
        }
        if state == .recording { flushStagedParticipants() }
        // A replacement bridge begins idle. It did not deliver a durable stop
        // for the active session this client was showing, so treating that
        // snapshot as a terminal transition would erase the only live view of
        // its transcript and drafts.
        if wasActive && state == .idle && recorderSessionInterrupted {
            status = "Recorder session interrupted — transcript and drafts are preserved. Recover it from Recordings."
            errorMessage = "Recorder session interrupted — recover it from Recordings."
            return
        }
        if wasActive && Self.terminalRuntimeStates.contains(state) {
            ScarecrowLog.shared.flush()
            resetSessionTelemetry()
            resetSessionDrafts()
            recorderSessionInterrupted = false
            // A warning/error raised during the ended session must not remain
            // attached to the next idle capture card. Connection degradation
            // is independent state and remains visible until the bridge
            // reports recovery.
            if case .degraded = connectionState {
                errorMessage = connectionDegradedCopy
                return
            }
            errorMessage = nil
        }
    }

    /// Replaces the local annotation list with the recorder's projection.
    ///
    /// Three snapshots must be refused, and each one is a real failure mode
    /// rather than a hypothetical: a reply about a session that has since
    /// ended (it would repaint the new session with the old one's notes), a
    /// reply older than an edit already applied locally (it would silently
    /// revert that edit), and a reply for a different session id than the one
    /// this list is already showing.
    func applyAnnotationSnapshot(_ event: ScarecrowBridgeEvent) {
        guard let annotations = event.annotations else { return }
        guard requestedAnnotationEpoch == annotationEpoch else {
            ScarecrowLog.shared.debug(
                ScarecrowLogCategory.bridge,
                "Discarding annotation snapshot from a previous session")
            return
        }
        let revision = event.annotationRevision ?? 0
        if revision < appliedAnnotationRevision {
            ScarecrowLog.shared.debug(
                ScarecrowLogCategory.bridge,
                "Discarding annotation snapshot older than a local edit")
            return
        }
        // The live session id arrives on the state event, so a reply from a
        // session that has since ended is refused even though the local list
        // was cleared at the boundary and no longer remembers it.
        if let known = annotationSessionID, let incoming = event.annotationSessionID,
           known != incoming {
            ScarecrowLog.shared.debug(
                ScarecrowLogCategory.bridge,
                "Discarding annotation snapshot for a different session")
            return
        }
        annotationSessionID = event.annotationSessionID ?? annotationSessionID
        appliedAnnotationRevision = revision
        let hadSavedName = savedAnnotations.contains { $0.command == "name" }
        savedAnnotations = annotations.compactMap { item in
            // An id the client cannot parse cannot be targeted by a later
            // edit or delete, so it is dropped rather than shown as editable.
            guard let id = UUID(uuidString: item.id) else { return nil }
            return ScarecrowMacSavedAnnotation(
                id: id, command: item.command, text: item.text,
                elapsed: item.elapsed, source: item.source)
        }
        if let nameAnnotation = savedAnnotations.first(where: { $0.command == "name" }) {
            sessionName = nameAnnotation.text
        } else if hadSavedName {
            // Another client deleted the Name; the header must not keep it.
            sessionName = ""
        }
        purgeDuplicateAnnotationEvents()
    }

    public var effectiveSessionName: String {
        if let annotation = savedAnnotations.first(where: { $0.command == "name" }) {
            let trimmed = annotation.text.trimmingCharacters(in: .whitespacesAndNewlines)
            if !trimmed.isEmpty { return trimmed }
        }
        let trimmed = sessionName.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed
    }

    /// Seconds of transcript history retained in memory: the 125-bucket,
    /// 5s-per-bucket display window plus one full bucket of slack so the
    /// oldest row on screen is never starved of lines mid-slice. The durable
    /// record is `transcript.jsonl` on disk, so trimming older in-memory
    /// lines loses nothing real.
    static let transcriptRetentionSeconds: Double =
        Double(ScarecrowTranscriptBucket.retainedRows + 1) * ScarecrowTranscriptBucket.span

}
