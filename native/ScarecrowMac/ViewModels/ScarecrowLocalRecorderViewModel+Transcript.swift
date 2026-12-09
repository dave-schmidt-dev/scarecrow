import AppKit
import AVFAudio
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import ScarecrowShared

/// How the active session maps onto the live mirrors. `reason` is nil only for a unique match;
/// otherwise it names why the capture view falls back: `no_id`, `none`, or `several`.
struct ScarecrowLiveMirrorResolution {
    let mirror: ScarecrowLiveMirror?
    let mirrorCount: Int
    let matchCount: Int
    let reason: String?
    let sessionActive: Bool
}

extension ScarecrowLocalRecorderViewModel {
    /// Appends one transcript line, trims lines older than the retention
    /// window, and folds the line into `transcriptRows` in place -- so the
    /// row projection is maintained as data arrives instead of being
    /// rebuilt from the full line history on every SwiftUI body pass.
    private func appendTranscriptLine(_ line: ScarecrowTranscriptLine) {
        transcriptLines.append(line)
        transcriptAppendRevision += 1
        let cutoff = line.elapsed - Self.transcriptRetentionSeconds
        if cutoff > 0, transcriptLines.first?.elapsed ?? .infinity < cutoff {
            transcriptLines.removeAll { $0.elapsed < cutoff }
        }

        let index = max(0, Int((line.elapsed / ScarecrowTranscriptBucket.span).rounded(.down)))
        if let last = transcriptRows.indices.last, transcriptRows[last].index == index {
            transcriptRows[last].append(line)
        } else if let position = transcriptRows.firstIndex(where: { $0.index == index }) {
            transcriptRows[position].append(line)
        } else {
            var bucket = ScarecrowTranscriptBucket(index: index)
            bucket.append(line)
            let insertAt = transcriptRows.firstIndex(where: { $0.index > index }) ?? transcriptRows.count
            transcriptRows.insert(bucket, at: insertAt)
        }
        if transcriptRows.count > ScarecrowTranscriptBucket.retainedRows {
            transcriptRows.removeFirst(transcriptRows.count - ScarecrowTranscriptBucket.retainedRows)
        }
    }

    private func recordUnobservedTranscriptEvent(timestamp: Date?) {
        if !hasPendingTranscriptEvents {
            hasPendingTranscriptEvents = true
            earliestUnobservedTranscriptTimestamp = timestamp
            latestUnobservedTranscriptTimestamp = timestamp
        } else {
            latestUnobservedTranscriptTimestamp = timestamp
            if let timestamp {
                if let earliest = earliestUnobservedTranscriptTimestamp {
                    if timestamp < earliest {
                        earliestUnobservedTranscriptTimestamp = timestamp
                    }
                }
            }
        }
    }

    /// Content-free diagnostic recording the numeric age of the transcript event
    /// when SwiftUI observes an append revision rather than a line count.
    public func recordTranscriptAppendRevisionObserved(
        appendRevision: Int,
        lineCount: Int,
        at observationTime: Date = Date()
    ) {
        let earliestAgeMs: Int
        if let timestamp = earliestUnobservedTranscriptTimestamp {
            earliestAgeMs = max(0, Int((observationTime.timeIntervalSince(timestamp) * 1_000).rounded()))
        } else {
            earliestAgeMs = -1
        }
        let latestAgeMs: Int
        if let timestamp = latestUnobservedTranscriptTimestamp {
            latestAgeMs = max(0, Int((observationTime.timeIntervalSince(timestamp) * 1_000).rounded()))
        } else {
            latestAgeMs = -1
        }
        let deltaLines = max(0, appendRevision - lastObservedTranscriptAppendRevision)
        ScarecrowLog.shared.info(
            ScarecrowLogCategory.bridge,
            "transcript_delivery stage=swiftui_line_count earliest_age_ms=\(earliestAgeMs) latest_age_ms=\(latestAgeMs) delta_lines=\(deltaLines) lines=\(lineCount)")
        hasPendingTranscriptEvents = false
        earliestUnobservedTranscriptTimestamp = nil
        latestUnobservedTranscriptTimestamp = nil
        latestTranscriptEventTimestamp = nil
        lastObservedTranscriptAppendRevision = appendRevision
    }

