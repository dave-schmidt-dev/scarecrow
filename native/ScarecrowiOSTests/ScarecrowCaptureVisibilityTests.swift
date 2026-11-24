import AVFoundation
import Foundation
import ScarecrowShared
import Speech
@testable import ScarecrowiOS
import XCTest

/// Mid-recording failures reach the recording card, and a failed (re)start
/// releases the microphone without discarding recovery evidence.
@MainActor
final class ScarecrowCaptureVisibilityTests: XCTestCase {
    /// XCTest makes one instance per test, so each test gets its own folder.
    private let directory = FileManager.default.temporaryDirectory
        .appendingPathComponent("scarecrow-capture-visibility-\(UUID().uuidString)", isDirectory: true)

    private func makeDirectory() throws {
        let directory = directory
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        addTeardownBlock { try? FileManager.default.removeItem(at: directory) }
    }

    // MARK: Engine start and resume

    func testResumedCaptureStartFailureKeepsMarkerAndReleasesSession() throws {
        try makeDirectory()
        let wav = directory.appendingPathComponent("capture.wav")
        let marker = wav.appendingPathExtension("incomplete")
        let writer = ScarecrowWAVWriter(url: wav)
        try writer.open()
        try writer.closeDurably()
        try Data("capture in progress\n".utf8).write(to: marker)
        let session = FailingActivationSession()
        let engine = ScarecrowSpeechEngine(
            url: wav,
            resumesExistingCapture: true,
            audioSession: session,
            analyzerFactory: { _ in IdleAnalyzer() }
        )

        XCTAssertThrowsError(try engine.start())

        XCTAssertFalse(engine.isRecording)
        XCTAssertTrue(
            FileManager.default.fileExists(atPath: marker.path),
            "A resumed capture's marker is its only recovery evidence."
        )
        XCTAssertTrue(FileManager.default.fileExists(atPath: wav.path))
        XCTAssertEqual(session.deactivationCount, 1, "A failed start must release the audio session.")
    }

    func testNewCaptureStartFailureRemovesItsOwnMarker() throws {
        try makeDirectory()
        let wav = directory.appendingPathComponent("fresh.wav")
        let session = FailingActivationSession()
        let engine = ScarecrowSpeechEngine(
            url: wav,
            audioSession: session,
            analyzerFactory: { _ in IdleAnalyzer() }
        )

        XCTAssertThrowsError(try engine.start())

        XCTAssertFalse(FileManager.default.fileExists(atPath: wav.appendingPathExtension("incomplete").path))
        XCTAssertEqual(session.deactivationCount, 1)
    }

    func testFailedInputRestartLeavesLifecyclePausedForRetry() throws {
        try makeDirectory()
        let lifecycle = ScarecrowSpeechLifecycle()
        lifecycle.begin()
        XCTAssertTrue(lifecycle.pause())

        XCTAssertThrowsError(try lifecycle.resume(restartingInput: { throw RestartError.forced }))
        XCTAssertEqual(lifecycle.state, .paused, "No microphone is attached, so it must not claim .recording.")

        XCTAssertTrue(try lifecycle.resume(restartingInput: {}))
        XCTAssertEqual(lifecycle.state, .recording)
    }

    // MARK: Dropped tap buffers

    func testWorkerReportsGrowingAudioDropsAndIgnoresEmptyBuffers() {
        let counters = ScarecrowTapCounters()
        let reports = DropReports()
        let worker = ScarecrowAudioWorker(
            handoff: ScarecrowPCMBufferHandoff(),
            counters: counters,
            onPeak: { _ in },
            onFailure: { _ in },
            onDroppedBuffers: { reports.append($0) }
        )
        func reject(_ reason: ScarecrowTapRejection) {
            counters.record(rejection: reason, frameCount: 1_024, channelCount: 1, sampleRate: 48_000)
        }

        reject(.emptyBuffer)
        worker.reportDroppedBuffersNow()
        XCTAssertEqual(reports.values, [], "Empty buffers carry no audio and are normal at stream start.")

        reject(.queueFull)
        reject(.framesExceedCapacity)
        worker.reportDroppedBuffersNow()
        worker.reportDroppedBuffersNow()
        XCTAssertEqual(reports.values, [2], "Report once per growth, with the running total.")

        reject(.queueFull)
        worker.reportDroppedBuffersNow()
        XCTAssertEqual(reports.values, [2, 3])
    }

