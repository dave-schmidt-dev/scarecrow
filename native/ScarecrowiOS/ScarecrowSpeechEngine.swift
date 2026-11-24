@preconcurrency import AVFoundation
import CoreMedia
import Foundation
import os
import ScarecrowShared
import Speech

@MainActor
public final class ScarecrowSpeechEngine: NSObject, ScarecrowiOSAudioRecording {
    public private(set) var isRecording = false
    public private(set) var captureState: ScarecrowSpeechCaptureState = .idle
    public private(set) var heldPeak: Double = 0
    public private(set) var transcripts: [ScarecrowSpeechTranscript] = []
    public var onModelState: (@Sendable (ScarecrowSpeechModelState) -> Void)?
    public var onTranscripts: (@Sendable ([ScarecrowSpeechTranscript]) -> Void)?
    public var onPeak: (@Sendable (Double) -> Void)?
    /// Mid-recording failures. Always delivered on a later main-queue turn, so
    /// a caller that wires this right after `start()` cannot miss one.
    public var onCaptureIssue: (@Sendable (ScarecrowSpeechCaptureIssue) -> Void)?
    /// Mid-recording capture transitions (interruptions, route changes) with frame and gap.
    public var onCaptureTransition: (@Sendable (ScarecrowCaptureTransitionRecord) -> Void)?
    /// Running advancing frame count reporter for continuity.
    public var onAdvancingFrames: (@Sendable (Int64) -> Void)?

    private let continuityTracker = ScarecrowCaptureContinuityTracker()
    private let generationGuard = ScarecrowSpeechGenerationGuard()
    private var activeCaptureGeneration: UUID?
    private let transitionJournal: ScarecrowCaptureTransitionJournal
    public var currentAudioSampleFrame: Int64 { continuityTracker.currentSampleFrame }
    public var lastAudioProgressAt: Date? { continuityTracker.lastWriterProgressAt }

    private let outputURL: URL
    private let incompleteURL: URL
    private let resumesExistingCapture: Bool
    private let audioSession: any ScarecrowAudioSession
    private let analyzerFactory: ScarecrowSpeechAnalyzerFactory
    private let speechFinalizationTimeoutNanoseconds: UInt64
    private let engine = AVAudioEngine()
    /// Floor for the handoff slots, independent of what the session reports.
    ///
    /// Covers the 0.1s system default at 48 kHz (4800 frames) even if the
    /// preferred IO buffer duration is refused outright and `ioBufferDuration`
    /// still reads small, which is the exact combination that produced a
    /// 44-byte WAV with no error anywhere in the path.
    static let minimumTapFrames = 8_192

    private let handoff = ScarecrowPCMBufferHandoff()
    private let tapCounters = ScarecrowTapCounters()
    private let transcriptStore = ScarecrowSpeechTranscriptStore()
    private let lifecycle = ScarecrowSpeechLifecycle()
    private lazy var audioSessionEvents = ScarecrowSpeechAudioSessionEvents(lifecycle: lifecycle)
    private var worker: ScarecrowAudioWorker?
    private var analyzer: (any ScarecrowSpeechAnalyzing)?
    private var transcriber: SpeechTranscriber?
    private var analysisTask: Task<Void, Never>?
    private var resultTask: Task<Void, Never>?
    private var installProgressTask: Task<Void, Never>?
    private var observers: [NSObjectProtocol] = []
    /// Set only after an analyzer has been prepared to receive the stream.
    /// The stream itself is wired before the worker timer starts.
    private var analyzerInputIsAvailable = false
    private var closeTask: Task<ScarecrowSpeechCloseOutcome, Never>?
    private var inputTapInstalled = false

    public init(url: URL, resumesExistingCapture: Bool = false) {
        outputURL = url
        incompleteURL = url.appendingPathExtension("incomplete")
        transitionJournal = ScarecrowCaptureTransitionJournal(url: url.appendingPathExtension("continuity"))
        self.resumesExistingCapture = resumesExistingCapture
        speechFinalizationTimeoutNanoseconds = 2_000_000_000
        audioSession = ScarecrowSystemAudioSession()
        analyzerFactory = { ScarecrowSystemSpeechAnalyzer(modules: $0) }
        super.init()
    }

