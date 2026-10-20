import AVFoundation
import Combine
import CryptoKit
import Foundation
import ScarecrowShared
import SwiftUI
import UIKit

extension ScarecrowiOSViewModel {
    public var liveTranscriptDisplayText: String {
        liveTranscripts
            .filter { transcript in
                let isCompleteCommand = ScarecrowSpokenAnnotationCommand.parse(transcript.text) != nil
                let isVolatileCommandPrefix = !transcript.isFinal &&
                    ScarecrowSpokenAnnotationCommand.isCommandOrPrefix(transcript.text)
                return !isCompleteCommand && !isVolatileCommandPrefix
            }
            .map(\.text)
            .joined(separator: " ")
    }

    /// Applies commands only after Speech marks an utterance final. Speaker
    /// hints and tasks append as lines; context, note, and title replace their
    /// draft. A finalized time range is applied at most once.
    public func receiveTranscripts(_ transcripts: [ScarecrowSpeechTranscript]) {
        receiveTranscripts(transcripts, generation: captureGeneration)
    }

    func receiveTranscripts(
        _ transcripts: [ScarecrowSpeechTranscript],
        generation: Int,
        allowingFrozenCapture: Bool = false
    ) {
        guard generation == captureGeneration,
              allowingFrozenCapture || frozenCaptureGeneration != generation else { return }
        liveTranscripts = transcripts
        for transcript in transcripts where transcript.isFinal {
            acceptFinalTranscript(transcript)
            guard !appliedSpokenCommandTranscriptIDs.contains(transcript.id),
                  let command = ScarecrowSpokenAnnotationCommand.parse(transcript.text) else { continue }
            appliedSpokenCommandTranscriptIDs.insert(transcript.id)
            acceptSpokenCommand(command)
            lastSpokenCommandConfirmation = "Captured \(command.name.confirmationName)"
        }
    }

    private func acceptFinalTranscript(_ transcript: ScarecrowSpeechTranscript) {
        let start = Int64((transcript.startSeconds * 1_000).rounded())
        let end = Int64((transcript.endSeconds * 1_000).rounded())
        guard end >= start else { return }
        let rangeKey = "\(start):\(end)"
        guard acceptedTranscriptTexts[rangeKey] != transcript.text else { return }
        acceptedTranscriptTexts[rangeKey] = transcript.text
        nextCaptureCommitSequence += 1
        acceptedCaptureEvents.append(.transcriptSegment(
            text: transcript.text,
            rangeStartMilliseconds: start,
            rangeEndMilliseconds: end,
            captureOffsetMilliseconds: start,
            commitSequence: nextCaptureCommitSequence,
            timestamp: dateProvider()))
    }

    private func acceptSpokenCommand(_ command: ScarecrowSpokenAnnotationCommand) {
        switch command.name {
        case .speakers:
            appendAnnotationLine(command.value, to: &annotationSpeakerHints)
            acceptAnnotationValue(annotationSpeakerHints, action: .speaker)
        case .context:
            annotationContext = command.value
            acceptAnnotationValue(command.value, action: .context)
        case .task:
            appendAnnotationLine(command.value, to: &annotationTasks)
            acceptAnnotationValue(annotationTasks, action: .task)
        case .note:
            annotationNotes = command.value
            acceptAnnotationValue(command.value, action: .note)
        case .title:
            recordingName = command.value
            acceptedTitle = command.value
            acceptedCaptureEvents.append(.context(
                text: command.value, key: "recording_name", timestamp: dateProvider()))
        }
    }

    /// Opens a separate editor draft. A dismissed sheet never changes the
    /// capture event log; Done and terminal Stop are the only editor commits.
    public func beginAnnotationEditor(_ action: ScarecrowAnnotationAction) {
        activeAnnotationEditor = action
        annotationEditorDraft = annotationValue(for: action)
    }

