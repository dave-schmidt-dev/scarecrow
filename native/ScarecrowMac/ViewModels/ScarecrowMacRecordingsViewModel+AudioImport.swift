import Foundation
import SwiftUI
import ScarecrowShared

@MainActor
final class ScarecrowMacAudioImportViewModel: ObservableObject {
    struct IntentReference: Equatable, Sendable {
        let stageID: String
        let intentID: String
        let intentDigest: String
    }

    enum DisplayState: Equatable {
        case idle
        case restoring
        case staged
        case decoding(ScarecrowMacAudioImportProgress)
        case submitting
        case running(ScarecrowMacAudioImportJobStatus)
        case cancelling
        case failed(String)
        case completed(String)
    }

    @Published var displayState: DisplayState = .idle

    var bridge: any ScarecrowBridgeServing
    var recordingsRoot: URL
    var quota: ScarecrowMacImportQuota
    let refreshLibrary: @MainActor () -> Void
    let stageFile: @Sendable (
        URL, URL, ScarecrowMacImportQuota, ScarecrowMacAudioImportCancellation,
        @escaping @Sendable (ScarecrowMacAudioImportProgress) -> Void
    ) throws -> ScarecrowMacAudioImportStage
    let discardStage: @Sendable (UUID, URL, ScarecrowMacImportQuota) throws -> Void
    let releaseStageQuota: @Sendable (UUID, URL, ScarecrowMacImportQuota) throws -> Void
    let recoverStages: @Sendable (URL, ScarecrowMacImportQuota) throws -> [ScarecrowMacAudioImportStage]

    var operationID = UUID()
    var stagingCancellation: ScarecrowMacAudioImportCancellation?
    var stagingTask: Task<ScarecrowMacAudioImportStage, Error>?
    var stagedFile: ScarecrowMacAudioImportStage?
    var recoveredStages: [ScarecrowMacAudioImportStage] = []
    var activeJob: ScarecrowMacAudioImportJobStatus?
    var pendingIntent: IntentReference?
    var beginTask: Task<Void, Never>?
    var resumeTask: Task<Void, Never>?
    var restoreTask: Task<[ScarecrowMacAudioImportStage], Error>?
    var pollTask: Task<Void, Never>?
    var stagingCleanupTask: Task<Bool, Never>?
    var beginAttempted = false
    var cancelRequested = false

    init(
        bridge: any ScarecrowBridgeServing,
        recordingsRoot: URL,
        quota: ScarecrowMacImportQuota,
        refreshLibrary: @escaping @MainActor () -> Void,
        stageFile: @escaping @Sendable (
            URL, URL, ScarecrowMacImportQuota, ScarecrowMacAudioImportCancellation,
            @escaping @Sendable (ScarecrowMacAudioImportProgress) -> Void
        ) throws -> ScarecrowMacAudioImportStage = { sourceURL, root, quota, cancellation, progress in
            try ScarecrowMacAudioFileImport.shared.stage(
                sourceURL: sourceURL,
                recordingsRoot: root,
                quota: quota,
                cancellation: cancellation,
                progress: progress)
        },
        discardStage: @escaping @Sendable (UUID, URL, ScarecrowMacImportQuota) throws -> Void = { stageID, root, quota in
            try ScarecrowMacAudioFileImport.shared.discard(
                stageID: stageID,
                recordingsRoot: root,
                quota: quota)
        },
        releaseStageQuota: @escaping @Sendable (UUID, URL, ScarecrowMacImportQuota) throws -> Void = { stageID, root, quota in
            try ScarecrowMacAudioFileImport.shared.releaseQuotaReservation(
                stageID: stageID,
                recordingsRoot: root,
                quota: quota)
        },
        recoverStages: @escaping @Sendable (URL, ScarecrowMacImportQuota) throws -> [ScarecrowMacAudioImportStage] = { root, quota in
            try ScarecrowMacAudioFileImport.shared.recoverPendingStages(
                recordingsRoot: root,
                quota: quota)
        }
    ) {
        self.bridge = bridge
        self.recordingsRoot = recordingsRoot.standardizedFileURL
        self.quota = quota
        self.refreshLibrary = refreshLibrary
        self.stageFile = stageFile
        self.discardStage = discardStage
        self.releaseStageQuota = releaseStageQuota
        self.recoverStages = recoverStages
        restorePendingStages()
    }