    // MARK: View model notice

    func testCaptureIssuesShowInRecordingCardByRankAndClearOnStop() async throws {
        try makeDirectory()
        let factory = IssueRecorderFactory()
        let model = makeModel(factory: factory)
        await model.refreshPreflight()
        model.startRecording()
        let recorder = try XCTUnwrap(factory.lastRecorder)

        recorder.onCaptureIssue?(.audioDropped(count: 3))
        await drainMainQueue()
        XCTAssertEqual(model.captureNotice?.title, "Some audio was dropped")
        XCTAssertEqual(model.captureState, .recording, "A notice must not hide the recording card or Stop.")

        recorder.onCaptureIssue?(.captureFailed(message: "Microphone stopped"))
        await drainMainQueue()
        XCTAssertEqual(model.captureNotice?.title, "Audio stopped recording")
        XCTAssertEqual(model.captureNotice?.detail, "Microphone stopped. Tap Stop to save what was captured.")

        recorder.onCaptureIssue?(.transcriptionUnavailable(message: "Speech model missing."))
        recorder.onCaptureIssue?(.audioDropped(count: 4))
        await drainMainQueue()
        XCTAssertEqual(model.captureNotice?.title, "Audio stopped recording", "A lesser issue never hides a stopped mic.")

        await model.stopRecordingAndUpload()
        XCTAssertNil(model.captureNotice)
    }

    func testResumeRequiredSupersedesInterruptionButNotHigherPriorityFailures() async throws {
        try makeDirectory()
        let factory = IssueRecorderFactory()
        let model = makeModel(factory: factory)
        await model.refreshPreflight()
        model.startRecording()
        let recorder = try XCTUnwrap(factory.lastRecorder)

        recorder.onCaptureIssue?(.captureInterrupted)
        await drainMainQueue()
        XCTAssertEqual(model.captureNotice?.title, "Recording paused by interruption")

        recorder.onCaptureIssue?(.resumeRequired(message: "The input could not restart"))
        await drainMainQueue()
        XCTAssertEqual(model.captureNotice?.title, "Microphone needs Resume")
        XCTAssertTrue(model.isRecordingPaused)

        recorder.onCaptureIssue?(.captureFailed(message: "The WAV writer stopped"))
        await drainMainQueue()
        recorder.onCaptureIssue?(.resumeRequired(message: "A later retry also failed"))
        await drainMainQueue()
        XCTAssertEqual(model.captureNotice?.title, "Audio stopped recording")

        recorder.onCaptureIssue?(.transitionJournalFailed(message: "A gap could not be saved"))
        await drainMainQueue()
        recorder.onCaptureIssue?(.resumeRequired(message: "A later retry still failed"))
        await drainMainQueue()
        XCTAssertEqual(model.captureNotice?.title, "Capture gap details could not be saved")

        await model.stopRecordingAndUpload()
    }

    func testFailedResumeStaysPausedWithNoticeSoStopCanSave() async throws {
        try makeDirectory()
        let factory = IssueRecorderFactory()
        let model = makeModel(factory: factory)
        await model.refreshPreflight()
        model.startRecording()
        let recorder = try XCTUnwrap(factory.lastRecorder)
        model.pauseRecording()
        recorder.resumeError = RestartError.forced

        model.resumeRecording()

        XCTAssertEqual(model.captureState, .recording)
        XCTAssertTrue(model.isRecordingPaused)
        XCTAssertEqual(model.captureNotice?.title, "Audio stopped recording")
        XCTAssertTrue(model.captureNotice?.detail.hasPrefix("Could not resume recording:") ?? false)

        await model.stopRecordingAndUpload()
        XCTAssertEqual(recorder.stopCount, 1, "Stop must still reach the paused recorder.")
    }