    public func commitAnnotationEditor(_ action: ScarecrowAnnotationAction) {
        guard activeAnnotationEditor == action else { return }
        setAnnotationValue(annotationEditorDraft, for: action)
        acceptAnnotationValue(annotationEditorDraft, action: action)
        activeAnnotationEditor = nil
    }

    public func discardAnnotationEditor(_ action: ScarecrowAnnotationAction) {
        guard activeAnnotationEditor == action else { return }
        activeAnnotationEditor = nil
        annotationEditorDraft = ""
    }

    public func discardAnnotationEditor() {
        guard activeAnnotationEditor != nil else { return }
        activeAnnotationEditor = nil
        annotationEditorDraft = ""
    }

    private func annotationValue(for action: ScarecrowAnnotationAction) -> String {
        switch action {
        case .speaker: return annotationSpeakerHints
        case .context: return annotationContext
        case .task: return annotationTasks
        case .note: return annotationNotes
        }
    }

    private func setAnnotationValue(_ value: String, for action: ScarecrowAnnotationAction) {
        switch action {
        case .speaker: annotationSpeakerHints = value
        case .context: annotationContext = value
        case .task: annotationTasks = value
        case .note: annotationNotes = value
        }
    }

    private func acceptAnnotationValue(_ value: String, action: ScarecrowAnnotationAction) {
        let normalized = value.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !normalized.isEmpty, acceptedAnnotationValues[action] != normalized else { return }
        acceptedAnnotationValues[action] = normalized
        switch action {
        case .speaker:
            for (index, name) in nonemptyLines(normalized).enumerated() {
                acceptedCaptureEvents.append(.speakerHint(
                    label: "SPEAKER_\(String(format: "%02d", index))", name: name, timestamp: dateProvider()))
            }
        case .context:
            acceptedCaptureEvents.append(.context(text: normalized, timestamp: dateProvider()))
        case .task:
            for task in nonemptyLines(normalized) {
                acceptedCaptureEvents.append(.task(text: task, timestamp: dateProvider()))
            }
        case .note:
            acceptedDetails = normalized
            acceptedCaptureEvents.append(.note(text: normalized, timestamp: dateProvider()))
        }
    }

    private func commitOpenAnnotationDrafts() {
        if let activeAnnotationEditor {
            commitAnnotationEditor(activeAnnotationEditor)
        }
        let title = recordingName.trimmingCharacters(in: .whitespacesAndNewlines)
        if !title.isEmpty, acceptedTitle != title {
            acceptedTitle = title
            acceptedCaptureEvents.append(.context(
                text: title, key: "recording_name", timestamp: dateProvider()))
        }
        for action in [.note, .context, .task, .speaker] as [ScarecrowAnnotationAction] {
            acceptAnnotationValue(annotationValue(for: action), action: action)
        }
    }

    private func appendAnnotationLine(_ value: String, to draft: inout String) {
        draft = draft.isEmpty ? value : "\(draft)\n\(value)"
    }

