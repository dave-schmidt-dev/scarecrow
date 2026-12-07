import AppKit
import AVFAudio
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import ScarecrowShared

extension ScarecrowLocalRecorderViewModel {
    private var priorContextSeriesNotReadyMessage: String {
        "Series not ready. Open Context to refresh or start without it."
    }

    /// Whether a meeting type can be staged for the next fresh recording.
    public var canStageMeetingType: Bool {
        canStageParticipants && !isStarting
    }

    /// Chooses a meeting type for the next fresh recording without changing the saved default.
    public func stageMeetingType(_ type: ScarecrowMeetingType) {
        guard canStageMeetingType else { return }
        stagedMeetingType = type
    }

    /// Returns the next recording to the saved meeting type.
    public func clearStagedMeetingType() {
        guard canStageMeetingType else { return }
        stagedMeetingType = nil
    }

    public var canPause: Bool { runtimeState == .recording && !isPausing }
    public var canResume: Bool { runtimeState == .paused }
    public var canStop: Bool { runtimeState == .recording || runtimeState == .paused }
    public var canAnnotate: Bool { runtimeState == .recording || runtimeState == .paused }
    public var canChangeRecordingsDirectory: Bool {
        !isCheckingLegacyRecording && ![.recording, .paused, .processing].contains(runtimeState)
    }
    public var showsConnectionProgress: Bool {
        if isRetrying { return true }
        switch connectionState {
        case .connecting, .restarting: return true
        default: return false
        }
    }
    public var supportsAudioControls: Bool { capabilities.contains("audio_controls") || canSendMute || canSendLegacyGain || supportsCapturePreferences }
    public var supportsInputSelection: Bool { capabilities.contains("input_devices") }
    public var canSwitchInput: Bool {
        connectionState == .connected
            && supportsInputSelection
            && (capabilities.contains("switch_input") || capabilities.contains("audio_controls"))
            && hasLoadedInputDevices
            && canStop
    }
    public var supportsQuickStop: Bool { capabilities.contains("quick_stop") }
    public var supportsSpeakerRecall: Bool { capabilities.contains("speaker_recall") }
    public var unsupportedCapabilityMessage: String? {
        guard connectionState == .connected, !supportsAudioControls else { return nil }
        return "This recorder does not advertise audio controls. Update or reconnect the local recorder."
    }

    public func connect() async { await bridge.connect() }
    public func disconnect() { bridge.disconnect() }
    public func reconfigure(recordingsDirectory: URL) async {
        guard canChangeRecordingsDirectory else { return }
        status = "Switching recording folder…"
        await bridge.reconfigure(recordingsDirectory: recordingsDirectory.standardizedFileURL)
    }
    public func retryConnection() {
        isRetrying = true
        status = "Reconnecting local recorder…"
        bridge.disconnect()
        Task { await bridge.connect() }
    }

    public func refreshMicrophonePermission() {
        microphonePermissionState = microphonePermission.recordingPermission
        // Access granted in System Settings retires the banner and the error it explained.
        if microphonePermissionState == .allowed {
            showsMicrophoneDeniedNotice = false
            clearRecorderNotice(kind: .microphonePermissionDenied)
        }
    }

    public func requestMicrophonePermission() {
        guard microphonePermissionState == .notRequested,
              !isRequestingMicrophonePermission else { return }
        requestMicrophonePermission(startPayload: nil)
    }