    func testForegroundCheckSurfacesBackgroundAudioThatStoppedAdvancing() async throws {
        try makeDirectory()
        let factory = IssueRecorderFactory()
        var now = Date(timeIntervalSince1970: 100)
        let model = ScarecrowiOSViewModel(
            account: ScarecrowiOSTests.Account(.available),
            microphone: ScarecrowiOSTests.Microphone(.authorized),
            recorderFactory: factory,
            uploader: ScarecrowiOSTests.Uploader(.succeed),
            fileDirectory: directory,
            sessionIDProvider: { "background-capture" },
            dateProvider: { now })
        await model.refreshPreflight()
        model.startRecording()
        let recorder = try XCTUnwrap(factory.lastRecorder)

        model.handleSceneDidEnterBackground()
        recorder.recordAudioProgress(frame: 16_000, at: Date(timeIntervalSince1970: 100.9))
        now = Date(timeIntervalSince1970: 101)
        model.handleSceneBecameActive()
        XCTAssertFalse(model.isRecordingPaused, "Advancing WAV frames prove background capture continued.")
        XCTAssertEqual(model.audioSampleFrameCount, 16_000)

        model.handleSceneDidEnterBackground()
        now = Date(timeIntervalSince1970: 102)
        model.handleSceneBecameActive()
        try await Task.sleep(nanoseconds: 600_000_000)
        await drainMainQueue()

        XCTAssertEqual(recorder.backgroundStallDate, Date(timeIntervalSince1970: 100.9))
        XCTAssertTrue(model.isRecordingPaused)
        XCTAssertEqual(model.captureNotice?.title, "Recording paused by interruption")
        await model.stopRecordingAndUpload()
    }

    func testForegroundCheckFindsStallAfterBriefBackgroundWAVProgress() async throws {
        try makeDirectory()
        let factory = IssueRecorderFactory()
        var now = Date(timeIntervalSince1970: 100)
        let model = ScarecrowiOSViewModel(
            account: ScarecrowiOSTests.Account(.available),
            microphone: ScarecrowiOSTests.Microphone(.authorized),
            recorderFactory: factory,
            uploader: ScarecrowiOSTests.Uploader(.succeed),
            fileDirectory: directory,
            sessionIDProvider: { "background-partial-progress" },
            dateProvider: { now })
        await model.refreshPreflight()
        model.startRecording()
        let recorder = try XCTUnwrap(factory.lastRecorder)

        model.handleSceneDidEnterBackground()
        recorder.recordAudioProgress(frame: 16_000, at: Date(timeIntervalSince1970: 100.25))
        now = Date(timeIntervalSince1970: 102)
        model.handleSceneBecameActive()

        XCTAssertFalse(model.isRecordingPaused, "Foreground confirmation allows a normal tap to catch up.")
        try await Task.sleep(nanoseconds: 600_000_000)
        await drainMainQueue()

        XCTAssertEqual(recorder.backgroundStallDate, Date(timeIntervalSince1970: 100.25))
        XCTAssertTrue(model.isRecordingPaused)
        await model.stopRecordingAndUpload()
    }

