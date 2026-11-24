import Foundation

extension ScarecrowMacAudioImportViewModel {
    private func poll(_ initial: ScarecrowMacAudioImportJobStatus, generation: UUID) {
        pollTask?.cancel()
        activeJob = initial
        let root = recordingsRoot
        pollTask = Task { [weak self] in
            guard let self else { return }
            var status = initial
            while !Task.isCancelled, self.operationID == generation,
                  self.recordingsRoot == root {
                guard await self.settleStageOwnership(status, generation: generation) else { return }
                guard self.operationID == generation else { return }
                if status.state == "completed" {
                    guard let recordingID = status.recordingID else {
                        self.displayState = .failed("The import completed without a recording ID.")
                        self.activeJob = nil
                        return
                    }
                    self.activeJob = nil
                    self.pendingIntent = nil
                    self.displayState = self.nextRecoveredStageState(completedRecordingID: recordingID)
                    self.refreshLibrary()
                    return
                }
                if status.state == "failed" || status.state == "cancelled" {
                    self.displayState = status.state == "cancelled"
                        ? .idle : .failed(status.error ?? "Audio import failed.")
                    self.activeJob = status.state == "cancelled" ? nil : status
                    if status.state == "cancelled" { self.pendingIntent = nil }
                    self.refreshLibrary()
                    return
                }
                self.activeJob = status
                self.displayState = .running(status)
                if self.cancelRequested {
                    self.cancelRequested = false
                    Task { await self.cancelJob(status, generation: generation) }
                    return
                }
                do {
                    try await Task.sleep(for: .milliseconds(500))
                    let nextStatus = try await self.sendJobCommand("import_audio_status", payload: [
                        "intent_id": status.intentID,
                        "intent_digest": status.intentDigest,
                    ], expectedStageID: status.stageID,
                       expectedIntentID: status.intentID,
                       expectedIntentDigest: status.intentDigest)
                    guard !Task.isCancelled, self.operationID == generation,
                          self.recordingsRoot == root else { return }
                    status = nextStatus
                } catch {
                    guard self.operationID == generation else { return }
                    self.displayState = .failed(error.localizedDescription)
                    self.activeJob = status
                    self.pendingIntent = IntentReference(
                        stageID: status.stageID,
                        intentID: status.intentID,
                        intentDigest: status.intentDigest)
                    return
                }
            }
        }
    }

    func accept(_ status: ScarecrowMacAudioImportJobStatus, generation: UUID) async {
        guard operationID == generation else { return }
        guard await settleStageOwnership(status, generation: generation) else { return }
        guard operationID == generation else { return }
        activeJob = status
        if cancelRequested {
            cancelRequested = false
            await cancelJob(status, generation: generation)
        } else if status.state == "completed", let recordingID = status.recordingID {
            activeJob = nil
            pendingIntent = nil
            displayState = nextRecoveredStageState(completedRecordingID: recordingID)
            refreshLibrary()
        } else if status.state == "failed" {
            displayState = .failed(status.error ?? "Audio import failed.")
            pendingIntent = IntentReference(
                stageID: status.stageID, intentID: status.intentID, intentDigest: status.intentDigest)
        } else if status.state == "cancelled" {
            displayState = .idle
            activeJob = nil
            pendingIntent = nil
        } else {
            displayState = .running(status)
            if status.state == "held" {
                pendingIntent = IntentReference(
                    stageID: status.stageID, intentID: status.intentID, intentDigest: status.intentDigest)
            }
            poll(status, generation: generation)
        }
    }

    func cancelJob(_ status: ScarecrowMacAudioImportJobStatus, generation: UUID) async {
        guard operationID == generation else { return }
        displayState = .cancelling
        let reference = IntentReference(
            stageID: status.stageID, intentID: status.intentID, intentDigest: status.intentDigest)
        do {
            guard let terminal = try await requestCancellation(reference, generation: generation) else {
                guard operationID == generation else { return }
                displayState = .failed("The import is still stopping. Its progress remains available for Resume.")
                activeJob = status
                pendingIntent = reference
                return
            }
            _ = await finishCancellation(terminal, generation: generation, forRootChange: false)
        } catch {
            guard operationID == generation else { return }
            displayState = .failed(error.localizedDescription)
            activeJob = status
            pendingIntent = reference
        }
    }