    init(
        url: URL,
        resumesExistingCapture: Bool = false,
        audioSession: any ScarecrowAudioSession,
        analyzerFactory: @escaping ScarecrowSpeechAnalyzerFactory,
        speechFinalizationTimeoutNanoseconds: UInt64 = 2_000_000_000
    ) {
        outputURL = url
        incompleteURL = url.appendingPathExtension("incomplete")
        transitionJournal = ScarecrowCaptureTransitionJournal(url: url.appendingPathExtension("continuity"))
        self.resumesExistingCapture = resumesExistingCapture
        self.audioSession = audioSession
        self.analyzerFactory = analyzerFactory
        self.speechFinalizationTimeoutNanoseconds = speechFinalizationTimeoutNanoseconds
        super.init()
    }

    /// Recovery leaves the marker in place until this resumed capture is durably closed.
    public convenience init(resumingIncompleteCaptureAt url: URL) {
        self.init(url: url, resumesExistingCapture: true)
    }

    public static func recoverIncompleteCapture(at url: URL, action: ScarecrowSpeechRecoveryAction) throws -> ScarecrowSpeechEngine? {
        let marker = url.appendingPathExtension("incomplete")
        guard FileManager.default.fileExists(atPath: marker.path) else { return nil }
        switch action {
        case .resume:
            return ScarecrowSpeechEngine(resumingIncompleteCaptureAt: url)
        case .finalize:
            try ScarecrowWAVWriter.finalizeIncompleteWAV(at: url)
            // Enrollment retires this marker only after its library journal.
            return nil
        case .discard:
            try? FileManager.default.removeItem(at: url)
            try FileManager.default.removeItem(at: marker)
            return nil
        }
    }

    /// Finds the active capture left in the durable staging directory and
    /// applies the existing marker-based recovery action. Only one capture can
    /// be active at a time, so recovery intentionally selects one WAV marker.
    public static func recoverIncompleteCapture(
        in directory: URL,
        action: ScarecrowSpeechRecoveryAction
    ) throws -> ScarecrowSpeechEngine? {
        let fileManager = FileManager.default
        guard fileManager.fileExists(atPath: directory.path) else { return nil }
        let marker = try fileManager.contentsOfDirectory(
            at: directory,
            includingPropertiesForKeys: nil,
            options: [.skipsHiddenFiles]
        )
        .filter {
            $0.pathExtension == "incomplete"
                && $0.deletingPathExtension().pathExtension.lowercased() == "wav"
        }
        .sorted { $0.lastPathComponent < $1.lastPathComponent }
        .first
        guard let marker else { return nil }
        return try recoverIncompleteCapture(
            at: marker.deletingPathExtension(),
            action: action
        )
    }

    public func start() throws {
        guard !isRecording else { return }
        try FileManager.default.createDirectory(at: outputURL.deletingLastPathComponent(), withIntermediateDirectories: true)
        if !resumesExistingCapture { try transitionJournal.clear() }
        try Data("capture in progress\n".utf8).write(to: incompleteURL, options: .atomic)
        let generation = generationGuard.begin()
        activeCaptureGeneration = generation
        let newWriter = ScarecrowWAVWriter(url: outputURL)
        do {
            try newWriter.open(resuming: resumesExistingCapture)
            try configureSession()
            try installInputTap()
            let analysisInput = startWorker(writer: newWriter, generation: generation)
            observeAudioSessionChanges()
            beginSpeechAnalysis(input: analysisInput, generation: generation)
            isRecording = true
            closeTask = nil
            lifecycle.begin()
            captureState = .recording
            ScarecrowLog.shared.notice(
                ScarecrowLogCategory.engine,
                "capture started at \(outputURL.lastPathComponent)"
                    + " resuming=\(resumesExistingCapture)"
            )
        } catch {
            invalidateCaptureGeneration(generation)
            ScarecrowLog.shared.error(ScarecrowLogCategory.engine, "capture failed to start: \(error)")
            // Release what was opened before the failure: a half-started tap
            // or an active session would keep the microphone.
            stopInput()
            deactivateAudioSession()
            try? newWriter.closeDurably()
            // A resumed capture's marker is its only recovery evidence; removing
            // it orphans the recovered WAV. Only a brand-new capture's goes.
            if !resumesExistingCapture {
                try? FileManager.default.removeItem(at: incompleteURL)
            }
            throw error
        }
    }

    public func pause() {
        guard isRecording, lifecycle.userPause() else { return }
        pauseInput()
    }