    func testForegroundConfirmationCancelsWhenWAVProgressResumes() async throws {
        try makeDirectory()
        let factory = IssueRecorderFactory()
        var now = Date(timeIntervalSince1970: 100)
        let model = ScarecrowiOSViewModel(
            account: ScarecrowiOSTests.Account(.available),
            microphone: ScarecrowiOSTests.Microphone(.authorized),
            recorderFactory: factory,
            uploader: ScarecrowiOSTests.Uploader(.succeed),
            fileDirectory: directory,
            sessionIDProvider: { "background-resumed-progress" },
            dateProvider: { now })
        await model.refreshPreflight()
        model.startRecording()
        let recorder = try XCTUnwrap(factory.lastRecorder)

        model.handleSceneDidEnterBackground()
        recorder.recordAudioProgress(frame: 16_000, at: Date(timeIntervalSince1970: 100.25))
        now = Date(timeIntervalSince1970: 102)
        model.handleSceneBecameActive()
        now = Date(timeIntervalSince1970: 102.1)
        recorder.recordAudioProgress(frame: 32_000, at: now)
        try await Task.sleep(nanoseconds: 600_000_000)
        await drainMainQueue()

        XCTAssertNil(recorder.backgroundStallDate)
        XCTAssertFalse(model.isRecordingPaused)
        await model.stopRecordingAndUpload()
    }

    func testPriorRecorderCallbacksCannotChangeNextCapture() async throws {
        try makeDirectory()
        let factory = IssueRecorderFactory()
        var nextID = 0
        let model = ScarecrowiOSViewModel(
            account: ScarecrowiOSTests.Account(.available),
            microphone: ScarecrowiOSTests.Microphone(.authorized),
            recorderFactory: factory,
            uploader: ScarecrowiOSTests.Uploader(.succeed),
            fileDirectory: directory,
            sessionIDProvider: {
                nextID += 1
                return "generation-\(nextID)"
            })
        await model.refreshPreflight()
        model.startRecording()
        let previousRecorder = try XCTUnwrap(factory.lastRecorder)
        previousRecorder.onPeak?(0.1)
        previousRecorder.recordAudioProgress(frame: 16_000, at: Date())
        previousRecorder.onModelState?(.ready)
        await drainMainQueue()
        XCTAssertEqual(model.audioSampleFrameCount, 16_000)

        await model.stopRecordingAndUpload()
        model.startRecording()
        let nextRecorder = try XCTUnwrap(factory.lastRecorder)
        XCTAssertFalse(previousRecorder === nextRecorder)

        previousRecorder.onPeak?(0.9)
        previousRecorder.recordAudioProgress(frame: 64_000, at: Date())
        previousRecorder.onModelState?(.unavailable(message: "stale model result"))
        await drainMainQueue()

        XCTAssertEqual(model.audioLevelMeter, 0)
        XCTAssertEqual(model.audioSampleFrameCount, 0)
        XCTAssertEqual(model.speechModelState, .checking)
        await model.stopRecordingAndUpload()
    }

    func testBackgroundCheckIgnoresAnIdleOrUserPausedCapture() async throws {
        try makeDirectory()
        let factory = IssueRecorderFactory()
        var now = Date(timeIntervalSince1970: 100)
        let model = ScarecrowiOSViewModel(
            account: ScarecrowiOSTests.Account(.available),
            microphone: ScarecrowiOSTests.Microphone(.authorized),
            recorderFactory: factory,
            uploader: ScarecrowiOSTests.Uploader(.succeed),
            fileDirectory: directory,
            sessionIDProvider: { "paused-background-check" },
            dateProvider: { now })
        await model.refreshPreflight()
        model.handleSceneDidEnterBackground()
        model.handleSceneBecameActive()
        XCTAssertEqual(model.captureState, .idle)
        model.startRecording()
        let recorder = try XCTUnwrap(factory.lastRecorder)
        recorder.recordAudioProgress(frame: 16_000, at: now)
        model.handleSceneDidEnterBackground()
        now = Date(timeIntervalSince1970: 105)
        model.handleSceneBecameActive()
        model.pauseRecording()
        try await Task.sleep(nanoseconds: 600_000_000)
        await drainMainQueue()

        XCTAssertNil(recorder.backgroundStallDate)
        XCTAssertTrue(model.isRecordingPaused)
        await model.stopRecordingAndUpload()
    }