    public func start() {
        guard canStart else { return }
        guard !priorContextModel.seriesModel.requiresPreparation else {
            status = priorContextSeriesNotReadyMessage
            errorMessage = priorContextSeriesNotReadyMessage
            return
        }
        let micSpeakerSnapshot = defaultMicSpeakers
        let micIdentitySnapshot = defaultMicSpeakerIdentity
        let meetingTypeSnapshot = nextMeetingType
        var payload: [String: String] = sessionName.isEmpty ? [:] : ["session_name": sessionName]
        // New recordings keep their state files inside the hidden state directory.
        payload["state_layout"] = "hidden"
        if meetingTypeSnapshot != .general {
            payload["meeting_type"] = meetingTypeSnapshot.rawValue
        }
        if supportsPriorContext,
           let seriesSettings = priorContextModel.seriesModel.prepareStartSettings() {
            do {
                let data = try JSONSerialization.data(
                    withJSONObject: seriesSettings, options: [.sortedKeys])
                guard let encoded = String(data: data, encoding: .utf8) else {
                    throw ScarecrowBridgeClientError.invalidFrame
                }
                payload["prior_context_series"] = encoded
            } catch {
                priorContextModel.seriesModel.startFailed()
                errorMessage = "Couldn't prepare remembered series. Refresh before starting."
                return
            }
        }
        isStarting = true
        startLifecycleLeaseActive = true
        prepareAgendaForStart()
        requestMicrophonePermission(
            startPayload: payload,
            defaultMicSpeakers: micSpeakerSnapshot,
            defaultMicSpeakerIdentity: micIdentitySnapshot,
            meetingType: meetingTypeSnapshot)
    }