    public func stopRecordingAndUpload() async {
        guard captureState == .recording, closingCaptureGeneration == nil,
              let recorder, let recordingURL, let startedAt = recordingStartedAt else { return }
        let generation = captureGeneration
        closingCaptureGeneration = generation
        isClosingCapture = true
        frozenCaptureGeneration = generation
        defer {
            if closingCaptureGeneration == generation { closingCaptureGeneration = nil; isClosingCapture = false }
        }
        elapsedTickerTask?.cancel()
        elapsedTickerTask = nil
        commitOpenAnnotationDrafts()
        let sessionID = recordingURL.deletingPathExtension().lastPathComponent
            .replacingOccurrences(of: "scarecrow-", with: "", options: .anchored)
        let intent = ScarecrowCaptureEnrollmentIntent(
            sessionID: sessionID, createdAt: startedAt, audioURL: recordingURL,
            stage: .closing, eventsAsset: .init(events: [
                .lifecycle(event: "recording_started", timestamp: startedAt)] + acceptedCaptureEvents),
            displayTitle: acceptedTitle, details: acceptedDetails,
            audioProvenClosed: false, speechFinalized: false, speechFailure: nil)
        // A failed intent write must never prevent microphone shutdown. The
        // worker retains its original marker until enrollment succeeds.
        try? enrollment.persist(intent)
        let closeOutcome = await recorder.close()
        // Admission cannot replace this capture while closingGeneration is
        // reserved. A stale completion must never clear a newer recorder.
        guard generation == captureGeneration else { return }
        self.recorder = nil
        recordingStartedAt = nil
        isRecordingPaused = false
        captureNotice = nil
        guard closeOutcome.isAudioProvenClosed else {
            audioOwnershipUnproven = true
            showCaptureFailure("Recording closure could not be verified. Recover the recording before starting another.", retry: false)
            discoverIncompleteCaptureAtLaunch()
            return
        }
        if let transcripts = closeOutcome.transcripts {
            receiveTranscripts(transcripts, generation: generation, allowingFrozenCapture: true)
        }
        let stoppedAt = dateProvider()
        elapsedSeconds = activeElapsedSeconds(at: stoppedAt)
        accumulatedActiveSeconds = elapsedSeconds
        activeSegmentStartedAt = nil
        let events = makeEventsAsset(startedAt: startedAt, stoppedAt: stoppedAt, closeOutcome: closeOutcome)
        // The immutable snapshot is complete. Release capture admission before
        // awaiting storage, so a pending save cannot own the next microphone.
        self.recordingURL = nil
        closingCaptureGeneration = nil
        isClosingCapture = false
        captureState = .idle
        do {
            let finalized = try enrollment.finalize(intent, outcome: closeOutcome, eventsAsset: events)
            pendingSaveCount = enrollment.pendingSaves.count
            try await saveCapture(finalized)
        } catch {
            showPendingSaveFailure(error)
        }
    }

    func showPendingSaveFailure(_ error: Error) {
        pendingSaveCount = enrollment.pendingSaves.count
        pendingSaveError = "Recording could not be saved: \(error.localizedDescription)"
    }

    public func retryPendingSaves() async {
        guard !isRetryingPendingSave else { return }
        isRetryingPendingSave = true
        defer { isRetryingPendingSave = false; pendingSaveCount = enrollment.pendingSaves.count }
        for intent in enrollment.pendingSaves {
            do { try await saveCapture(intent) } catch { showPendingSaveFailure(error) }
        }
    }

    func saveCapture(_ intent: ScarecrowCaptureEnrollmentIntent) async throws {
        let presentationGeneration = captureGeneration
        var pendingDelivery: PendingUpload?
        let enrolled = try await enrollment.enroll(intent, uploader: uploader) {
            guard intent.speechFinalized else { return }
            // Package before retiring the exact intent. A source/read failure
            // remains a pending save that Retry can repair without microphone IO.
            let sourceURL: URL
            if self.uploader.canReleaseCaptureStaging {
                sourceURL = try await self.uploader.recordingAssetURL(sessionID: intent.sessionID)
            } else {
                sourceURL = intent.audioURL
            }
            let data = try Data(contentsOf: sourceURL, options: .mappedIfSafe)
            let digest = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
            pendingDelivery = .init(sessionID: intent.sessionID, createdAt: intent.createdAt,
                audioURL: sourceURL,
                manifestURL: intent.audioURL.deletingPathExtension().appendingPathExtension("json"),
                byteCount: Int64(data.count), audioSHA256: digest)
        }
        guard enrolled else { return }
        pendingSaveCount = enrollment.pendingSaves.count
        if pendingSaveCount == 0 { pendingSaveError = nil }
        await refreshRecordings()
        guard intent.speechFinalized else {
            if captureGeneration == presentationGeneration, captureState != .recording {
                showDeliveryFailure(
                    "Recording audio was saved locally, but transcription is incomplete: \(intent.speechFailure ?? "Speech finalization was not proven.")",
                    sessionID: intent.sessionID, retry: false)
            }
            return
        }
        if let pendingDelivery { enqueueDelivery(pendingDelivery) }
    }