    func cancelIntent(_ reference: IntentReference, generation: UUID) async {
        guard operationID == generation else { return }
        displayState = .cancelling
        do {
            guard let terminal = try await requestCancellation(reference, generation: generation) else {
                guard operationID == generation else { return }
                displayState = .failed("The import is still stopping. Its progress remains available for Resume.")
                pendingIntent = reference
                return
            }
            _ = await finishCancellation(terminal, generation: generation, forRootChange: false)
        } catch {
            guard operationID == generation else { return }
            displayState = .failed(error.localizedDescription)
            pendingIntent = reference
        }
    }

    func requestCancellation(
        _ reference: IntentReference,
        generation: UUID
    ) async throws -> ScarecrowMacAudioImportJobStatus? {
        guard operationID == generation else { return nil }
        let accepted = try await sendJobCommand(
            "import_audio_cancel",
            payload: ["intent_id": reference.intentID, "intent_digest": reference.intentDigest],
            expectedStageID: reference.stageID,
            expectedIntentID: reference.intentID,
            expectedIntentDigest: reference.intentDigest)
        guard operationID == generation else { return nil }
        return await waitForTerminal(accepted, attempts: 60, generation: generation)
    }

    @discardableResult
    func finishCancellation(
        _ terminal: ScarecrowMacAudioImportJobStatus,
        generation: UUID,
        forRootChange: Bool
    ) async -> Bool {
        guard operationID == generation else { return false }
        let reference = IntentReference(
            stageID: terminal.stageID, intentID: terminal.intentID, intentDigest: terminal.intentDigest)
        guard await settleStageOwnership(terminal, generation: generation) else { return false }
        guard operationID == generation else { return false }

        if terminal.state == "completed", let recordingID = terminal.recordingID {
            activeJob = nil
            pendingIntent = nil
            displayState = nextRecoveredStageState(completedRecordingID: recordingID)
            refreshLibrary()
            return true
        }
        if terminal.committed {
            activeJob = terminal
            pendingIntent = reference
            displayState = .running(terminal)
            refreshLibrary()
            return !forRootChange
        }
        if terminal.state == "cancelled" || terminal.state == "failed" {
            activeJob = terminal.state == "failed" && !forRootChange ? terminal : nil
            pendingIntent = terminal.state == "failed" && !forRootChange ? reference : nil
            displayState = terminal.state == "failed"
                ? .failed(terminal.error ?? "Audio import failed.")
                : nextRecoveredStageState()
            refreshLibrary()
            return true
        }
        activeJob = terminal
        pendingIntent = reference
        displayState = .running(terminal)
        refreshLibrary()
        return !forRootChange
    }

    private func waitForTerminal(
        _ initial: ScarecrowMacAudioImportJobStatus,
        attempts: Int,
        generation: UUID
    ) async -> ScarecrowMacAudioImportJobStatus? {
        var status = initial
        for _ in 0..<attempts {
            guard operationID == generation else { return nil }
            if Self.isTerminal(status.state) { activeJob = status; return status }
            do {
                try await Task.sleep(for: .milliseconds(500))
                guard operationID == generation else { return nil }
                let nextStatus = try await sendJobCommand("import_audio_status", payload: [
                    "intent_id": initial.intentID,
                    "intent_digest": initial.intentDigest,
                ], expectedStageID: initial.stageID,
                   expectedIntentID: initial.intentID,
                   expectedIntentDigest: initial.intentDigest)
                guard operationID == generation else { return nil }
                status = nextStatus
            } catch {
                return nil
            }
        }
        guard operationID == generation else { return nil }
        activeJob = status
        return nil
    }

    @discardableResult
    func finishStagingCancellation() async -> Bool {
        if let stagingCleanupTask { return await stagingCleanupTask.value }
        let cleanup = Task { @MainActor [weak self] in
            guard let self else { return false }
            return await self.performStagingCancellationCleanup()
        }
        stagingCleanupTask = cleanup
        let result = await cleanup.value
        stagingCleanupTask = nil
        return result
    }

    private func performStagingCancellationCleanup() async -> Bool {
        guard let task = stagingTask else { return true }
        let root = recordingsRoot
        let quota = self.quota
        let discard = discardStage
        do {
            let stage = try await task.value
            try await Task.detached { try discard(stage.stageID, root, quota) }.value
        } catch ScarecrowMacAudioFileImportError.cancelled {
            // The decoder removed partial files and released its reservation.
        } catch is CancellationError {
            // The task was cancelled before the decoder produced a stage.
        } catch {
            if let stage = try? await task.value { stagedFile = stage }
            displayState = .failed(error.localizedDescription)
            return false
        }
        stagingTask = nil
        stagingCancellation = nil
        stagedFile = nil
        if activeJob == nil { displayState = nextRecoveredStageState() }
        return true
    }