    public func markBackgroundCaptureStalled(since date: Date) {
        guard isRecording, lifecycle.pauseForRecovery() else { return }
        pauseInput()
        publishTransition(continuityTracker.markInterruptionBegan(
            at: date,
            details: "input_stalled_after_background"))
        onCaptureIssue?(.captureInterrupted)
    }

    public func resume() throws {
        do {
            guard try lifecycle.resume(restartingInput: { try reconfigureInput() }) else { return }
            finishPendingInterruption(details: "manual_resume")
            finishPendingRouteChange(details: "manual_resume")
        } catch {
            stopInput()
            throw error
        }
        captureState = .recording
    }

    /// Closes the microphone and WAV, then gives Speech a bounded chance to
    /// emit its final result. Saved audio remains available for catch-up if it
    /// does not finish before the close limit.
    public func close() async -> ScarecrowSpeechCloseOutcome {
        if let closeTask { return await closeTask.value }
        let task = Task { @MainActor in
            guard let closedCapture = self.stopMicrophoneAndCloseAudio() else { return ScarecrowSpeechCloseOutcome.unavailable }
            guard closedCapture.audio == .durablyClosed else {
                let outcome = ScarecrowSpeechCloseOutcome(
                    microphone: .stopped, audio: closedCapture.audio,
                    speech: .incomplete(reason: "Audio closure was not proven."))
                self.finishClose(outcome.speech)
                return outcome
            }
            return await self.close(
                capturedAudioRange: closedCapture.range,
                preResumeCaptureOffsetSeconds: closedCapture.preResumeCaptureOffsetSeconds,
                analysisInputWasComplete: closedCapture.analysisInputWasComplete,
                capturedSampleFrameCount: closedCapture.capturedSampleFrameCount)
        }
        closeTask = task
        return await task.value
    }

    /// Completes the speech half of close after the microphone and durable WAV
    /// have independently acknowledged shutdown. Speech finalization cannot
    /// hold the microphone or the durable saved-audio recovery path open.
    func close(
        capturedAudioRange: ScarecrowSpeechAudioRange,
        preResumeCaptureOffsetSeconds: Double? = nil,
        analysisInputWasComplete: Bool = true,
        capturedSampleFrameCount: Int64? = nil
    ) async -> ScarecrowSpeechCloseOutcome {
        let speechAcknowledgement: ScarecrowSpeechCloseOutcome.SpeechAcknowledgement
        if let analyzer {
            speechAcknowledgement = await ScarecrowSpeechFinalizationRace().wait(
                for: analyzer,
                resultTask: resultTask,
                timeoutNanoseconds: speechFinalizationTimeoutNanoseconds)
        } else {
            speechAcknowledgement = .incomplete(reason: "Speech analysis was not ready before recording stopped.")
        }
        let audioCoverage: ScarecrowSpeechAudioCoverage
        if case .finalized = speechAcknowledgement, analyzerInputIsAvailable, analysisInputWasComplete {
            audioCoverage = .analyzerInputCovers(capturedAudioRange)
        } else {
            audioCoverage = .analyzerUnavailable(capturedAudioRange: capturedAudioRange)
        }
        finishClose(speechAcknowledgement)
        return .init(
            microphone: .stopped,
            audio: .durablyClosed,
            speech: speechAcknowledgement,
            transcripts: transcriptStore.snapshot,
            audioCoverage: audioCoverage,
            preResumeCaptureOffsetSeconds: preResumeCaptureOffsetSeconds ?? capturedAudioRange.startSeconds,
            capturedSampleFrameCount: capturedSampleFrameCount
        )
    }

    /// Compatibility close for synchronous callers. New callers that package
    /// transcripts must use `close()` and inspect its speech acknowledgement.
    public func stop() {
        guard stopMicrophoneAndCloseAudio() != nil else { return }
        finishClose(.incomplete(reason: "Synchronous stop did not await speech finalization."))
    }

    private struct ClosedCaptureRange {
        let audio: ScarecrowSpeechCloseOutcome.AudioAcknowledgement
        let range: ScarecrowSpeechAudioRange
        let preResumeCaptureOffsetSeconds: Double
        let analysisInputWasComplete: Bool
        let capturedSampleFrameCount: Int64
    }