    /// Compatibility entry point for non-SwiftUI observers. The production
    /// view observes `transcriptAppendRevision` so retention never hides an
    /// append from the follow and content-free timing hook.
    public func recordTranscriptLineCountObserved(
        lineCount: Int,
        at observationTime: Date = Date()
    ) {
        recordTranscriptAppendRevisionObserved(
            appendRevision: transcriptAppendRevision,
            lineCount: lineCount,
            at: observationTime)
    }

    /// Clears what the live capture screen displays about the current session.
    func resetSessionTelemetry() {
        resetCaptureControls()
        transcriptLines = []
        savedAnnotations = []
        transcriptRows = []
        latestTranscriptEventTimestamp = nil
        hasPendingTranscriptEvents = false
        earliestUnobservedTranscriptTimestamp = nil
        latestUnobservedTranscriptTimestamp = nil
        lastObservedTranscriptAppendRevision = transcriptAppendRevision
        isFollowingTranscript = true
        annotationEpoch += 1
        requestedAnnotationEpoch = nil
        appliedAnnotationRevision = 0
        annotationSessionID = nil
        // The removed-line notice and Undo target belong to the ended session's transcript.
        removedLines = []
        lastHumanOpID = nil
        resetTranscriptFormat()
        resetLiveSummaryTransport()
        liveSummary = nil
        liveSummarySnapshotRequestedSession = nil
        resetSessionAgendaTelemetry()
        pendingAutomaticAnnotationEpoch = nil
        pendingAutomaticInputEpoch = nil
        requestedAutomaticAnnotationEpoch = nil
        requestedAutomaticInputEpoch = nil
        sessionStart = nil
        hasAuthoritativeSessionStart = false
        telemetry.reset()
        speakerRecallNotice = nil
        processingProgress = nil
        participantsOverLimit = false
        participantsRosterUnavailable = false
        participantsFlushInFlight = false
    }

    /// Clears the per-session text the owner typed. Device preferences
    /// (selected input, gains, mutes) are not session state and are left alone.
    func resetSessionDrafts() {
        // A terminal state ends a session only if this client saw it record or pause.
        // Without that, a processing-to-idle pair (a user-started legacy reprocess)
        // would wipe the name and notes typed for the next recording.
        guard captureControls.stateFence.sawCapturing else { return }
        captureControls.stateFence.sawCapturing = false
        sessionName = ""
        contextText = ""
        stagedContext = nil
        precallContextFlushFailed = false
        taskText = ""
        speakerHints = ""
        stagedParticipants = nil
        participantsWereExplicitlyStaged = false
        participantsFlushFailed = false
        stagedMeetingType = nil
        noteText = ""
        // decisionText and reviewDraft are deliberately absent: they belong to
        // the decision lifecycle, which sets them when a request arrives and
        // clears them when it resolves. A request can outlive the terminal state
        // (skip-summary emits pipeline_finished without clearing it, then
        // LIFECYCLE stopped), so blanking them here would empty a page still on
        // screen.
    }