    public func retryUpload() async {
        if case let .failure(sessionID?, _) = deliveryState,
           let pendingUpload = cachedRetry(for: sessionID) {
            enqueueDelivery(pendingUpload)
            return
        }

        await refreshRecordings()
        guard let failed = recordings.first(where: {
            $0.state == .failed && $0.enabledActions.contains(.retryToMac)
        }) else {
            showDeliveryFailure(Self.notRetryableMessage, sessionID: nil, retry: false)
            return
        }
        await retryPersistedUpload(sessionID: failed.sessionID)
    }

    /// Retries a specific failed catalog row after a relaunch.
    public func retryUpload(sessionID: String) async {
        if let pendingUpload = cachedRetry(for: sessionID) {
            enqueueDelivery(pendingUpload)
            return
        }
        await refreshRecordings()
        guard recordings.contains(where: {
            $0.sessionID == sessionID &&
                ($0.enabledActions.contains(.retryToMac) || $0.enabledActions.contains(.sendToMac))
        }) else {
            showDeliveryFailure(Self.notRetryableMessage, sessionID: sessionID, retry: false)
            return
        }
        await retryPersistedUpload(sessionID: sessionID)
    }

    /// The in-memory retry for a capture, unless its row has since been
    /// delivered or rejected. A stale entry is dropped so the caller falls
    /// back to the row's own eligibility.
    private func cachedRetry(for sessionID: String) -> PendingUpload? {
        guard let pending = pendingUploads[sessionID] else { return nil }
        if let row = recordings.first(where: { $0.sessionID == sessionID }),
           !row.enabledActions.contains(.retryToMac), !row.enabledActions.contains(.sendToMac) {
            pendingUploads[sessionID] = nil
            return nil
        }
        return pending
    }

    static let notRetryableMessage =
        "This recording can't be sent to the Mac. It stays on this iPhone, and Share Audio still works."

    /// Number of recordings a "Retry all" would attempt.
    public var pendingDeliveryCount: Int {
        ScarecrowPendingDelivery.eligibleSessionIDs(in: recordings).count
    }

    /// Starts one unprompted drain unless one is already running. Runs after
    /// `prepare()` at launch and whenever the scene becomes active.
    public func schedulePendingDelivery() {
        guard pendingDeliveryTask == nil else { return }
        pendingDeliveryTask = Task { [weak self] in
            await self?.deliverPending(presentingFailures: false)
            self?.pendingDeliveryTask = nil
        }
    }

    func waitForScheduledPendingDelivery() async {
        await pendingDeliveryTask?.value
    }

    /// The user-initiated drain behind "Retry all". Failures are shown.
    public func retryAllPending() async {
        await deliverPending(presentingFailures: true)
    }

    /// Sends eligible library rows one at a time, oldest first. An unprompted
    /// run needs a paired Mac and stays quiet: rows carry the outcome, and no
    /// failure card appears just because the Mac is not nearby.
    private func deliverPending(presentingFailures: Bool) async {
        guard !isDeliveringPending, isIdleForPendingDelivery,
              presentingFailures || uploader.canAttemptAutomaticDelivery else { return }
        isDeliveringPending = true
        defer { isDeliveringPending = false }
        await refreshRecordings()
        var lastFailure: (sessionID: String, error: Error)?
        for sessionID in ScarecrowPendingDelivery.eligibleSessionIDs(in: recordings) {
            guard isIdleForPendingDelivery else { break }
            do {
                _ = try await backgroundTasks.runDelivery(named: "Scarecrow delivery") { [uploader] in
                    try await uploader.retryPersistedUpload(sessionID: sessionID, onProgress: { _ in })
                }
                await refreshRecordings()
                reconcileDrainedDelivery(sessionID: sessionID, error: nil)
            } catch {
                lastFailure = (sessionID, error)
                await refreshRecordings()
                reconcileDrainedDelivery(sessionID: sessionID, error: error)
                if ScarecrowPendingDelivery.stopsDrain(after: error) { break }
            }
        }
        if presentingFailures, let lastFailure, isIdleForPendingDelivery {
            showDeliveryFailure(
                "Upload failed: \(lastFailure.error.localizedDescription)",
                sessionID: lastFailure.sessionID,
                retry: Self.isRetryable(lastFailure.error))
        }
    }