    private func stopMicrophoneAndCloseAudio() -> ClosedCaptureRange? {
        guard isRecording, lifecycle.beginFinalization() else { return nil }
        isRecording = false
        captureState = .finalizing
        stopInput()
        removeObservers()
        let currentWorker = worker
        let audio = currentWorker?.finish(clearingMarkerAt: incompleteURL) ?? .unavailable
        let capturedAudioRange = currentWorker?.capturedAudioRange()
        let preResumeCaptureOffsetSeconds = currentWorker?.preResumeCaptureOffsetSeconds()
        let analysisInputWasComplete = currentWorker?.hasCompleteAnalysisInput() ?? false
        let capturedSampleFrameCount = currentWorker?.capturedSampleFrameCount() ?? 0
        worker = nil
        deactivateAudioSession()
        let range = capturedAudioRange ?? .init(startSeconds: 0, endSeconds: 0)
        return .init(
            audio: audio,
            range: range,
            preResumeCaptureOffsetSeconds: preResumeCaptureOffsetSeconds ?? range.startSeconds,
            analysisInputWasComplete: analysisInputWasComplete,
            capturedSampleFrameCount: capturedSampleFrameCount)
    }

    func deactivateAudioSession() {
        try? audioSession.deactivate()
    }

    private func finishClose(_ speechAcknowledgement: ScarecrowSpeechCloseOutcome.SpeechAcknowledgement) {
        stopInstallProgress()
        if let generation = activeCaptureGeneration { invalidateCaptureGeneration(generation) }
        analysisTask?.cancel()
        analysisTask = nil
        resultTask?.cancel()
        resultTask = nil
        analyzer = nil
        transcriber = nil
        analyzerInputIsAvailable = false
        lifecycle.finish()
        switch speechAcknowledgement {
        case .finalized:
            captureState = .finished
            ScarecrowLog.shared.notice(ScarecrowLogCategory.engine, "capture stopped with finalized speech")
        case let .incomplete(reason):
            captureState = .failed(message: "Speech transcription incomplete: \(reason)")
            ScarecrowLog.shared.error(ScarecrowLogCategory.engine, "capture stopped with incomplete speech: \(reason)")
        }
    }

    func configureSession() throws {
        try audioSession.activateForRecording()
        // Ask for a delivery size rather than discovering one. The system
        // default is roughly 0.1s, which is 4800 frames at 48 kHz; asking for
        // 20ms brings the callback close to the tap's requested 1024. This is
        // a preference, not a contract, which is why the handoff is also sized
        // from what the session actually reports below.
        ScarecrowLog.shared.info(
            ScarecrowLogCategory.audio,
            "session active rate=\(audioSession.sampleRate) inputs=\(audioSession.inputNumberOfChannels)"
                + " ioBuffer=\(audioSession.ioBufferDuration)s"
                + " route=\(audioSession.currentInputPortTypes.joined(separator: ","))"
        )
    }

    private func installInputTap() throws {
        let input = engine.inputNode
        input.removeTap(onBus: 0)
        engine.stop()
        let format = input.outputFormat(forBus: 0)
        let currentWorker = worker
        currentWorker?.drainPendingFramesForReconfiguration()

        // `bufferSize:` is a request, not a contract, and so is the preferred
        // IO buffer duration. Size the slots from what the session actually
        // reports, with headroom, so a route change to a longer buffer or a
        // higher rate cannot silently start dropping every callback again.
        let session = audioSession
        let expectedFrames = Int((session.ioBufferDuration * format.sampleRate).rounded(.up))
        handoff.reserve(
            frames: max(ScarecrowSpeechEngine.minimumTapFrames, expectedFrames * 2),
            channels: Int(format.channelCount)
        )
        ScarecrowLog.shared.info(
            ScarecrowLogCategory.audio,
            "installing tap format=\(format.sampleRate)Hz x\(format.channelCount)"
                + " ioBuffer=\(session.ioBufferDuration)s expectedFrames=\(expectedFrames)"
                + " handoffLimit=\(handoff.frameCapacity)x\(handoff.channelCapacity)"
        )
        input.installTap(
            onBus: 0,
            bufferSize: 1_024,
            format: nil,
            block: scarecrowTapBlock(handoff: handoff, counters: tapCounters)
        )
        inputTapInstalled = true
        engine.prepare()
        try engine.start()
    }

    private func stopInput() {
        // Only touch the input node once a tap exists: reading `inputNode`
        // creates it, which a start that failed before the tap never needed.
        if inputTapInstalled {
            engine.inputNode.removeTap(onBus: 0)
            inputTapInstalled = false
        }
        engine.stop()
    }