    private func requestMicrophonePermission(
        startPayload: [String: String]?,
        defaultMicSpeakers: [String]? = nil,
        defaultMicSpeakerIdentity: String? = nil,
        meetingType: ScarecrowMeetingType? = nil
    ) {
        isRequestingMicrophonePermission = true
        errorMessage = nil
        showsMicrophoneDeniedNotice = false
        status = "Requesting microphone access…"
        Task { @MainActor [weak self] in
            guard let self else { return }
            let granted = await microphonePermission.requestRecordingPermission()
            guard !Task.isCancelled else { return }
            isRequestingMicrophonePermission = false
            refreshMicrophonePermission()
            showsMicrophoneDeniedNotice = !granted
            guard granted else {
                priorContextModel.seriesModel.startFailed()
                isStarting = false
                finishStartLifecycleLease()
                status = "Microphone access required"
                setRecorderNotice(.microphoneDenied)
                return
            }
            status = "Microphone access allowed"
            guard let startPayload else { return }
            guard connectionState == .connected,
                  [.idle, .stopped, .discarded].contains(runtimeState) else {
                priorContextModel.seriesModel.startFailed()
                isStarting = false
                finishStartLifecycleLease()
                return
            }
            // The bridge bounds every command response. Await only the read
            // that already owns its one command slot; queued metadata stays
            // held by the lease and cannot turn this into an unbounded wait.
            await waitForInFlightAutomaticMetadataCommand()
            // Readiness may have changed while the prompt was up (a routing edit, a legacy
            // check), so the whole Start gate is re-read, not only connection and runtime.
            guard startGateReason == nil else {
                priorContextModel.seriesModel.startFailed()
                isStarting = false
                finishStartLifecycleLease()
                return
            }
            guard !priorContextModel.seriesModel.requiresPreparation else {
                priorContextModel.seriesModel.startFailed()
                isStarting = false
                finishStartLifecycleLease()
                status = priorContextSeriesNotReadyMessage
                errorMessage = priorContextSeriesNotReadyMessage
                return
            }
            if startPayload["prior_context_series"] != nil && !supportsPriorContext {
                priorContextModel.seriesModel.startFailed()
                isStarting = false
                finishStartLifecycleLease()
                status = "Recorder series support changed. Reconnect and refresh before starting."
                return
            }
            var startCommandPayload = startPayload
            let micDefaults = ScarecrowRecordingDefaults.micSpeakerDefaultsForStart(
                defaultMicSpeakers: defaultMicSpeakers ?? [],
                staged: stagedParticipants,
                wasExplicitlyStaged: participantsWereExplicitlyStaged)
            if !micDefaults.isEmpty {
                do {
                    let encoded = try JSONEncoder().encode(micDefaults)
                    startCommandPayload["mic_speaker_defaults"] = String(decoding: encoded, as: UTF8.self)
                } catch {
                    priorContextModel.seriesModel.startFailed()
                    isStarting = false
                    finishStartLifecycleLease()
                    errorMessage = error.localizedDescription
                    return
                }
            }
            if let micIdentity = ScarecrowRecordingDefaults.micSpeakerDefaultIdentityForStart(
                defaultIdentity: defaultMicSpeakerIdentity,
                staged: stagedParticipants,
                wasExplicitlyStaged: participantsWereExplicitlyStaged
            ) {
                startCommandPayload["mic_speaker_default_identity"] = micIdentity
            }
            if recordingDefaultsStore.automaticReports {
                startCommandPayload["automatic_report"] = "true"
                startCommandPayload["automatic_report_template"] = recordingDefaultsStore.automaticReportTemplate
            }
            let previousRecordingMeetingType = recordingMeetingType
            if let meetingType {
                recordingMeetingType = meetingType
            }
            status = "Preparing recording resources…"
            command(
                "start",
                payload: startCommandPayload,
                onFailure: { [weak self] in
                    guard let self else { return }
                    isStarting = false
                    if !Self.activeRuntimeStates.contains(runtimeState) {
                        recordingMeetingType = previousRecordingMeetingType
                    }
                    priorContextModel.seriesModel.startFailed()
                    finishStartLifecycleLease()
                },
                onSuccess: { [weak self] in
                    self?.finishStartLifecycleLease()
                })
        }
    }
    public func pause() {
        guard canPause else { return }
        isPausing = true
        status = "Pausing…"
        command(
            "pause",
            onFailure: { [weak self] in self?.isPausing = false })
    }
    public func resume() { command("resume") }
    public func stop() { command("stop") }
    public func stopWithoutSummary() {
        guard canStop else { return }
        guard supportsQuickStop else {
            errorMessage = "This recorder does not advertise quick stop. Update or reconnect the local recorder."
            return
        }
        command("stop_without_summary")
    }
    public func discard() {
        if runtimeState == .processing {
            requestProcessingControl("discard")
        } else {
            command("discard")
        }
    }
    public func skipProcessing() { requestProcessingControl("skip") }
    public func flush() { command("flush") }
    public func refreshInputDevices(reportFailure: Bool = true) {
        command("input_devices", reportFailure: reportFailure)
    }
    /// The transcript view reports whether its bottom sentinel is visible,
    /// i.e. whether the owner is at the live edge or has scrolled up.
    public func setIsFollowingTranscript(_ following: Bool) {
        isFollowingTranscript = following
    }
    /// "Jump to latest" -- resumes auto-scroll on the next appended line.
    public func jumpToLatestTranscript() {
        isFollowingTranscript = true
    }
    /// Asks the recorder what the durable annotation history currently means.
    ///
    /// The saved-annotation list is maintained optimistically, so a client
    /// that connects to a capture already in progress, or reconnects after a
    /// dropped socket, would otherwise show an empty pane over a session full
    /// of notes. Replaying the projection is the only correct repair:
    /// reissuing the create/update/delete commands would duplicate operations.
    public func refreshAnnotations(reportFailure: Bool = true) {
        guard Self.activeRuntimeStates.contains(runtimeState) else { return }
        requestedAnnotationEpoch = annotationEpoch
        command("annotations", reportFailure: reportFailure)
    }

    /// Serializes best-effort metadata reads that the recorder admits one at a
    /// time. Each session epoch schedules at most one read of each kind. An
    /// annotation failure is isolated so input discovery still runs.
    func refreshAutomaticMetadata(annotations: Bool, inputDevices: Bool) {
        guard connectionState == .connected else { return }
        let epoch = annotationEpoch
        if annotations,
           Self.activeRuntimeStates.contains(runtimeState),
           requestedAutomaticAnnotationEpoch != epoch {
            requestedAutomaticAnnotationEpoch = epoch
            pendingAutomaticAnnotationEpoch = epoch
            // Some peers publish the snapshot event before the send waiter
            // resumes. Correlate it at scheduling time so that early reply
            // is judged against the session that requested it.
            requestedAnnotationEpoch = epoch
        }
        if inputDevices,
           supportsInputSelection,
           requestedAutomaticInputEpoch != epoch {
            requestedAutomaticInputEpoch = epoch
            pendingAutomaticInputEpoch = epoch
        }
        guard !startLifecycleLeaseActive,
              automaticMetadataRefreshTask == nil else { return }
        automaticMetadataRefreshTask = Task { @MainActor [weak self] in
            await self?.drainAutomaticMetadataRefreshes()
        }
    }