    /// A drained row that was delivered or rejected must not keep an older
    /// failure card's Try again, or a cached retry, pointing at it.
    private func reconcileDrainedDelivery(sessionID: String, error: Error?) {
        if let error, Self.isRetryable(error) { return }
        pendingUploads[sessionID] = nil
        guard case .failure(let failedSessionID?, _) = deliveryState, failedSessionID == sessionID else { return }
        if error == nil {
            errorMessage = nil
            canRetry = false
            deliveryState = .success(sessionID: sessionID)
        } else {
            showDeliveryFailure(Self.notRetryableMessage, sessionID: sessionID, retry: false)
        }
    }

    /// A drain never competes with a capture or a presented delivery.
    private var isIdleForPendingDelivery: Bool {
        guard captureState != .recording, !isRecordingPaused, closingCaptureGeneration == nil else { return false }
        if case .uploading = deliveryState { return false }
        return true
    }

    static func isRetryable(_ error: Error) -> Bool {
        ScarecrowOutbox.failureDisposition(for: error) != .contentInvalid
    }

    private func retryPersistedUpload(sessionID: String) async {
        if case .uploading(let activeSessionID) = deliveryState, activeSessionID == sessionID { return }
        let operationGeneration = beginDeliveryOperation(sessionID: sessionID)
        errorMessage = nil
        canRetry = false
        do {
            let result = try await backgroundTasks.runDelivery(named: "Scarecrow delivery") { [uploader] in
                try await uploader.retryPersistedUpload(
                    sessionID: sessionID,
                    onProgress: { [weak self] update in
                        Task { @MainActor in
                            guard self?.isCurrentDeliveryOperation(operationGeneration) == true else { return }
                            self?.progress = update
                        }
                    })
            }
            guard let result else {
                guard isCurrentDeliveryOperation(operationGeneration) else { return }
                showDeliveryFailure("This recording is no longer available to retry.", sessionID: sessionID, retry: false)
                return
            }
            guard isCurrentDeliveryOperation(operationGeneration) else { return }
            deliveryState = .success(sessionID: result.sessionID)
            await refreshRecordings()
        } catch ScarecrowOutboxError.duplicatePublication(_) {
            guard isCurrentDeliveryOperation(operationGeneration) else { return }
            // Another owner holds this lease. Release only this presentation,
            // allowing a later explicit retry without reporting a send failure.
            invalidateDeliveryPresentation()
            canRetry = true
            await refreshRecordings()
        } catch {
            guard isCurrentDeliveryOperation(operationGeneration) else { return }
            showDeliveryFailure(
                "Upload failed: \(error.localizedDescription)",
                sessionID: sessionID,
                retry: Self.isRetryable(error))
            await refreshRecordings()
        }
    }

    /// Throws when the save is refused, so the editor can keep the draft and show the error.
    public func renameRecording(sessionID: String, title: String?) async throws {
        try await uploader.renameRecording(sessionID: sessionID, title: title)
        await refreshRecordings()
    }

    /// Throws when the save is refused, so the editor can keep the draft and show the error.
    public func editRecordingDetails(sessionID: String, details: String?) async throws {
        try await uploader.editRecordingDetails(sessionID: sessionID, details: details)
        await refreshRecordings()
    }

    public func recordingAssetURL(sessionID: String) async throws -> URL {
        try await uploader.recordingAssetURL(sessionID: sessionID)
    }

    public func shareableRecordingAssetURL(sessionID: String) async throws -> URL {
        try await uploader.shareableRecordingAssetURL(sessionID: sessionID)
    }
}
