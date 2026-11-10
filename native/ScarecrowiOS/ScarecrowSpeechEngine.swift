@preconcurrency import AVFoundation
import CoreMedia
import Foundation
import os
import ScarecrowShared
import Speech

@MainActor
private final class ScarecrowSystemAudioSession: ScarecrowAudioSession {
    private let session = AVAudioSession.sharedInstance()

    var sampleRate: Double { session.sampleRate }
    var inputNumberOfChannels: Int { session.inputNumberOfChannels }
    var ioBufferDuration: TimeInterval { session.ioBufferDuration }
    var currentInputPortTypes: [String] {
        session.currentRoute.inputs.map(\.portType.rawValue)
    }

    func activateForRecording() throws {
        try session.setCategory(.record, mode: .measurement, options: [])
        try? session.setPreferredIOBufferDuration(0.02)
        try session.setActive(true)
    }

    func deactivate() throws {
        try session.setActive(false, options: .notifyOthersOnDeactivation)
    }
}

@MainActor
private final class ScarecrowSystemSpeechAnalyzer: ScarecrowSpeechAnalyzing {
    private let analyzer: SpeechAnalyzer

    init(modules: [any SpeechModule]) {
        analyzer = SpeechAnalyzer(modules: modules)
    }

    func prepareToAnalyze(in format: AVAudioFormat?) async throws {
        try await analyzer.prepareToAnalyze(in: format)
    }

    func start(inputSequence: AsyncStream<AnalyzerInput>) async throws {
        try await analyzer.start(inputSequence: inputSequence)
    }