    var isBusy: Bool {
        switch displayState {
        case .restoring, .decoding, .submitting, .cancelling: true
        case .running(let status): status.state != "held" && status.state != "failed"
        case .idle, .staged, .failed, .completed: false
        }
    }

    var canChooseFile: Bool { !isBusy && activeJob == nil && pendingIntent == nil && stagedFile == nil }
    var canCancel: Bool {
        switch displayState {
        case .decoding, .submitting: true
        case .running(let status): status.state != "held" && status.state != "failed"
        case .idle, .restoring, .staged, .cancelling, .failed, .completed: false
        }
    }
    var canRetry: Bool {
        if stagedFile != nil { return !isBusy }
        return !isBusy && (activeJob.map { ["held", "failed"].contains($0.state) } == true || pendingIntent != nil)
    }
    var retryLabel: String { activeJob != nil || pendingIntent != nil || recoveredStage ? "Resume" : "Retry" }
    var cancelLabel: String {
        if case .running(let status) = displayState, status.committed { return "Pause" }
        return activeJob?.committed == true ? "Pause" : "Cancel"
    }
    var recoveredStage = false

    var statusMessage: String? {
        switch displayState {
        case .idle:
            return nil
        case .restoring:
            return "Checking for a saved audio import…"
        case .staged:
            return "A saved audio import is ready to resume."
        case .decoding(let progress):
            let phase: String
            switch progress.phase {
            case .validating: phase = "Preparing audio…"
            case .hashingSource: phase = "Checking source audio…"
            case .decoding: phase = "Decoding audio…"
            case .finalizing: phase = "Finalizing audio…"
            }
            let fraction: Double?
            if progress.phase == .hashingSource,
               let total = progress.totalBytes, total > 0, let current = progress.bytesProcessed {
                fraction = min(1, Double(current) / Double(total))
            } else if let total = progress.totalFrames, total > 0 {
                fraction = min(1, Double(progress.framesDecoded) / Double(total))
            } else {
                fraction = nil
            }
            guard let fraction else { return phase }
            return "\(phase) \(Int((fraction * 100).rounded()))%"
        case .submitting:
            return "Starting import…"
        case .running(let status):
            if status.state == "held" { return "Import paused. Resume to continue processing." }
            if status.totalFrames > 0 {
                let fraction = min(1, Double(status.processedFrames) / Double(status.totalFrames))
                return "\(Self.phaseLabel(status.phase)) \(Int((fraction * 100).rounded()))%"
            }
            return Self.phaseLabel(status.phase)
        case .cancelling:
            return "Cancelling import…"
        case .failed(let message):
            return message
        case .completed:
            return "Audio imported."
        }
    }

    var progressFraction: Double? {
        switch displayState {
        case .decoding(let progress):
            if progress.phase == .hashingSource,
               let total = progress.totalBytes, total > 0, let current = progress.bytesProcessed {
                return min(1, Double(current) / Double(total))
            }
            guard let total = progress.totalFrames, total > 0 else { return nil }
            return min(1, Double(progress.framesDecoded) / Double(total))
        case .running(let status):
            guard status.totalFrames > 0 else { return nil }
            return min(1, Double(status.processedFrames) / Double(status.totalFrames))
        case .idle, .restoring, .staged, .submitting, .cancelling, .failed, .completed:
            return nil
        }
    }

    private func restorePendingStages() {
        let generation = operationID
        let root = recordingsRoot
        let quota = self.quota
        let recover = recoverStages
        displayState = .restoring
        let task = Task.detached(priority: .utility) { try recover(root, quota) }
        restoreTask = task
        Task { [weak self] in
            guard let self else { return }
            do {
                let stages = try await task.value
                guard self.operationID == generation, self.recordingsRoot == root else { return }
                self.recoveredStages = stages.sorted {
                    $0.stageID.uuidString.lowercased() < $1.stageID.uuidString.lowercased()
                }
                self.stagedFile = self.recoveredStages.first
                self.recoveredStage = self.stagedFile != nil
                self.beginAttempted = self.stagedFile != nil
                self.restoreTask = nil
                self.displayState = self.stagedFile == nil ? .idle : .staged
            } catch {
                guard self.operationID == generation, self.recordingsRoot == root else { return }
                self.restoreTask = nil
                self.displayState = .failed("Could not restore a saved audio import: \(error.localizedDescription)")
            }
        }
    }