    private func pauseInput() {
        stopInput()
        worker?.drainPendingFramesForReconfiguration()
        captureState = .paused
    }

    private func reconfigureInput() throws {
        try configureSession()
        try installInputTap()
    }

    /// Every result the worker produces re-enters the main actor through
    /// `scarecrowOnMain`; the engine never runs on the audio queue itself.
    private func startWorker(writer: ScarecrowWAVWriter, generation: UUID) -> AsyncStream<AnalyzerInput> {
        let continuity = continuityTracker
        continuity.reset(baselineSamples: Int64(writer.preexistingSampleCount))
        let worker = ScarecrowAudioWorker(
            handoff: handoff,
            counters: tapCounters,
            onPeak: { [weak self, generationGuard = generationGuard] value in
                guard generationGuard.isCurrent(generation) else { return }
                scarecrowOnMain {
                    guard let self, self.acceptsCallbacks(generation) else { return }
                    self.heldPeak = value
                    self.onPeak?(value)
                }
            },
            onFailure: { [weak self, generationGuard = generationGuard] message in
                guard generationGuard.isCurrent(generation) else { return }
                ScarecrowLog.shared.error(ScarecrowLogCategory.audio, "worker failure: \(message)")
                scarecrowOnMain {
                    guard let self, self.acceptsCallbacks(generation) else { return }
                    // While recording this is news; after Stop the close
                    // outcome already carries it.
                    if self.isRecording { self.onCaptureIssue?(.captureFailed(message: message)) }
                    self.captureState = .failed(message: message)
                }
            },
            onDroppedBuffers: { [weak self, generationGuard = generationGuard] count in
                guard generationGuard.isCurrent(generation) else { return }
                scarecrowOnMain {
                    guard let self, self.acceptsCallbacks(generation), self.isRecording else { return }
                    self.onCaptureIssue?(.audioDropped(count: count))
                }
            },
            onAdvancingFrames: { [weak self, continuity, generationGuard = generationGuard] frames in
                guard let sampleFrame = generationGuard.valueIfCurrent(generation, {
                    continuity.recordAdvancingSamples(frames)
                    return continuity.currentSampleFrame
                }) else { return }
                scarecrowOnMain {
                    guard let self, self.acceptsCallbacks(generation) else { return }
                    self.onAdvancingFrames?(sampleFrame)
                }
            },
            onAnalysisInputDropped: { [weak self, generationGuard = generationGuard] in
                guard generationGuard.isCurrent(generation) else { return }
                scarecrowOnMain {
                    guard let self, self.acceptsCallbacks(generation), self.isRecording else { return }
                    self.onCaptureIssue?(.transcriptionUnavailable(
                        message: "Live transcription fell behind. Audio recording continues."))
                }
            },
            markAnalysisInputDropped: { [continuity, generationGuard = generationGuard] in
                generationGuard.performIfCurrent(generation) {
                    continuity.markAnalysisInputDropped()
                }
            })
        self.worker = worker
        // AsyncStream invokes its builder synchronously. Assigning on the
        // worker queue completes before `start` arms the immediate drain
        // timer, so the first WAV frame is also sent to analyzer input.
        let stream = AsyncStream<AnalyzerInput>(bufferingPolicy: .bufferingNewest(200)) { continuation in
            worker.setAnalysisInput(continuation)
        }
        worker.start(writer: writer)
        return stream
    }