    func finalizeAndFinishThroughEndOfInput() async throws {
        try await analyzer.finalizeAndFinishThroughEndOfInput()
    }
}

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

    private let outputURL: URL
    private let incompleteURL: URL
    private let resumesExistingCapture: Bool
    private let audioSession: any ScarecrowAudioSession
    private let analyzerFactory: ScarecrowSpeechAnalyzerFactory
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
        self.resumesExistingCapture = resumesExistingCapture
        audioSession = ScarecrowSystemAudioSession()
        analyzerFactory = { ScarecrowSystemSpeechAnalyzer(modules: $0) }
        super.init()
    }

    init(
        url: URL,
        resumesExistingCapture: Bool = false,
        audioSession: any ScarecrowAudioSession,
        analyzerFactory: @escaping ScarecrowSpeechAnalyzerFactory
    ) {
        outputURL = url
        incompleteURL = url.appendingPathExtension("incomplete")
        self.resumesExistingCapture = resumesExistingCapture
        self.audioSession = audioSession
        self.analyzerFactory = analyzerFactory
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
        try Data("capture in progress\n".utf8).write(to: incompleteURL, options: .atomic)
        let newWriter = ScarecrowWAVWriter(url: outputURL)
        do {
            try newWriter.open(resuming: resumesExistingCapture)
            try configureSession()
            try installInputTap()
            let analysisInput = startWorker(writer: newWriter)
            observeAudioSessionChanges()
            beginSpeechAnalysis(input: analysisInput)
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
        guard isRecording, lifecycle.pause() else { return }
        pauseInput()
    }

    public func resume() throws {
        do {
            guard try lifecycle.resume(restartingInput: { try reconfigureInput() }) else { return }
        } catch {
            stopInput()
            throw error
        }
        captureState = .recording
    }

    /// Closes the microphone and WAV, then waits for Speech to emit its final
    /// result before reporting that the capture is ready to package.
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
                preResumeCaptureOffsetSeconds: closedCapture.preResumeCaptureOffsetSeconds)
        }
        closeTask = task
        return await task.value
    }

    /// Completes the speech half of close after the microphone and durable WAV
    /// have independently acknowledged shutdown.
    func close(
        capturedAudioRange: ScarecrowSpeechAudioRange,
        preResumeCaptureOffsetSeconds: Double? = nil
    ) async -> ScarecrowSpeechCloseOutcome {
        let speechAcknowledgement: ScarecrowSpeechCloseOutcome.SpeechAcknowledgement
        if let analyzer {
            do {
                try await analyzer.finalizeAndFinishThroughEndOfInput()
                await resultTask?.value
                speechAcknowledgement = .finalized
            } catch {
                speechAcknowledgement = .incomplete(reason: error.localizedDescription)
            }
        } else {
            speechAcknowledgement = .incomplete(reason: "Speech analysis was not ready before recording stopped.")
        }
        finishClose(speechAcknowledgement)
        return .init(
            microphone: .stopped,
            audio: .durablyClosed,
            speech: speechAcknowledgement,
            transcripts: transcriptStore.snapshot,
            audioCoverage: analyzerInputIsAvailable
                ? .analyzerInputCovers(capturedAudioRange)
                : .analyzerUnavailable(capturedAudioRange: capturedAudioRange),
            preResumeCaptureOffsetSeconds: preResumeCaptureOffsetSeconds ?? capturedAudioRange.startSeconds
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
        worker = nil
        deactivateAudioSession()
        let range = capturedAudioRange ?? .init(startSeconds: 0, endSeconds: 0)
        return .init(
            audio: audio,
            range: range,
            preResumeCaptureOffsetSeconds: preResumeCaptureOffsetSeconds ?? range.startSeconds)
    }

    func deactivateAudioSession() {
        try? audioSession.deactivate()
    }

    private func finishClose(_ speechAcknowledgement: ScarecrowSpeechCloseOutcome.SpeechAcknowledgement) {
        stopInstallProgress()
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
        let format = input.outputFormat(forBus: 0)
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
        captureState = .paused
    }

    private func reconfigureInput() throws {
        try configureSession()
        try installInputTap()
    }

    /// Every result the worker produces re-enters the main actor through
    /// `scarecrowOnMain`; the engine never runs on the audio queue itself.
    private func startWorker(writer: ScarecrowWAVWriter) -> AsyncStream<AnalyzerInput> {
        let worker = ScarecrowAudioWorker(
            handoff: handoff,
            counters: tapCounters,
            onPeak: { [weak self] value in
                scarecrowOnMain { self?.heldPeak = value; self?.onPeak?(value) }
            },
            onFailure: { [weak self] message in
                ScarecrowLog.shared.error(ScarecrowLogCategory.audio, "worker failure: \(message)")
                scarecrowOnMain {
                    guard let self else { return }
                    // While recording this is news; after Stop the close
                    // outcome already carries it.
                    if self.isRecording { self.onCaptureIssue?(.captureFailed(message: message)) }
                    self.captureState = .failed(message: message)
                }
            },
            onDroppedBuffers: { [weak self] count in
                scarecrowOnMain {
                    guard let self, self.isRecording else { return }
                    self.onCaptureIssue?(.audioDropped(count: count))
                }
            })
        self.worker = worker
        // AsyncStream invokes its builder synchronously. Assigning on the
        // worker queue completes before `start` arms the immediate drain
        // timer, so the first WAV frame is also sent to analyzer input.
        let stream = AsyncStream<AnalyzerInput> { continuation in
            worker.setAnalysisInput(continuation)
        }
        worker.start(writer: writer)
        return stream
    }

    private func beginSpeechAnalysis(input stream: AsyncStream<AnalyzerInput>) {
        analyzerInputIsAvailable = false
        onModelState?(.checking)
        let transcriber = SpeechTranscriber(locale: .current, preset: .timeIndexedProgressiveTranscription)
        self.transcriber = transcriber
        analysisTask = Task { @MainActor [weak self, transcriber] in
            guard let self else { return }
            let modules: [any SpeechModule] = [transcriber]
            switch await AssetInventory.status(forModules: modules) {
            case .installed:
                break
            case .supported, .downloading:
                do {
                    if let request = try await AssetInventory.assetInstallationRequest(supporting: modules) {
                        self.reportInstallProgress(request.progress)
                        defer { self.stopInstallProgress() }
                        try await request.downloadAndInstall()
                    }
                } catch { self.publishModelState(.unavailable(message: error.localizedDescription)); return }
            case .unsupported:
                self.publishModelState(.unavailable(message: "On-device transcription is unavailable for this locale.")); return
            @unknown default:
                self.publishModelState(.unavailable(message: "On-device transcription status is unknown.")); return
            }
            guard self.isRecording, !Task.isCancelled else { return }
            let analyzer = self.makeAnalyzer(modules: modules)
            do {
                try await analyzer.prepareToAnalyze(in: AVAudioFormat(commonFormat: .pcmFormatInt16, sampleRate: 16_000, channels: 1, interleaved: false))
                self.analyzerInputIsAvailable = true
                self.publishModelState(.ready)
                self.resultTask = Task { [weak self, transcriber] in
                    do {
                        for try await result in transcriber.results { self?.accept(result) }
                    } catch {
                        self?.fail("Transcription stopped: \(error.localizedDescription)", issue: .transcription)
                    }
                }
                try await analyzer.start(inputSequence: stream)
            } catch {
                self.analyzerInputIsAvailable = false
                self.fail("Transcription could not start: \(error.localizedDescription)", issue: .transcription)
            }
        }
    }

    @discardableResult
    func makeAnalyzer(modules: [any SpeechModule]) -> any ScarecrowSpeechAnalyzing {
        let analyzer = analyzerFactory(modules)
        self.analyzer = analyzer
        return analyzer
    }

    private func reportInstallProgress(_ progress: Progress) {
        onModelState?(.downloading(fraction: progress.fractionCompleted))
        installProgressTask?.cancel()
        installProgressTask = Task { [weak self] in
            while !progress.isFinished && !Task.isCancelled {
                guard let self else { return }
                self.publishModelState(.downloading(fraction: progress.fractionCompleted))
                try? await Task.sleep(for: .milliseconds(250))
            }
        }
    }

    /// Ends progress polling once the install returns, fails, or capture closes.
    private func stopInstallProgress() {
        installProgressTask?.cancel()
        installProgressTask = nil
    }

    private func accept(_ result: SpeechTranscriber.Result) {
        let range = result.range
        let transcript = ScarecrowSpeechTranscript(
            text: String(result.text.characters),
            startSeconds: CMTimeGetSeconds(range.start),
            endSeconds: CMTimeGetSeconds(range.end),
            isFinal: result.isFinal)
        let snapshot = transcriptStore.apply(transcript)
        scarecrowOnMain { [weak self] in
            self?.transcripts = snapshot
            self?.onTranscripts?(snapshot)
        }
    }

    private func publishModelState(_ state: ScarecrowSpeechModelState) {
        scarecrowOnMain { [weak self] in
            guard let self else { return }
            self.onModelState?(state)
            if case let .unavailable(message) = state, self.isRecording {
                self.onCaptureIssue?(.transcriptionUnavailable(message: message))
            }
        }
    }

    private func observeAudioSessionChanges() {
        let center = NotificationCenter.default
        observers = [
            center.addObserver(forName: AVAudioSession.interruptionNotification, object: nil, queue: .main) { [weak self] notification in
                let raw = notification.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt
                Task { @MainActor [weak self] in
                    guard let self, let raw else { return }
                    guard let interruption = AVAudioSession.InterruptionType(rawValue: raw) else { return }
                    switch interruption {
                    case .began:
                        self.audioSessionEvents.interruptionBegan {
                            self.pauseInput()
                        }
                    case .ended:
                        self.audioSessionEvents.interruptionEnded(
                            restartInput: { try self.reconfigureInput() },
                            reportCaptureFailure: { error in
                                self.fail("Microphone interruption recovery failed: \(error.localizedDescription)")
                            }
                        )
                    @unknown default:
                        break
                    }
                }
            },
            center.addObserver(forName: AVAudioSession.routeChangeNotification, object: nil, queue: .main) { [weak self] _ in
                Task { @MainActor [weak self] in
                    guard let self else { return }
                    self.audioSessionEvents.routeChanged(
                        reconfigureInput: {
                            self.stopInput()
                            try self.reconfigureInput()
                        },
                        reportCaptureFailure: { error in
                            self.fail("Microphone route recovery failed: \(error.localizedDescription)")
                        }
                    )
                }
            }
        ]
    }

    private func removeObservers() { observers.forEach(NotificationCenter.default.removeObserver); observers.removeAll() }

    private enum FailureKind { case capture, transcription }

    private func fail(_ message: String, issue kind: FailureKind = .capture) {
        scarecrowOnMain { [weak self] in
            guard let self else { return }
            if self.isRecording {
                self.onCaptureIssue?(kind == .capture
                    ? .captureFailed(message: message)
                    : .transcriptionUnavailable(message: message))
            }
            self.captureState = .failed(message: message)
        }
    }
}