    func apply(event: ScarecrowBridgeEvent) {
        if event.name == "recording_audio_repaired" {
            audioRepairs.send(event)
            return
        }
        if event.name == "feature_decode_failed" {
            handleFeatureDecodeFailure(event.failedFeature)
            return
        }
        let mirrorBefore = captureLiveMirrorResolution
        defer { reportLiveMirrorResolution(since: mirrorBefore) }
        if let live = event.liveUpdate {
            applyLive(live)
            requestSpeakerSnapshot(force: live.kind == .resync)
            requestLiveSummarySnapshot(force: live.kind == .resync)
            requestAgendaSnapshot(force: live.kind == .resync)
            return
        }
        if let liveSpeakers = event.liveSpeakers {
            applyLiveSpeakers(liveSpeakers)
            return
        }
        if event.name == "live_speakers_resync" {
            requestSpeakerSnapshot(force: true)
            return
        }
        if let format = event.transcriptFormat {
            applyTranscriptFormat(format)
            return
        }
        if let liveSummary = event.liveSummary {
            applyLiveSummary(liveSummary)
            return
        }
        if let agenda = event.agenda {
            applyAgenda(agenda)
            return
        }
        if consumeCaptureReply(event) { return }
        recordRefusedCommandReply(event)
        if event.name == "capabilities" {
            captureControls.stateFence.reset()
            priorContextCapabilitiesChanged(event.capabilities)
            if capabilities != event.capabilities {
                resetCaptureControls()
                capabilities = event.capabilities
                requestCaptureSnapshot()
            }
            reconcileActiveAgendaSession()
            if capabilities.contains("input_devices"), !startLifecycleLeaseActive {
                let sessionIsActive = Self.activeRuntimeStates.contains(runtimeState)
                refreshAutomaticMetadata(
                    annotations: sessionIsActive,
                    inputDevices: true)
            }
        }
        if event.name == "input_devices" {
            hasLoadedInputDevices = true
            if inputDevices != event.inputDevices { inputDevices = event.inputDevices }
            if let activeInputID = event.activeInputID, selectedInputID != activeInputID {
                selectedInputID = activeInputID
            }
        }
        let previousState = runtimeState
        let previousCaptureEpoch = captureEpoch
        let admittedState = captureControls.stateFence.admit(event)
        if let state = admittedState {
            applyRuntimeState(state)
            // An interrupted session keeps its drafts (see `applyRuntimeState`), so it
            // must not leave the next reprocess believing a session ended.
            if state == .idle, recorderSessionInterrupted { captureControls.stateFence.sawCapturing = false }
        }
        // A run that reaches a terminal state retires any Skip/Discard still
        // owed by it, so its late completion cannot disturb the next run.
        if let state = admittedState, state != previousState,
           state == .idle || state == .stopped || state == .discarded || state == .error {
            retireProcessingControlRequest()
        }
        if captureEpoch != previousCaptureEpoch { requestCaptureSnapshot() }
        // After the state, so a snapshot is judged against the session that is
        // live now rather than the one that was live a line ago.
        if event.name == "annotation_snapshot" {
            if event.success == false {
                // Correlation is what makes this reachable: a refused reply
                // carries no projection, so before it this was just another
                // anonymous error and the pane went on showing a list it
                // could no longer vouch for.
                status = "Could not refresh annotations — \(event.text ?? "the recorder refused")"
            } else {
                applyAnnotationSnapshot(event)
            }
        } else if let live = event.annotationSessionID, !live.isEmpty {
            if annotationSessionID != live {
                resetTranscriptFormat()
                resetLiveSummaryTransport()
                liveSummary = nil
                liveSummarySnapshotRequestedSession = nil
                agendaSessionChanged(to: live)
            }
            annotationSessionID = live
            reconcileActiveAgendaSession()
        }
        if runtimeState == .recording && previousState != .recording {
            // A client that attached mid-session, or reconnected, learns the
            // durable annotations here rather than showing an empty pane.
            if !startLifecycleLeaseActive {
                refreshAutomaticMetadata(annotations: true, inputDevices: supportsInputSelection)
                reconcileActiveAgendaSession()
            }
        }
        // A late response clears only its matching transient timeout; a
        // successful command can also clear an uncorrelated transient busy
        // warning. Validation and lifecycle errors remain visible.
        if event.success == true { clearTransientRecorderFailure(command: event.responseCommand) }
        telemetry.update(
            micLevel: event.micLevel,
            systemLevel: event.systemLevel,
            elapsed: event.name == "transcript" ? nil : event.elapsed,
            wordCount: event.wordCount
        )
        // The recorder's own session start, when it sends one. `elapsed`
        // excludes paused time while wall time keeps running, so deriving the
        // anchor locally slides it forward by the length of every pause and
        // relabels every transcript line recorded before it.
        if let authoritative = event.sessionStartedAt {
            hasAuthoritativeSessionStart = true
            if sessionStart != authoritative { sessionStart = authoritative }
        }
        if let elapsed = event.elapsed,
           event.name != "transcript",
           !hasAuthoritativeSessionStart {
            let anchor = Date().addingTimeInterval(-elapsed)
            // Re-anchor only when unset or materially adrift. Recomputing every
            // event would make the wall-clock column jitter with bridge latency;
            // the drift branch is what corrects a session picked up mid-flight,
            // where the first elapsed is already minutes in.
            if let existing = sessionStart {
                if abs(existing.timeIntervalSince(anchor)) > 2, sessionStart != anchor {
                    sessionStart = anchor
                }
            } else {
                sessionStart = anchor
            }
        }
        if event.name == "transcript" {
            let applyStart = Date()
            let ageMs: Int
            if let timestamp = event.timestamp {
                ageMs = max(0, Int((applyStart.timeIntervalSince(timestamp) * 1_000).rounded()))
            } else {
                ageMs = -1
            }
            if let text = event.text {
                let lane = ScarecrowTranscriptLane(source: event.source)
                guard !isDuplicateSavedAnnotation(lane: lane, text: text) else { return }
                // Saved annotations also arrive as transcript events; only speech proves recovery.
                if lane != .event { clearRecoveredTranscriptionGap() }
                recordUnobservedTranscriptEvent(timestamp: event.timestamp)
                latestTranscriptEventTimestamp = event.timestamp
                appendTranscriptLine(
                    .init(
                        lane: lane,
                        text: text,
                        elapsed: event.elapsed ?? self.elapsed))
                Task { await priorContextModel.transcriptGrew() }
            }
            let durationMs = max(0, Int((Date().timeIntervalSince(applyStart) * 1_000).rounded()))
            ScarecrowLog.shared.info(
                ScarecrowLogCategory.bridge,
                "transcript_delivery stage=apply age_ms=\(ageMs) duration_ms=\(durationMs)")
        }
        if let decision = event.decision {
            pendingDecision = decision
            if decision.isReview {
                // Keyed by request id: a replay keeps the owner's draft, and a failed
                // correction's re-ask carries it forward (Corrections included).
                adoptReviewRequest(decision)
            } else if decision.kind.caseInsensitiveCompare("speaker") == .orderedSame {
                // A confident voice match outranks the participant list's position-order guess,
                // as in the terminal prompt.
                if let match = decision.suggestion,
                   match.confidence.caseInsensitiveCompare("looks like") == .orderedSame,
                   !match.name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                    decisionText = match.name
                } else if let prefill = decision.prefill?.trimmingCharacters(in: .whitespacesAndNewlines), !prefill.isEmpty {
                    decisionText = prefill
                } else {
                    decisionText = decision.options.first.flatMap {
                        $0.caseInsensitiveCompare("skip") == .orderedSame ? nil : $0
                    } ?? ""
                }
            } else {
                decisionText = decision.options.first ?? ""
            }
            errorMessage = nil
            processingProgress = nil
        }
        if let step = event.processingStep {
            let merged = ScarecrowProcessingStep.merging(step, into: processingSteps)
            if merged != processingSteps { processingSteps = merged }
            let speakerReviewFinished = step.step == .speakerReview
                && [.done, .failed, .skipped].contains(step.state)
            let pastSpeakerReview = [.generate, .review, .publish].contains(step.step)
                && step.state != .pending
            if pendingDecision?.kind.caseInsensitiveCompare("speaker") == .orderedSame,
               speakerReviewFinished || pastSpeakerReview {
                pendingDecision = nil
                decisionText = ""
                reviewSubmission = nil
                errorMessage = nil
            }
        }
        if runtimeState == .processing, event.name == "status", let text = event.text {
            processingProgress = text
            errorMessage = nil
        }
        if event.name == "pipeline_finished" {
            // Overwritten on every finish: a later failed or discarded run must never
            // re-open an earlier recording.
            let address = event.recordingAddress?.trimmingCharacters(in: .whitespacesAndNewlines)
            finishedRecordingAddress = event.success == true && event.discarded != true
                && address?.isEmpty == false ? address : nil
            failedRecordingAddress = event.success != true && event.discarded != true
                && address?.isEmpty == false ? address : nil
            pipelineFinishedRevision += 1
            retireProcessingControlRequest()
            if event.success == true {
                if event.discarded == true {
                    processingProgress = "Recording discarded"
                    status = "Recording discarded"
                    pendingDecision = nil
                } else if event.processingSkipped == true {
                    processingProgress = "Remaining processing skipped"
                    status = "Recording saved; remaining processing skipped"
                    pendingDecision = nil
                } else if event.summarySkipped == true {
                    processingProgress = "Saved without summary"
                    status = "Saved without summary"
                } else {
                    processingProgress = "Processing complete"
                }
                errorMessage = nil
            } else if errorMessage == nil {
                processingProgress = "Processing interrupted — retry is available"
            } else {
                processingProgress = nil
            }
            finishReview(success: event.success == true, timedOut: event.reviewTimedOut == true)
        }
        applyParticipantsReply(event)
        if event.name == "speaker_recall" {
            if let hint = event.recallHint, !hint.isEmpty {
                speakerHints = hint
                if let prior = event.recallPriorSession, !prior.isEmpty {
                    speakerRecallNotice = "Recalled from \(prior)"
                } else {
                    speakerRecallNotice = "Recalled from prior session"
                }
            } else if let prior = event.recallPriorSession, !prior.isEmpty {
                speakerRecallNotice = "Recalled from \(prior)"
            } else if event.recallTimedOut == true {
                speakerRecallNotice = "Speaker recall timed out — try again"
            } else {
                speakerRecallNotice = "No prior speakers found"
            }
        }
        if event.name == "command_error" {
            if event.responseCommand == "pause" { isPausing = false }
            if !consumeProcessingControlRefusal(event) {
                recordCommandFailure(ScarecrowBridgeClientError.commandFailed(
                    event.text ?? "The recorder rejected this action.", code: event.errorCode),
                    command: event.responseCommand)
            }
        }
        // A refused annotation refresh already got a message naming what
        // failed; the bare recorder error would replace it with something the
        // owner cannot act on.
        let hasSpecificFailureMessage = event.name == "annotation_snapshot" && event.success == false
        let isReplacementIdleSnapshot = recorderSessionInterrupted
            && event.name == "state"
            && event.state == .idle
        if let text = event.text, event.name != "transcript", event.name != "command_error",
           !hasSpecificFailureMessage, !isReplacementIdleSnapshot {
            if status != text { status = text }
        }
        if event.name == "warning" || event.name == "error" {
            if let text = event.text {
                recordCommandFailure(ScarecrowBridgeClientError.commandFailed(text, code: event.errorCode),
                                     command: event.responseCommand)
            }
        }
        if event.name == "warning", event.recoveryKind == "legacy",
           let count = event.recoveryCount, count > 0, let message = event.text {
            let notice = ScarecrowLegacyRecoveryNotice(count: count, message: message)
            if legacyRecoveryNotice != notice { legacyRecoveryNotice = notice }
            setRecorderNotice(.legacyRecovery(notice))
        }
    }

    /// A later transcript means live transcription resumed. Clear only the
    /// transcription-gap banner; every other error stays until Stop.
    private func clearRecoveredTranscriptionGap() {
        guard recorderCommandFailure?.error.recorderErrorCode == .transcriptionGap else { return }
        recorderCommandFailure = nil
        errorMessage = nil
    }

    func isDuplicateSavedAnnotation(lane: ScarecrowTranscriptLane, text: String) -> Bool {
        guard lane == .event else { return false }
        if text.hasPrefix("[NAME]") {
            return true
        }
        return savedAnnotations.contains { annotation in
            annotation.displayLine == text
        }
    }

    func purgeDuplicateAnnotationEvents() {
        transcriptLines.removeAll { isDuplicateSavedAnnotation(lane: $0.lane, text: $0.text) }
        for index in transcriptRows.indices {
            transcriptRows[index].events.removeAll {
                self.isDuplicateSavedAnnotation(lane: .event, text: $0)
            }
        }
    }

    /// Matches a session ID against the live mirrors; only a unique match resolves.
    static func resolveLiveMirror(
        sessionID: String?, in mirrors: [String: ScarecrowLiveMirror], sessionActive: Bool = false
    ) -> ScarecrowLiveMirrorResolution {
        func result(_ matches: [ScarecrowLiveMirror], _ reason: String?) -> ScarecrowLiveMirrorResolution {
            .init(mirror: reason == nil ? matches.first : nil, mirrorCount: mirrors.count,
                  matchCount: matches.count, reason: reason, sessionActive: sessionActive)
        }
        guard let sessionID, !sessionID.isEmpty else { return result([], "no_id") }
        // The runtime's session id is the full session path; a mirror's address is its folder name.
        // After the stop-time rename the mirror is rebound to the new folder, so the old address is stale.
        let folder = URL(fileURLWithPath: sessionID).lastPathComponent
        let matches = mirrors.values.filter {
            $0.address == sessionID || $0.recordingID == sessionID || $0.address == folder
                || $0.isStale(address: sessionID) || $0.isStale(address: folder)
        }
        return result(matches, matches.count == 1 ? nil : matches.isEmpty ? "none" : "several")
    }

    var captureLiveMirrorResolution: ScarecrowLiveMirrorResolution {
        Self.resolveLiveMirror(sessionID: annotationSessionID, in: liveMirrors,
                               sessionActive: Self.activeRuntimeStates.contains(runtimeState))
    }

    /// Current live mirror uniquely matching the active recording session ID, if any.
    public var captureLiveMirror: ScarecrowLiveMirror? { captureLiveMirrorResolution.mirror }

    /// A content-free warning (no ids or paths) when an active session's mirrors exist but none
    /// resolves, so the capture view falls back to the lane grid. Reported once per new situation:
    /// a resolved mirror was lost, an unmatched mirror arrived, the session became active, or the
    /// reason changed. A terminal session is quiet (its reset clears the id on purpose), and `none`
    /// needs a lost or newly arrived mirror: a new session has no match until its first delta while
    /// earlier recordings' mirrors remain.
    static func liveMirrorWarning(
        before: ScarecrowLiveMirrorResolution, after: ScarecrowLiveMirrorResolution, state: String
    ) -> String? {
        guard let reason = after.reason, after.sessionActive, after.mirrorCount > 0 else { return nil }
        let changed = before.mirror != nil || after.mirrorCount > before.mirrorCount
        let isNew = reason == "none" ? changed : changed || !before.sessionActive || reason != before.reason
        guard isNew else { return nil }
        return "capture_live_mirror_unresolved reason=\(reason) mirrors=\(after.mirrorCount) "
            + "matches=\(after.matchCount) state=\(state)"
    }

    private func reportLiveMirrorResolution(since before: ScarecrowLiveMirrorResolution) {
        guard !liveMirrors.isEmpty,
              let warning = Self.liveMirrorWarning(
                  before: before, after: captureLiveMirrorResolution, state: runtimeState.rawValue)
        else { return }
        ScarecrowLog.shared.warning(ScarecrowLogCategory.bridge, warning)
    }

    /// Projected speaker turns for the active recording from its live mirror.
    /// Returns nil when no mirror uniquely matches the current session, signalling lane fallback.
    /// Built once per change of its inputs, however often a view body reads it.
    public var captureSpeakerTurns: [ScarecrowSpeakerTurn]? { captureTranscript.turns }

    /// Turns that start a new display run in `captureSpeakerTurns`.
    var captureSpeakerBreaks: Set<String> { captureTranscript.breaks }

    private var captureTranscript: (turns: [ScarecrowSpeakerTurn]?, breaks: Set<String>) {
        if let memo = captureTranscriptMemo { return memo }
        captureTranscriptBuildCount += 1
        let built = buildCaptureTranscript()
        captureTranscriptMemo = built
        return built
    }

    private func buildCaptureTranscript() -> (turns: [ScarecrowSpeakerTurn]?, breaks: Set<String>) {
        guard let mirror = captureLiveMirror else { return (nil, []) }
        let (raw, breaks) = ScarecrowSpeakerTurn.timeline(
            from: mirror.orderedEntries,
            journalAssignments: liveSpeakerTurnMap,
            splits: liveSpeakerSplits,
            colorIndexes: liveSpeakerColorIndexes,
            excluded: liveExcludedEntries)
        guard transcriptFormatSession == annotationSessionID else { return (raw, breaks) }
        return (ScarecrowTranscriptFormat.display(raw, cache: transcriptFormatCache), breaks)
    }

    func record(_ error: Error) {
        errorMessage = error.localizedDescription
    }
}