    private func beginSpeechAnalysis(input stream: AsyncStream<AnalyzerInput>, generation: UUID) {
        analyzerInputIsAvailable = false
        publishModelState(.checking, generation: generation)
        let transcriber = SpeechTranscriber(locale: .current, preset: .timeIndexedProgressiveTranscription)
        self.transcriber = transcriber
        analysisTask = Task { @MainActor [weak self, transcriber] in
            guard let self else { return }
            let modules: [any SpeechModule] = [transcriber]
            let inventoryStatus = await AssetInventory.status(forModules: modules)
            guard self.acceptsCallbacks(generation), self.isRecording, !Task.isCancelled else { return }
            switch inventoryStatus {
            case .installed:
                break
            case .supported, .downloading:
                do {
                    if let request = try await AssetInventory.assetInstallationRequest(supporting: modules) {
                        self.reportInstallProgress(request.progress, generation: generation)
                        defer { self.stopInstallProgress(generation: generation) }
                        try await request.downloadAndInstall()
                    }
                } catch {
                    self.publishModelState(.unavailable(message: error.localizedDescription), generation: generation)
                    return
                }
            case .unsupported:
                self.publishModelState(.unavailable(message: "On-device transcription is unavailable for this locale."), generation: generation); return
            @unknown default:
                self.publishModelState(.unavailable(message: "On-device transcription status is unknown."), generation: generation); return
            }
            guard self.isRecording, !Task.isCancelled else { return }
            let analyzer = self.makeAnalyzer(modules: modules)
            do {
                try await analyzer.prepareToAnalyze(in: AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 16_000, channels: 1, interleaved: false))
                guard self.acceptsCallbacks(generation), self.isRecording, !Task.isCancelled else { return }
                self.analyzerInputIsAvailable = true
                self.publishModelState(.ready, generation: generation)
                self.resultTask = Task { [weak self, transcriber] in
                    do {
                        for try await result in transcriber.results {
                            guard let self, self.acceptsCallbacks(generation) else { return }
                            self.accept(result, generation: generation)
                        }
                    } catch {
                        self?.fail("Transcription stopped: \(error.localizedDescription)", issue: .transcription,
                                   generation: generation)
                    }
                }
                try await analyzer.start(inputSequence: stream)
            } catch {
                guard self.acceptsCallbacks(generation) else { return }
                self.analyzerInputIsAvailable = false
                self.fail("Transcription could not start: \(error.localizedDescription)", issue: .transcription,
                          generation: generation)
            }
        }
    }

    @discardableResult
    func makeAnalyzer(modules: [any SpeechModule]) -> any ScarecrowSpeechAnalyzing {
        if activeCaptureGeneration == nil {
            activeCaptureGeneration = generationGuard.begin()
        }
        let analyzer = analyzerFactory(modules)
        self.analyzer = analyzer
        return analyzer
    }

    private func reportInstallProgress(_ progress: Progress, generation: UUID) {
        guard acceptsCallbacks(generation) else { return }
        publishModelState(.downloading(fraction: progress.fractionCompleted), generation: generation)
        installProgressTask?.cancel()
        installProgressTask = Task { @MainActor [weak self] in
            while !progress.isFinished && !Task.isCancelled {
                guard let self, self.acceptsCallbacks(generation) else { return }
                self.publishModelState(.downloading(fraction: progress.fractionCompleted), generation: generation)
                try? await Task.sleep(for: .milliseconds(250))
            }
            guard let self, self.acceptsCallbacks(generation) else { return }
            self.stopInstallProgress(generation: generation)
        }
    }

    /// Ends progress polling once the install returns, fails, or capture closes.
    private func stopInstallProgress(generation: UUID? = nil) {
        if let generation, activeCaptureGeneration != generation { return }
        installProgressTask?.cancel()
        installProgressTask = nil
    }

    private func accept(_ result: SpeechTranscriber.Result, generation: UUID) {
        guard acceptsCallbacks(generation), continuityTracker.analysisInputIsReliable else { return }
        let range = result.range
        let transcript = ScarecrowSpeechTranscript(
            text: String(result.text.characters),
            startSeconds: CMTimeGetSeconds(range.start),
            endSeconds: CMTimeGetSeconds(range.end),
            isFinal: result.isFinal)
        let snapshot = transcriptStore.apply(transcript)
        scarecrowOnMain { [weak self] in
            guard let self, self.acceptsCallbacks(generation) else { return }
            self.transcripts = snapshot
            self.onTranscripts?(snapshot)
        }
    }

    private func publishModelState(_ state: ScarecrowSpeechModelState, generation: UUID) {
        guard acceptsCallbacks(generation) else { return }
        scarecrowOnMain { [weak self] in
            guard let self, self.acceptsCallbacks(generation) else { return }
            self.onModelState?(state)
            if case let .unavailable(message) = state, self.isRecording {
                self.onCaptureIssue?(.transcriptionUnavailable(message: message))
            }
        }
    }

    private func observeAudioSessionChanges() {
        guard let generation = activeCaptureGeneration else { return }
        let center = NotificationCenter.default
        observers = [
            center.addObserver(forName: AVAudioSession.interruptionNotification, object: nil, queue: .main) { [weak self, generation] notification in
                let raw = notification.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt
                Task { @MainActor [weak self] in
                    guard let self, let raw, self.acceptsCallbacks(generation) else { return }
                    guard let interruption = AVAudioSession.InterruptionType(rawValue: raw) else { return }
                    switch interruption {
                    case .began:
                        let didInterrupt = self.audioSessionEvents.interruptionBegan {
                            self.pauseInput()
                        }
                        if didInterrupt {
                            self.publishTransition(self.continuityTracker.markInterruptionBegan())
                            self.onCaptureIssue?(.captureInterrupted)
                        }
                    case .ended:
                        let resumed = self.audioSessionEvents.interruptionEnded(
                            restartInput: { try self.reconfigureInput() },
                            reportCaptureFailure: { error in
                                self.stopInput()
                                self.fail("Microphone interruption recovery failed: \(error.localizedDescription)",
                                          issue: .resumeRequired, generation: generation)
                            }
                        )
                        if resumed { self.finishPendingInterruption() }
                    @unknown default:
                        break
                    }
                }
            },
            center.addObserver(forName: AVAudioSession.routeChangeNotification, object: nil, queue: .main) { [weak self, generation] notification in
                let oldInputTypes = (notification.userInfo?[AVAudioSessionRouteChangePreviousRouteKey]
                    as? AVAudioSessionRouteDescription)?.inputs.map { $0.portType.rawValue } ?? []
                let routeEventAt = Date()
                Task { @MainActor [weak self, generation, oldInputTypes, routeEventAt] in
                    guard let self, self.acceptsCallbacks(generation) else { return }
                    let details = ScarecrowAudioRouteDetails.inputChange(
                        from: oldInputTypes, to: self.audioSession.currentInputPortTypes)
                    if self.audioSessionEvents.routeChangedWhilePaused(record: {
                        let record = self.continuityTracker.recordPausedRouteChange(
                            details: details, at: routeEventAt)
                        self.publishTransition(record)
                    }) {
                        return
                    }
                    guard self.captureState == .recording else { return }
                    self.stopInput()
                    self.worker?.drainPendingFramesForReconfiguration()
                    self.publishTransition(self.continuityTracker.markRouteChangeBegan(
                        details: details, at: routeEventAt))
                    let resumed = self.audioSessionEvents.routeChanged(
                        reconfigureInput: {
                            try self.reconfigureInput()
                        },
                        reportCaptureFailure: { error in
                            self.stopInput()
                            self.fail("Microphone route recovery failed: \(error.localizedDescription)",
                                      issue: .resumeRequired, generation: generation)
                        }
                    )
                    if resumed, let record = self.continuityTracker.markRouteChangeEnded(details: details) {
                        self.publishTransition(record)
                    }
                }
            }
        ]
    }

    private func removeObservers() { observers.forEach(NotificationCenter.default.removeObserver); observers.removeAll() }

    private func finishPendingInterruption(details: String? = nil) {
        guard let record = continuityTracker.markInterruptionEnded(details: details) else { return }
        publishTransition(record)
        captureState = .recording
        onCaptureIssue?(.captureResumed)
    }

    private func finishPendingRouteChange(details: String? = nil) {
        guard let record = continuityTracker.markRouteChangeEnded(details: details) else { return }
        publishTransition(record)
    }

    private func publishTransition(_ record: ScarecrowCaptureTransitionRecord) {
        do {
            try transitionJournal.append(record)
            onCaptureTransition?(record)
        } catch {
            onCaptureIssue?(.transitionJournalFailed(message: "A capture gap could not be saved: \(error.localizedDescription)"))
        }
    }

    private enum FailureKind { case capture, transcription, resumeRequired }

    private func fail(_ message: String, issue kind: FailureKind = .capture, generation: UUID) {
        guard acceptsCallbacks(generation) else { return }
        scarecrowOnMain { [weak self] in
            guard let self, self.acceptsCallbacks(generation) else { return }
            if self.isRecording {
                switch kind {
                case .capture:
                    self.onCaptureIssue?(.captureFailed(message: message))
                case .transcription:
                    self.onCaptureIssue?(.transcriptionUnavailable(message: message))
                case .resumeRequired:
                    self.onCaptureIssue?(.resumeRequired(message: message))
                }
            }
            self.captureState = .failed(message: message)
        }
    }

    private func acceptsCallbacks(_ generation: UUID) -> Bool {
        activeCaptureGeneration == generation && generationGuard.isCurrent(generation)
    }

    private func invalidateCaptureGeneration(_ generation: UUID) {
        generationGuard.invalidate(generation)
        if activeCaptureGeneration == generation { activeCaptureGeneration = nil }
    }
}