    private func makeModel(factory: IssueRecorderFactory) -> ScarecrowiOSViewModel {
        ScarecrowiOSViewModel(
            account: ScarecrowiOSTests.Account(.available),
            microphone: ScarecrowiOSTests.Microphone(.authorized),
            recorderFactory: factory,
            uploader: ScarecrowiOSTests.Uploader(.succeed),
            fileDirectory: directory,
            sessionIDProvider: { "capture-visibility" },
            dateProvider: { Date(timeIntervalSince1970: 100) }
        )
    }

    /// Issues hop to main asynchronously; one more hop runs after them.
    private func drainMainQueue() async {
        await withCheckedContinuation { continuation in
            DispatchQueue.main.async { continuation.resume() }
        }
    }
}

private enum RestartError: LocalizedError {
    case forced
    var errorDescription: String? { "Forced input restart failure" }
}

private enum ActivationError: LocalizedError {
    case forced
    var errorDescription: String? { "Forced audio-session activation failure." }
}

@MainActor
private final class FailingActivationSession: ScarecrowAudioSession {
    var sampleRate = 48_000.0
    var inputNumberOfChannels = 1
    var ioBufferDuration = 0.02
    var currentInputPortTypes = ["BuiltInMic"]
    private(set) var deactivationCount = 0

    func activateForRecording() throws { throw ActivationError.forced }
    func deactivate() throws { deactivationCount += 1 }
}

@MainActor
private final class IdleAnalyzer: ScarecrowSpeechAnalyzing {
    func prepareToAnalyze(in format: AVAudioFormat?) async throws {}
    func start(inputSequence: AsyncStream<AnalyzerInput>) async throws {}
    func finalizeAndFinishThroughEndOfInput() async throws {}
}

private final class DropReports: @unchecked Sendable {
    private let lock = NSLock()
    private var stored: [Int] = []
    var values: [Int] { lock.withLock { stored } }
    func append(_ value: Int) { lock.withLock { stored.append(value) } }
}

@MainActor
final class IssueRecorder: ScarecrowiOSLiveAudioRecording {
    private(set) var isRecording = false
    private(set) var stopCount = 0
    private let url: URL
    var currentAudioSampleFrame: Int64 = 0
    private(set) var lastAudioProgressAt: Date?
    private(set) var backgroundStallDate: Date?
    var resumeError: Error?
    var onTranscripts: (@Sendable ([ScarecrowSpeechTranscript]) -> Void)?
    var onPeak: (@Sendable (Double) -> Void)?
    var onAdvancingFrames: (@Sendable (Int64) -> Void)?
    var onModelState: (@Sendable (ScarecrowSpeechModelState) -> Void)?
    var onCaptureIssue: (@Sendable (ScarecrowSpeechCaptureIssue) -> Void)?

    init(url: URL) { self.url = url }

    func start() throws { isRecording = true }

    func stop() {
        guard isRecording else { return }
        isRecording = false
        stopCount += 1
        try? Data([82, 73, 70, 70, 1, 2, 3, 4]).write(to: url, options: .atomic)
    }

    func close() async -> ScarecrowSpeechCloseOutcome {
        stop()
        return .complete
    }

    func pause() {}

    func resume() throws {
        if let resumeError { throw resumeError }
    }

    func markBackgroundCaptureStalled(since date: Date) {
        backgroundStallDate = date
        onCaptureIssue?(.captureInterrupted)
    }

    func recordAudioProgress(frame: Int64, at date: Date) {
        currentAudioSampleFrame = frame
        lastAudioProgressAt = date
        onAdvancingFrames?(frame)
    }
}

@MainActor
final class IssueRecorderFactory: ScarecrowiOSAudioRecorderProviding {
    private(set) var lastRecorder: IssueRecorder?

    func makeRecorder(at url: URL) throws -> any ScarecrowiOSAudioRecording {
        let recorder = IssueRecorder(url: url)
        lastRecorder = recorder
        return recorder
    }
}