    private func drainAutomaticMetadataRefreshes() async {
        while connectionState == .connected, !startLifecycleLeaseActive {
            if await drainCaptureCommand() { continue }
            if let epoch = pendingAutomaticAnnotationEpoch {
                pendingAutomaticAnnotationEpoch = nil
                guard epoch == annotationEpoch,
                      Self.activeRuntimeStates.contains(runtimeState) else { continue }
                requestedAnnotationEpoch = epoch
                do {
                    try await sendAutomaticMetadataCommand("annotations")
                    clearTransientRecorderFailure(command: "annotations")
                } catch {
                    // Input inventory is independent and is still attempted below.
                }
                continue
            }
            if let epoch = pendingAutomaticInputEpoch {
                pendingAutomaticInputEpoch = nil
                guard epoch == annotationEpoch,
                      connectionState == .connected,
                      supportsInputSelection else { continue }
                await sendAutomaticInputInventory(epoch: epoch)
                continue
            }
            break
        }
        automaticMetadataRefreshTask = nil
        if connectionState == .connected, !startLifecycleLeaseActive,
           pendingAutomaticAnnotationEpoch != nil || pendingAutomaticInputEpoch != nil || pendingCaptureRead || (queuedCaptureEdit != nil && canEditCapturePreferences && !captureRefreshRequired) {
            automaticMetadataRefreshTask = Task { @MainActor [weak self] in
                await self?.drainAutomaticMetadataRefreshes()
            }
        }
    }

    private func waitForInFlightAutomaticMetadataCommand() async {
        guard automaticMetadataCommandInFlight,
              let task = automaticMetadataRefreshTask else { return }
        await task.value
    }

    private func sendAutomaticMetadataCommand(_ name: String) async throws {
        automaticMetadataCommandInFlight = true
        defer { automaticMetadataCommandInFlight = false }
        try await bridge.send(command: name, payload: [:])
    }

    private func finishStartLifecycleLease() {
        startLifecycleLeaseActive = false
        requestCaptureSnapshot()
        refreshAutomaticMetadata(
            annotations: Self.activeRuntimeStates.contains(runtimeState),
            inputDevices: supportsInputSelection)
        // Participants typed before Record wait for the recorder to finish starting.
        flushStagedParticipants()
        flushStagedAgenda()
    }

    /// A user action may briefly own the recorder's command slot. Retry input
    /// discovery once after that lease can resolve, then stop; every other
    /// failure remains best effort and a reconnect can schedule a fresh read.
    private func sendAutomaticInputInventory(epoch: Int) async {
        guard !startLifecycleLeaseActive else { return }
        do {
            try await sendAutomaticMetadataCommand("input_devices")
            clearTransientRecorderFailure(command: "input_devices")
        } catch {
            guard (error as? ScarecrowBridgeClientError)?.isRecorderBusy == true,
                  !startLifecycleLeaseActive else { return }
            try? await Task.sleep(for: .milliseconds(150))
            guard epoch == annotationEpoch,
                  connectionState == .connected,
                  !startLifecycleLeaseActive,
                  supportsInputSelection else { return }
            do {
                try await sendAutomaticMetadataCommand("input_devices")
                clearTransientRecorderFailure(command: "input_devices")
            } catch {
                // One retry is the limit for this session epoch.
            }
        }
    }
    public func switchInput(to id: Int) {
        guard canSwitchInput, inputDevices.contains(where: { $0.id == id }) else { return }
        pendingInputID = id
        sendAudioCommand("switch_input", payload: ["device_id": String(id)])
    }
    public func setMuted(source: String, muted: Bool) {
        guard canSendMute, ["mic", "sys"].contains(source) else { return }
        if source == "mic" { pendingMicMute = muted } else { pendingSystemMute = muted }
        sendAudioCommand("mute", payload: ["source": source, "muted": String(muted)])
    }
    public func setGain(source: String, preset: String) {
        guard let gain = ScarecrowCaptureGainPreset(rawValue: preset),
              ["mic", "sys"].contains(source) else { return }
        if supportsCapturePreferences {
            editCapturePreferences(source == "mic" ? .init(micGain: gain) : .init(sysGain: gain))
        } else if canSendLegacyGain {
            sendAudioCommand("gain", payload: ["source": source, "preset": preset])
        }
    }
    public func recoverProcessing(sessionID: String) {
        // Targeted recovery asks the runtime to resume one named protected
        // session in place. It must never disconnect the bridge: a bare
        // reconnect would kill the very work Reprocess/Resume Decision
        // claims to resume, and would recover whatever session the runtime
        // discovers rather than the one the user selected.
        guard !isCheckingLegacyRecording, runtimeState != .processing else { return }
        command("recover", payload: ["session_dir": sessionID])
    }

