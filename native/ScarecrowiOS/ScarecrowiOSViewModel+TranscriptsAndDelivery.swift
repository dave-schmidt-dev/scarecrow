import AVFoundation
import Combine
import CryptoKit
import Foundation
import ScarecrowShared
import SwiftUI
import UIKit

extension ScarecrowiOSViewModel {
    func recordingCatalogItems(
        _ records: [ScarecrowRecordingLibraryRecord],
        localOnlyReasons: [String: String]
    ) -> [ScarecrowRecordingCatalogItem] {
        records.map { ScarecrowRecordingCatalogItem(record: $0, localOnlyReason: localOnlyReasons[$0.sessionID]) }
    }

    func recordingCatalogItems(
        _ records: [ScarecrowOutboxRecord],
        localOnlyReasons: [String: String]
    ) -> [ScarecrowRecordingCatalogItem] {
        records.map { ScarecrowRecordingCatalogItem(record: $0, localOnlyReason: localOnlyReasons[$0.sessionID]) }
    }

    public var speechStatusText: String {
        switch speechModelState {
        case .checking:
            return "Preparing speech. Audio recording continues."
        case .downloading:
            return "Getting speech ready. Audio recording continues."
        case .ready:
            return "Live speech is ready."
        case .unavailable:
            return "Speech is unavailable. Audio recording continues."
        }
    }