    func importFile(from sourceURL: URL) {
        guard !isBusy else { return }
        guard stagedFile == nil else { return }
        resetForNewOperation()
        let generation = operationID
        let root = recordingsRoot
        let cancellation = ScarecrowMacAudioImportCancellation()
        stagingCancellation = cancellation
        displayState = .decoding(.init(phase: .validating, framesDecoded: 0, totalFrames: nil))
        let stageFile = self.stageFile
        let quota = self.quota
        stagingTask = Task.detached(priority: .userInitiated) {
            try stageFile(sourceURL, root, quota, cancellation) { progress in
                Task { @MainActor [weak self] in
                    guard let self, self.operationID == generation,
                          self.recordingsRoot == root else { return }
                    self.displayState = .decoding(progress)
                }
            }
        }
        Task { [weak self] in
            guard let self else { return }
            do {
                let stage = try await self.stagingTask?.value
                guard let stage else { return }
                guard self.operationID == generation, self.recordingsRoot == root else {
                    // Root-change cleanup owns this stage after it invalidates the generation.
                    return
                }
                self.stagingTask = nil
                self.stagingCancellation = nil
                self.stagedFile = stage
                self.beginTask = Task { [weak self] in
                    guard let self else { return }
                    await self.submitStagedFile(generation: generation)
                    if self.operationID == generation { self.beginTask = nil }
                }
            } catch ScarecrowMacAudioFileImportError.cancelled {
                guard self.operationID == generation else { return }
                self.stagingTask = nil
                self.stagingCancellation = nil
                self.displayState = .idle
            } catch {
                guard self.operationID == generation else { return }
                self.stagingTask = nil
                self.stagingCancellation = nil
                self.displayState = .failed(error.localizedDescription)
            }
        }
    }

    func retry() {
        guard canRetry else { return }
        if stagedFile != nil {
            let generation = operationID
            beginTask = Task { [weak self] in
                guard let self else { return }
                await self.submitStagedFile(generation: generation)
                if self.operationID == generation { self.beginTask = nil }
            }
        } else if let activeJob {
            Task {
                await resume(
                    stageID: activeJob.stageID,
                    intentID: activeJob.intentID,
                    intentDigest: activeJob.intentDigest)
            }
        } else if let pendingIntent {
            Task {
                await resume(
                    stageID: pendingIntent.stageID,
                    intentID: pendingIntent.intentID,
                    intentDigest: pendingIntent.intentDigest)
            }
        }
    }

    func resume(stageID: String, intentID: String, intentDigest: String) async {
        guard !isBusy, stagedFile == nil,
              Self.isSafeIntent(intentID, digest: intentDigest) else { return }
        resetForNewOperation()
        let reference = IntentReference(stageID: stageID, intentID: intentID, intentDigest: intentDigest)
        pendingIntent = reference
        let generation = operationID
        displayState = .submitting
        let task = Task { [weak self] in
            guard let self else { return }
            await self.performResume(reference, generation: generation)
        }
        resumeTask = task
        await task.value
    }

    private func performResume(_ reference: IntentReference, generation: UUID) async {
        do {
            let status = try await sendJobCommand(
                "import_audio_resume",
                payload: ["intent_id": reference.intentID, "intent_digest": reference.intentDigest],
                expectedStageID: reference.stageID,
                expectedIntentID: reference.intentID,
                expectedIntentDigest: reference.intentDigest)
            guard operationID == generation else { return }
            pendingIntent = nil
            resumeTask = nil
            await accept(status, generation: generation)
        } catch {
            guard operationID == generation else { return }
            resumeTask = nil
            displayState = .failed(error.localizedDescription)
        }
    }

    func cancel() {
        guard canCancel else { return }
        if let cancellation = stagingCancellation {
            displayState = .cancelling
            cancellation.cancel()
            Task { await finishStagingCancellation() }
            return
        }
        let generation = operationID
        cancelRequested = true
        displayState = .cancelling
        if let activeJob {
            cancelRequested = false
            pollTask?.cancel()
            Task { await cancelJob(activeJob, generation: generation) }
        } else if beginTask != nil || resumeTask != nil {
            // The in-flight reply supplies the stable intent needed to cancel safely.
        } else if let pendingIntent {
            cancelRequested = false
            Task { await cancelIntent(pendingIntent, generation: generation) }
        }
    }