    public func reprocessLegacyRecording(sessionID: String, markerDigest: String) {
        let digestBytes = markerDigest.utf8
        guard !isCheckingLegacyRecording, !isStarting, !isRequestingMicrophonePermission,
              ![.recording, .paused, .processing].contains(runtimeState),
              digestBytes.count == 64,
              digestBytes.allSatisfy({ (0x30...0x39).contains($0) || (0x61...0x66).contains($0) })
        else {
            return
        }
        // The response can refresh the catalog projection before this callback.
        // Retire only the semantic notice owned when this request was admitted.
        let admittedNotice = recorderNotice
        isCheckingLegacyRecording = true
        command("recover", payload: [
            "session_dir": sessionID,
            "action": "reprocess_legacy",
            "expected_marker_digest": markerDigest,
        ], onFailure: { [weak self] in
            self?.isCheckingLegacyRecording = false
        }, onSuccess: { [weak self] in
            self?.isCheckingLegacyRecording = false
            if let admittedNotice, case .legacyRecovery = admittedNotice.kind {
                self?.clearRecorderNotice(matching: admittedNotice)
            }
            self?.legacyRecoveryNotice = nil
            self?.processingProgress = "Reprocessing started with a new decision flow"
        })
    }

    public func recallSpeakers() {
        guard supportsSpeakerRecall else { return }
        command("speaker_recall")
    }

    public func submitContext() { submitAnnotation(.context) }
    public func submitTask() { submitAnnotation(.task) }
    public func submitSpeakerHints() { submitAnnotation(.speakers) }
    public func submitNote() { submitAnnotation(.notes) }
    public func submitName() { submitAnnotation(.name) }

    public func resolveDecision(accepted: Bool) {
        guard let request = pendingDecision else { return }
        let value = decisionText.trimmingCharacters(in: .whitespacesAndNewlines)
        submitDecision(request, value: value, accepted: accepted)
    }

    public func acceptSpeakerSuggestion() {
        guard let request = pendingDecision,
              request.kind.caseInsensitiveCompare("speaker") == .orderedSame,
              let suggestion = request.suggestion else { return }
        submitDecision(request, value: suggestion.name, accepted: true)
    }

    /// Speaker and other one-shot decisions; the review page answers through `submitReview`.
    private func submitDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool) {
        let requestID = request.id
        Task {
            do {
                try await bridge.sendDecision(request, value: value, accepted: accepted, note: nil)
                errorMessage = nil
                guard pendingDecision?.id == requestID else {
                    ScarecrowLog.shared.debug(
                        ScarecrowLogCategory.bridge,
                        "Discarding decision ack for a request no longer on screen")
                    return
                }
                pendingDecision = nil
                decisionText = ""
            } catch {
                record(error)
            }
        }
    }

}
