import AVFoundation
import Foundation
import ScarecrowShared

extension ScarecrowiOSViewModel {
    func showPendingSaveFailure(_ error: Error) {
        updatePendingSaveCount()
        let transcriptRecoveryPending = enrollment.pendingSaves.contains { !$0.speechFinalized }
        if error is ScarecrowTranscriptCatchUpError || transcriptRecoveryPending {
            pendingSaveError = "Audio is saved on this iPhone. Transcript recovery did not finish. Tap Retry to continue."
        } else {
            pendingSaveError = "Recording could not be saved: \(error.localizedDescription)"
        }
    }

    /// Restores and retries local capture saves after preparation and on foreground return.
    public func schedulePendingSaveRecovery() {
        guard pendingSaveRecoveryTask == nil,
              captureState != .recording, !isClosingCapture else { return }
        pendingSaveRecoveryTask = Task { [weak self] in
            guard let self else { return }
            defer { self.pendingSaveRecoveryTask = nil }
            do {
                try self.enrollment.restore()
                await self.refreshRecordings()
                self.updatePendingSaveCount()
            } catch {
                self.showPendingSaveFailure(error)
                self.schedulePendingDelivery()
                return
            }
            await self.retryPendingSaves()
            self.schedulePendingDelivery()
        }
    }

    public func retryPendingSaves() async {
        guard !isRetryingPendingSave, !isClosingCapture else { return }
        isRetryingPendingSave = true
        defer { isRetryingPendingSave = false; updatePendingSaveCount() }
        var hadFailure = false
        for intent in enrollment.pendingSaves {
            do { try await saveCapture(intent) } catch {
                hadFailure = true
                showPendingSaveFailure(error)
            }
        }
        for sessionID in incompleteLegacyRecoverySessionIDs where captureState != .recording {
            do {
                _ = try await recoverLegacyIncompleteLibraryRow(sessionID: sessionID)
            } catch {
                hadFailure = true
                showPendingSaveFailure(error)
            }
        }
        if !hadFailure && pendingSaveCount == 0 { pendingSaveError = nil }
    }

    /// Promotes a verified legacy library row through the uploader's production archive path.
    public func recoverLegacyIncompleteLibraryRow(
        sessionID: String
    ) async throws -> ScarecrowRecordingLibraryRecord {
        guard captureState != .recording, !isClosingCapture else {
            throw ScarecrowRecordingLibraryError.storage("stop the active recording before transcript recovery")
        }
        guard transcriptRecoveryInFlight.insert(sessionID).inserted else {
            throw ScarecrowRecordingLibraryError.storage("transcript recovery is already running")
        }
        defer { transcriptRecoveryInFlight.remove(sessionID) }
        let record = try await uploader.recoverLegacyIncompleteLocalRecord(
            sessionID: sessionID, catchUp: transcriptCatchUpFactory())
        await refreshRecordings()
        return record
    }

    func completeTranscriptForEnrollment(
        _ intent: ScarecrowCaptureEnrollmentIntent
    ) async throws -> ScarecrowCaptureEnrollmentIntent {
        guard !intent.speechFinalized else { return intent }
        guard intent.audioProvenClosed,
              intent.stage == .finalized,
              intent.audioURL.pathExtension == "wav" else {
            throw ScarecrowRecordingLibraryError.storage("saved audio is not ready for transcript recovery")
        }
        guard transcriptRecoveryInFlight.insert(intent.sessionID).inserted else {
            throw ScarecrowRecordingLibraryError.storage("transcript recovery is already running")
        }
        defer { transcriptRecoveryInFlight.remove(intent.sessionID) }

        let journal = makeCaptureJournal(
            audioURL: intent.audioURL, sessionID: intent.sessionID, createdAt: intent.createdAt)
        let hadJournal = try ScarecrowCaptureJournal.load(from: intent.audioURL) != nil
        try journal.restore()
        if !hadJournal { try journal.markLegacyProvenance() }
        try journal.seedExistingEvents(
            intent.eventsAsset.events, title: intent.displayTitle, details: intent.details)
        try mergeDurableCaptureTransitions(from: intent.audioURL, into: journal)

        if journal.state.isAudioClosed,
           journal.state.replayTranscriptURL != nil,
           let expectedFrames = journal.state.capturedSampleFrameCount,
           try closedWAVFrameCount(at: intent.audioURL) == expectedFrames {
            if let events = try? makeEventsAsset(
                startedAt: intent.createdAt,
                stoppedAt: stoppedAt(in: intent),
                closeOutcome: fullyCoveredOutcome(frameCount: expectedFrames),
                journal: journal,
                acceptedEvents: journal.state.events) {
                return try enrollment.finalize(
                    intent,
                    outcome: fullyCoveredOutcome(frameCount: expectedFrames),
                    eventsAsset: events)
            }
        }

        let result = try await transcriptCatchUpFactory().transcribeClosedCapture(
            audioURL: intent.audioURL,
            expectedSampleFrameCount: journal.state.capturedSampleFrameCount)
        do {
            let frameCount = result.capturedSampleFrameCount
            if !journal.state.isAudioClosed || journal.state.capturedSampleFrameCount != frameCount {
                let fullRange = ScarecrowSpeechAudioRange(
                    startSeconds: 0, endSeconds: Double(frameCount) / 16_000)
                try journal.recordAudioClosed(frameCount: frameCount, uncovered: [fullRange])
            }
            _ = try journal.applyCatchUp(
                generation: result.generation,
                isLegacy: journal.state.isLegacyProvenance)
        } catch {
            try? journal.discardIfUnreferenced(result.generation)
            throw error
        }

        let completeOutcome = fullyCoveredOutcome(frameCount: result.capturedSampleFrameCount)
        let events = try makeEventsAsset(
            startedAt: intent.createdAt,
            stoppedAt: stoppedAt(in: intent),
            closeOutcome: completeOutcome,
            journal: journal,
            acceptedEvents: journal.state.events)
        return try enrollment.finalize(intent, outcome: completeOutcome, eventsAsset: events)
    }

    private func fullyCoveredOutcome(frameCount: Int64) -> ScarecrowSpeechCloseOutcome {
        let duration = Double(frameCount) / 16_000
        return .init(
            microphone: .stopped,
            audio: .durablyClosed,
            speech: .finalized,
            audioCoverage: .init(
                coveredAudioRange: .init(startSeconds: 0, endSeconds: duration),
                uncoveredAudioRange: nil),
            capturedSampleFrameCount: frameCount)
    }

    private func stoppedAt(in intent: ScarecrowCaptureEnrollmentIntent) -> Date {
        intent.eventsAsset.events.first {
            $0.kind == .lifecycle && $0.lifecycleEvent == "recording_stopped"
        }?.timestamp ?? dateProvider()
    }

    private func closedWAVFrameCount(at url: URL) throws -> Int64 {
        let file = try AVAudioFile(forReading: url)
        guard file.fileFormat.sampleRate == 16_000,
              file.fileFormat.channelCount == 1,
              file.fileFormat.commonFormat == .pcmFormatInt16,
              file.length > 0 else {
            throw ScarecrowTranscriptCatchUpError.invalidAudioFormat
        }
        return file.length
    }

    private func mergeDurableCaptureTransitions(
        from audioURL: URL,
        into journal: ScarecrowCaptureJournal
    ) throws {
        let transitions = ScarecrowCaptureTransitionJournal(
            url: audioURL.appendingPathExtension("continuity"))
        for transition in try transitions.load() {
            try journal.recordEvent(transition.asSessionEvent())
        }
        resolveCaptureJournalRecovery("capture-transitions", sessionID: journal.sessionID)
    }

}