    /// Drain old-root work before the bridge reconnects with another library root.
    func prepareForRootChange() async -> Bool {
        operationID = UUID()
        let generation = operationID
        pollTask?.cancel()
        pollTask = nil

        if let task = restoreTask {
            do {
                let stages = try await task.value
                guard operationID == generation else { return false }
                recoveredStages = stages.sorted {
                    $0.stageID.uuidString.lowercased() < $1.stageID.uuidString.lowercased()
                }
                stagedFile = recoveredStages.first
                recoveredStage = stagedFile != nil
                beginAttempted = stagedFile != nil
                restoreTask = nil
            } catch {
                guard operationID == generation else { return false }
                displayState = .failed("Could not restore a saved audio import: \(error.localizedDescription)")
                return false
            }
        }

        if let cancellation = stagingCancellation {
            displayState = .cancelling
            cancellation.cancel()
            guard await finishStagingCancellation() else { return false }
        }

        if let task = beginTask {
            displayState = .cancelling
            await task.value
            beginTask = nil
        }
        if let task = resumeTask {
            displayState = .cancelling
            await task.value
            resumeTask = nil
        }

        var reference = pendingIntent ?? activeJob.map {
            IntentReference(stageID: $0.stageID, intentID: $0.intentID, intentDigest: $0.intentDigest)
        }
        if reference == nil, beginAttempted, let stage = stagedFile {
            // A lost Begin reply is resolved by replaying the immutable stage request.
            displayState = .cancelling
            do {
                let status = try await sendJobCommand(
                    "import_audio_begin", payload: beginPayload(stage),
                    expectedStageID: stage.stageID.uuidString.lowercased())
                guard operationID == generation else { return false }
                guard await settleStageOwnership(status, generation: generation) else { return false }
                activeJob = status
                reference = IntentReference(
                    stageID: status.stageID, intentID: status.intentID, intentDigest: status.intentDigest)
            } catch {
                guard operationID == generation else { return false }
                displayState = .failed("Could not reconcile the prior import request: \(error.localizedDescription)")
                return false
            }
        }

        if let reference {
            if let current = activeJob, Self.isTerminal(current.state) {
                guard await finishCancellation(current, generation: generation, forRootChange: true) else {
                    return false
                }
            } else {
                displayState = .cancelling
                do {
                    guard let terminal = try await requestCancellation(reference, generation: generation) else {
                        displayState = .failed("The current import is still stopping. Try changing folders again shortly.")
                        return false
                    }
                    guard await finishCancellation(terminal, generation: generation, forRootChange: true) else {
                        return false
                    }
                } catch {
                    guard operationID == generation else { return false }
                    displayState = .failed(error.localizedDescription)
                    return false
                }
            }
        } else if stagedFile != nil {
            guard await discardStagedFile(generation: generation) else { return false }
        }

        guard operationID == generation else { return false }
        guard activeJob == nil, pendingIntent == nil, stagedFile == nil else { return false }
        activeJob = nil
        beginAttempted = false
        recoveredStage = false
        recoveredStages = []
        displayState = .idle
        return true
    }

    func reconfigure(recordingsRoot: URL, quota: ScarecrowMacImportQuota) {
        precondition(!isBusy && stagedFile == nil && activeJob == nil && pendingIntent == nil && restoreTask == nil)
        self.recordingsRoot = recordingsRoot.standardizedFileURL
        self.quota = quota
    }

    private func beginPayload(_ stage: ScarecrowMacAudioImportStage) -> [String: Any] {
        [
            "stage_id": stage.stageID.uuidString.lowercased(),
            "source_sha256": stage.sourceSHA256,
            "source_bytes": stage.sourceByteCount,
            "source_format": stage.sourceFormat.rawValue,
            "audio_sha256": stage.audioSHA256,
            "audio_bytes": stage.byteCount,
            "sample_rate": stage.sampleRate,
            "channels": stage.channels,
            "sample_format": "s16le",
            "frames": stage.frameCount,
        ]
    }

    private func submitStagedFile(generation: UUID) async {
        guard let stage = stagedFile else { return }
        guard operationID == generation else { return }
        displayState = .submitting
        beginAttempted = true
        do {
            let status = try await sendJobCommand(
                "import_audio_begin",
                payload: beginPayload(stage),
                expectedStageID: stage.stageID.uuidString.lowercased())
            guard operationID == generation else { return }
            guard await settleStageOwnership(status, generation: generation) else { return }
            await accept(status, generation: generation)
        } catch let error as ScarecrowBridgeClientError {
            guard operationID == generation else { return }
            displayState = .failed(error.localizedDescription)
        } catch {
            guard operationID == generation else { return }
            displayState = .failed(error.localizedDescription)
        }
    }

}