    public var audioCaptureProgressText: String {
        let totalSeconds = Int(audioSampleFrameCount / 16_000)
        return String(format: "Audio captured %d:%02d", totalSeconds / 60, totalSeconds % 60)
    }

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
        var displayTranscripts = transcripts.filter { !$0.isFinal }
        for transcript in transcripts where transcript.isFinal {
            do {
                if let captureJournal {
                    let startMs = Int64((transcript.startSeconds * 1_000).rounded())
                    let endMs = Int64((transcript.endSeconds * 1_000).rounded())
                    guard startMs >= 0, endMs >= startMs else { continue }
                    let transcriptRecoveryKey = "transcript:\(startMs):\(endMs):\(Self.transcriptDigest(transcript.text))"
                    try captureJournal.recordTranscriptSegment(
                        text: transcript.text, rangeStartMs: startMs, rangeEndMs: endMs,
                        captureOffsetMs: startMs, timestamp: dateProvider())
                    resolveCaptureJournalRecovery(transcriptRecoveryKey, sessionID: captureJournal.sessionID)
                    let parsedCommand = ScarecrowSpokenAnnotationCommand.parse(transcript.text)
                    var commandWasApplied = false
                    if let command = parsedCommand {
                        let startFrame = Int64((transcript.startSeconds * 16_000).rounded())
                        let endFrame = Int64((transcript.endSeconds * 16_000).rounded())
                        let replayID = "live-command-\(transcript.id)-\(Self.transcriptDigest(transcript.text))"
                        let commandRecoveryKey = "command:\(replayID)"
                        do {
                            commandWasApplied = try captureJournal.recordSpokenCommand(
                                command: command, replayID: replayID, startFrame: startFrame,
                                endFrame: endFrame, timestamp: dateProvider(), isLegacy: false)
                            resolveCaptureJournalRecovery(commandRecoveryKey, sessionID: captureJournal.sessionID)
                        } catch {
                            requireCaptureJournalRecovery(commandRecoveryKey, sessionID: captureJournal.sessionID)
                            throw error
                        }
                    }
                    var preservedDrafts = Set(ScarecrowAnnotationAction.allCases)
                    if let parsedCommand, let action = annotationAction(for: parsedCommand.name) {
                        preservedDrafts.remove(action)
                    }
                    restoreCaptureJournalPresentation(
                        captureJournal.state,
                        preservingAnnotationDrafts: preservedDrafts,
                        preservingTitleDraft: parsedCommand?.name != .title)
                    if commandWasApplied {
                        lastSpokenCommandConfirmation = "Captured \(parsedCommand?.name.confirmationName ?? "command")"
                    }
                } else {
                    acceptFinalTranscript(transcript)
                    if !appliedSpokenCommandTranscriptIDs.contains(transcript.id),
                       let command = ScarecrowSpokenAnnotationCommand.parse(transcript.text) {
                        appliedSpokenCommandTranscriptIDs.insert(transcript.id)
                        acceptSpokenCommand(command)
                        lastSpokenCommandConfirmation = "Captured \(command.name.confirmationName)"
                    }
                }
                displayTranscripts.append(transcript)
            } catch {
                if let captureJournal {
                    let startMs = Int64((transcript.startSeconds * 1_000).rounded())
                    let endMs = Int64((transcript.endSeconds * 1_000).rounded())
                    let persisted = captureJournal.state.events.contains {
                        $0.kind == .transcriptSegment && $0.text == transcript.text &&
                            $0.metadata?[ScarecrowEventMetadataKey.rangeStartMilliseconds] == String(startMs) &&
                            $0.metadata?[ScarecrowEventMetadataKey.rangeEndMilliseconds] == String(endMs)
                    }
                    if !persisted, startMs >= 0, endMs >= startMs {
                        requireCaptureJournalRecovery(
                            "transcript:\(startMs):\(endMs):\(Self.transcriptDigest(transcript.text))",
                            sessionID: captureJournal.sessionID)
                    }
                }
                captureNotice = ScarecrowCaptureNotice(.captureFailed(
                    message: "A transcript update could not be saved. Audio recording continues."))
            }
        }
        liveTranscripts = displayTranscripts
    }

    private static func transcriptDigest(_ text: String) -> String {
        SHA256.hash(data: Data(text.utf8)).prefix(8).map { String(format: "%02x", $0) }.joined()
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
            wavFrameTimelineVersion: 1,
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

    private func annotationAction(for name: ScarecrowSpokenAnnotationName) -> ScarecrowAnnotationAction? {
        switch name {
        case .speakers: return .speaker
        case .context: return .context
        case .task: return .task
        case .note: return .note
        case .title: return nil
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
        let draft = annotationEditorDraft
        if captureJournal == nil {
            setAnnotationValue(draft, for: action)
        }
        guard acceptAnnotationValue(draft, action: action) else { return }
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

    @discardableResult
    private func acceptAnnotationValue(_ value: String, action: ScarecrowAnnotationAction) -> Bool {
        let normalized = value.trimmingCharacters(in: .whitespacesAndNewlines)
        if let captureJournal {
            do {
                try captureJournal.recordManualChange(
                    action: action, value: normalized, audioFrame: audioSampleFrameCount,
                    timestamp: dateProvider())
                let preservedDrafts = Set(ScarecrowAnnotationAction.allCases.filter { $0 != action })
                restoreCaptureJournalPresentation(
                    captureJournal.state,
                    preservingAnnotationDrafts: preservedDrafts,
                    preservingTitleDraft: true)
                return true
            } catch {
                captureNotice = ScarecrowCaptureNotice(.captureFailed(
                    message: "The annotation could not be saved. Try again."))
                return false
            }
        }
        guard !normalized.isEmpty, acceptedAnnotationValues[action] != normalized else { return true }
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
        return true
    }

    private func commitOpenAnnotationDrafts() {
        if let activeAnnotationEditor {
            commitAnnotationEditor(activeAnnotationEditor)
        }
        let title = recordingName.trimmingCharacters(in: .whitespacesAndNewlines)
        if !title.isEmpty, acceptedTitle != title {
            if let captureJournal {
                do {
                    try captureJournal.recordTitleChange(title, audioFrame: audioSampleFrameCount, timestamp: dateProvider())
                    restoreCaptureJournalPresentation(
                        captureJournal.state,
                        preservingAnnotationDrafts: Set(ScarecrowAnnotationAction.allCases))
                } catch {
                    captureNotice = ScarecrowCaptureNotice(.captureFailed(
                        message: "The recording title could not be saved."))
                }
            } else {
                acceptedTitle = title
                acceptedCaptureEvents.append(.context(
                    text: title, key: "recording_name", timestamp: dateProvider()))
            }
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
        let sessionID = recordingURL.deletingPathExtension().lastPathComponent
            .replacingOccurrences(of: "scarecrow-", with: "", options: .anchored)
        elapsedTickerTask?.cancel()
        elapsedTickerTask = nil
        commitOpenAnnotationDrafts()
        do {
            try mergeDurableCaptureTransitions(from: recordingURL)
            resolveCaptureJournalRecovery("capture-transitions", sessionID: sessionID)
        } catch {
            requireCaptureJournalRecovery("capture-transitions", sessionID: sessionID)
            captureNotice = ScarecrowCaptureNotice(
                .captureFailed(message: "Capture gap details could not be loaded: \(error.localizedDescription)"))
        }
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
        do {
            let closedFrameCount = closeOutcome.capturedSampleFrameCount ?? audioSampleFrameCount
            try captureJournal?.recordAudioClosed(
                frameCount: closedFrameCount,
                uncovered: closeOutcome.audioCoverage?.uncoveredAudioRange.map { [$0] } ?? [])
            if captureJournal?.state.isAudioClosed == true,
               captureJournal?.state.capturedSampleFrameCount == closedFrameCount {
                resolveCaptureJournalRecovery("audio-close", sessionID: sessionID)
            } else {
                requireCaptureJournalRecovery("audio-close", sessionID: sessionID)
            }
        } catch {
            requireCaptureJournalRecovery("audio-close", sessionID: sessionID)
            captureNotice = ScarecrowCaptureNotice(.captureFailed(
                message: "Audio is closed, but recovery progress could not be saved."))
        }
        do {
            try mergeDurableCaptureTransitions(from: recordingURL)
            resolveCaptureJournalRecovery("capture-transitions", sessionID: sessionID)
        } catch {
            requireCaptureJournalRecovery("capture-transitions", sessionID: sessionID)
            captureNotice = ScarecrowCaptureNotice(
                .captureFailed(message: "Capture gap details could not be loaded: \(error.localizedDescription)"))
        }
        let stoppedAt = dateProvider()
        elapsedSeconds = activeElapsedSeconds(at: stoppedAt)
        accumulatedActiveSeconds = elapsedSeconds
        activeSegmentStartedAt = nil
        var finalOutcome = closeOutcome
        let closedFrameCount = closeOutcome.capturedSampleFrameCount ?? audioSampleFrameCount
        if captureJournalRequiresRecovery(sessionID: sessionID) {
            finalOutcome = .init(
                microphone: .stopped,
                audio: .durablyClosed,
                speech: .incomplete(reason: "Accepted capture events need durable journal recovery."),
                transcripts: closeOutcome.transcripts,
                audioCoverage: .analyzerUnavailable(capturedAudioRange: .init(
                    startSeconds: 0, endSeconds: Double(max(0, closedFrameCount)) / 16_000)),
                preResumeCaptureOffsetSeconds: closeOutcome.preResumeCaptureOffsetSeconds,
                capturedSampleFrameCount: closedFrameCount)
        }
        let events: ScarecrowEventsAsset
        do {
            events = try makeEventsAsset(
                startedAt: startedAt, stoppedAt: stoppedAt, closeOutcome: finalOutcome,
                journal: captureJournal)
        } catch {
            captureNotice = ScarecrowCaptureNotice(.captureFailed(
                message: "Audio is saved locally. Transcript recovery is pending."))
            finalOutcome = .init(
                microphone: .stopped, audio: .durablyClosed,
                speech: .incomplete(reason: "A verified transcript generation could not be loaded."),
                transcripts: closeOutcome.transcripts,
                audioCoverage: .analyzerUnavailable(capturedAudioRange: .init(
                    startSeconds: 0,
                    endSeconds: Double(closeOutcome.capturedSampleFrameCount ?? audioSampleFrameCount) / 16_000)),
                capturedSampleFrameCount: closeOutcome.capturedSampleFrameCount ?? audioSampleFrameCount)
            events = (try? makeEventsAsset(
                startedAt: startedAt, stoppedAt: stoppedAt, closeOutcome: finalOutcome,
                acceptedEvents: acceptedCaptureEvents)) ?? intent.eventsAsset
        }
        // The immutable snapshot is complete. Release capture admission before
        // awaiting storage, so a pending save cannot own the next microphone.
        self.recordingURL = nil
        closingCaptureGeneration = nil
        isClosingCapture = false
        captureState = .idle
        syncSavedLinePlaybackCaptureInterlock()
        do {
            let finalized = try enrollment.finalize(intent, outcome: finalOutcome, eventsAsset: events)
            updatePendingSaveCount()
            try await saveCapture(finalized)
            try ScarecrowCaptureTransitionJournal(url: recordingURL.appendingPathExtension("continuity")).clear()
            captureJournalRecoveryRequiredBySession[sessionID] = nil
            schedulePendingSaveRecovery()
        } catch {
            showPendingSaveFailure(error)
        }
    }

    func saveCapture(_ intent: ScarecrowCaptureEnrollmentIntent) async throws {
        let presentationGeneration = captureGeneration
        let readyIntent = try await completeTranscriptForEnrollment(intent)
        var pendingDelivery: PendingUpload?
        let enrolled = try await enrollment.enroll(readyIntent, uploader: uploader) {
            guard readyIntent.speechFinalized else { return }
            // Package before retiring the exact intent. A source/read failure
            // remains a pending save that Retry can repair without microphone IO.
            let sourceURL: URL
            if self.uploader.canReleaseCaptureStaging {
                sourceURL = try await self.uploader.recordingAssetURL(sessionID: readyIntent.sessionID)
            } else {
                sourceURL = readyIntent.audioURL
            }
            let data = try Data(contentsOf: sourceURL, options: .mappedIfSafe)
            let digest = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
            pendingDelivery = .init(sessionID: readyIntent.sessionID, createdAt: readyIntent.createdAt,
                audioURL: sourceURL,
                manifestURL: readyIntent.audioURL.deletingPathExtension().appendingPathExtension("json"),
                byteCount: Int64(data.count), audioSHA256: digest)
        }
        guard enrolled else { return }
        captureJournalRecoveryRequiredBySession[readyIntent.sessionID] = nil
        updatePendingSaveCount()
        if pendingSaveCount == 0 { pendingSaveError = nil }
        await refreshRecordings()
        guard readyIntent.speechFinalized else {
            if captureGeneration == presentationGeneration, captureState != .recording {
                showDeliveryFailure(
                    "Recording audio was saved locally, but transcription is incomplete: \(readyIntent.speechFailure ?? "Speech finalization was not proven.")",
                    sessionID: readyIntent.sessionID, retry: false)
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
        // Launch recovery schedules delivery only after restoring local saves.
        await pendingSaveRecoveryTask?.value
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
        if let outboxError = error as? ScarecrowOutboxError {
            switch outboxError {
            case .destinationPairChanged, .ambiguousLegacyPackage:
                return false
            default:
                break
            }
        }
        return ScarecrowOutbox.failureDisposition(for: error) != .contentInvalid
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

    /// Opens a saved library item and resolves proven timed lines off the main thread.
    public func openSavedRecording(sessionID: String) {
        savedRecordingDetailGeneration += 1
        let generation = savedRecordingDetailGeneration
        savedLinePlayback.relinquish(reason: nil)
        savedRecordingDetailSessionID = sessionID
        savedRecordingDetail = nil
        savedRecordingDetailError = nil
        isLoadingSavedRecordingDetail = true
        Task { [uploader] in
            do {
                let detail = try await uploader.savedLineDetail(sessionID: sessionID)
                await MainActor.run {
                    guard generation == self.savedRecordingDetailGeneration,
                          self.savedRecordingDetailSessionID == sessionID else { return }
                    self.savedRecordingDetail = detail
                    self.savedRecordingDetailError = nil
                    self.isLoadingSavedRecordingDetail = false
                }
            } catch {
                await MainActor.run {
                    guard generation == self.savedRecordingDetailGeneration,
                          self.savedRecordingDetailSessionID == sessionID else { return }
                    self.savedRecordingDetail = nil
                    self.savedRecordingDetailError = error.localizedDescription
                    self.isLoadingSavedRecordingDetail = false
                }
            }
        }
    }

    public func closeSavedRecording() {
        savedRecordingDetailGeneration += 1
        savedLinePlayback.relinquish(reason: nil)
        savedRecordingDetailSessionID = nil
        savedRecordingDetail = nil
        savedRecordingDetailError = nil
        isLoadingSavedRecordingDetail = false
    }

    public func playSavedLine(_ line: ScarecrowSavedTranscriptLine) {
        guard let detail = savedRecordingDetail else { return }
        Task { [weak self] in
            guard let self else { return }
            do {
                try await savedLinePlayback.play(line: line, detail: detail)
            } catch is CancellationError {
                return
            } catch {
                savedLinePlayback.relinquish(reason: error.localizedDescription)
            }
        }
    }

    public func stopSavedLinePlayback() {
        savedLinePlayback.stop()
    }

    func syncSavedLinePlaybackCaptureInterlock() {
        let active = captureState == .recording || isRecordingPaused || closingCaptureGeneration != nil
        savedLinePlayback.setCaptureActive(active)
    }
}