    func sendJobCommand(
        _ command: String,
        payload: [String: Any],
        expectedStageID: String? = nil,
        expectedIntentID: String? = nil,
        expectedIntentDigest: String? = nil
    ) async throws -> ScarecrowMacAudioImportJobStatus {
        let response = try await bridge.sendDocumentCommand(
            name: command,
            payload: payload,
            requestID: UUID().uuidString.lowercased())
        guard response.ok else {
            throw ScarecrowBridgeClientError.commandFailed(
                response.error ?? "Audio import failed.", code: response.errorCode)
        }
        return try ScarecrowMacAudioImportJobStatus.decode(
            response.payloadDictionary,
            expectedStageID: expectedStageID ?? stagedFile?.stageID.uuidString.lowercased(),
            expectedIntentID: expectedIntentID,
            expectedIntentDigest: expectedIntentDigest)
    }

    @discardableResult
    private func releaseClaimedStage(generation: UUID) async -> Bool {
        guard let stage = stagedFile else { return true }
        let root = recordingsRoot
        let quota = self.quota
        let release = releaseStageQuota
        do {
            try await Task.detached { try release(stage.stageID, root, quota) }.value
            guard operationID == generation else { return false }
            stagedFile = nil
            recoveredStages.removeAll { $0.stageID == stage.stageID }
            recoveredStage = false
            beginAttempted = false
            return true
        } catch {
            if operationID == generation { displayState = .failed(error.localizedDescription) }
            return false
        }
    }

    func settleStageOwnership(
        _ status: ScarecrowMacAudioImportJobStatus,
        generation: UUID
    ) async -> Bool {
        guard stagedFile != nil else { return true }
        if status.committed { return await releaseClaimedStage(generation: generation) }
        guard status.state == "cancelled" || status.state == "failed" else { return true }
        if status.stageClaimed { return await releaseClaimedStage(generation: generation) }
        return await discardStagedFile(generation: generation)
    }

    func discardStagedFile(generation: UUID) async -> Bool {
        guard let stage = stagedFile else { return true }
        let root = recordingsRoot
        let quota = self.quota
        let discard = discardStage
        do {
            try await Task.detached { try discard(stage.stageID, root, quota) }.value
            guard operationID == generation else { return false }
            stagedFile = nil
            recoveredStages.removeAll { $0.stageID == stage.stageID }
            recoveredStage = false
            beginAttempted = false
            return true
        } catch {
            if operationID == generation { displayState = .failed(error.localizedDescription) }
            return false
        }
    }

    func resetForNewOperation() {
        operationID = UUID()
        pollTask?.cancel()
        pollTask = nil
        cancelRequested = false
        activeJob = nil
        pendingIntent = nil
    }

    private func nextRecoveredStageState(completedRecordingID: String? = nil) -> DisplayState {
        if stagedFile == nil, let next = recoveredStages.first {
            stagedFile = next
            recoveredStage = true
            beginAttempted = true
            return .staged
        }
        recoveredStage = false
        beginAttempted = false
        if let completedRecordingID { return .completed(completedRecordingID) }
        return .idle
    }

    static func isTerminal(_ state: String) -> Bool {
        ["held", "completed", "cancelled", "failed"].contains(state)
    }

    static func isSafeIntent(_ intentID: String, digest: String) -> Bool {
        UUID(uuidString: intentID)?.uuidString.lowercased() == intentID
            && digest.range(of: #"^[0-9a-f]{64}$"#, options: .regularExpression) != nil
    }

    static func phaseLabel(_ phase: String) -> String {
        switch phase {
        case "claiming": "Preparing import…"
        case "transcribing": "Transcribing audio…"
        case "publishing": "Saving recording…"
        case "postprocessing": "Identifying speakers and preparing summary…"
        case "held": "Import paused. Resume to continue processing."
        case "cancelled": "Import cancelled."
        case "failed": "Import failed."
        case "complete": "Finishing import…"
        default: "Processing imported audio…"
        }
    }
}
