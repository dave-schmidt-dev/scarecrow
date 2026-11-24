import AVFoundation
import CryptoKit
import Foundation
import ScarecrowShared
import Speech
@testable import ScarecrowiOS
import XCTest

@MainActor
final class FakeSpeechAudioSession: ScarecrowAudioSession {
    var sampleRate = 48_000.0
    var inputNumberOfChannels = 1
    var ioBufferDuration = 0.02
    var currentInputPortTypes = ["BuiltInMic"]
    private(set) var activationCount = 0
    private(set) var deactivationCount = 0

    func activateForRecording() throws { activationCount += 1 }
    func deactivate() throws { deactivationCount += 1 }
}

enum FakeSpeechAnalyzerError: LocalizedError {
    case forcedFinalization

    var errorDescription: String? { "Forced analyzer finalization failure." }
}

enum FakeAudioSessionReconfigurationError: LocalizedError {
    case forced

    var errorDescription: String? { "Forced audio-session reconfiguration failure." }
}

@MainActor
final class FakeSpeechAnalyzer: ScarecrowSpeechAnalyzing {
    private let finalizationError: Error?
    private(set) var finalizationCount = 0

    init(finalizationError: Error? = nil) {
        self.finalizationError = finalizationError
    }

    func prepareToAnalyze(in format: AVAudioFormat?) async throws {}
    func start(inputSequence: AsyncStream<AnalyzerInput>) async throws {}

    func finalizeAndFinishThroughEndOfInput() async throws {
        finalizationCount += 1
        if let finalizationError { throw finalizationError }
    }
}

@MainActor
final class HeldSpeechAnalyzer: ScarecrowSpeechAnalyzing {
    let finalizationStarted = XCTestExpectation(description: "speech finalization started")
    let lateFinalizationFinished = XCTestExpectation(description: "late speech finalization finished")
    private var finalization: CheckedContinuation<Void, Error>?
    private(set) var wasReleased = false

    func prepareToAnalyze(in format: AVAudioFormat?) async throws {}
    func start(inputSequence: AsyncStream<AnalyzerInput>) async throws {}

    func finalizeAndFinishThroughEndOfInput() async throws {
        finalizationStarted.fulfill()
        try await withCheckedThrowingContinuation { finalization = $0 }
        lateFinalizationFinished.fulfill()
        throw FakeSpeechAnalyzerError.forcedFinalization
    }

    func release() {
        wasReleased = true
        finalization?.resume(returning: ())
        finalization = nil
    }
}

@MainActor
final class SlowAnalyzerFinalizingRecorder: ScarecrowiOSAudioRecording {
    private(set) var isRecording = false
    private(set) var didReturnClose = false
    private(set) var closeOutcome: ScarecrowSpeechCloseOutcome?
    private(set) var url: URL?
    private(set) var engine: ScarecrowSpeechEngine?
    private(set) var analyzer: HeldSpeechAnalyzer?
    let capturedSampleFrameCount: Int64 = 3_200
    let closeReturned = XCTestExpectation(description: "bounded close returned")

    func start() throws { isRecording = true }

    func stop() {
        isRecording = false
    }

    func close() async -> ScarecrowSpeechCloseOutcome {
        isRecording = false
        guard let url, let engine else { return .unavailable }
        do {
            let writer = ScarecrowWAVWriter(url: url)
            try writer.open()
            var silence = [Int16](repeating: 0, count: Int(capturedSampleFrameCount))
            try silence.withUnsafeBufferPointer { try writer.append($0) }
            try writer.closeDurably()
        } catch {
            return .init(microphone: .stopped, audio: .failed(reason: error.localizedDescription),
                         speech: .incomplete(reason: "WAV fixture failed to close."))
        }
        let outcome = await engine.close(
            capturedAudioRange: .init(startSeconds: 0, endSeconds: Double(capturedSampleFrameCount) / 16_000),
            capturedSampleFrameCount: capturedSampleFrameCount)
        closeOutcome = outcome
        didReturnClose = true
        closeReturned.fulfill()
        return outcome
    }

    func configure(url: URL) {
        self.url = url
        let analyzer = HeldSpeechAnalyzer()
        self.analyzer = analyzer
        let engine = ScarecrowSpeechEngine(
            url: url,
            audioSession: FakeSpeechAudioSession(),
            analyzerFactory: { _ in analyzer },
            speechFinalizationTimeoutNanoseconds: 30_000_000)
        _ = engine.makeAnalyzer(modules: [])
        self.engine = engine
    }

    func releaseFinalization() {
        analyzer?.release()
    }
}

@MainActor
final class FailingClosedAudioAnalyzer: ScarecrowClosedAudioAnalyzing {
    func analyze(
        _ file: AVAudioFile,
        onFinalTranscript: @escaping @MainActor (ScarecrowSpeechTranscript) throws -> Void
    ) async throws -> Double {
        throw ScarecrowTranscriptCatchUpError.speechAssetsUnavailable
    }
}

@MainActor
struct CloseTestRecorderFactory: ScarecrowiOSAudioRecorderProviding {
    let recorder: SlowAnalyzerFinalizingRecorder

    func makeRecorder(at url: URL) throws -> any ScarecrowiOSAudioRecording {
        recorder.configure(url: url)
        return recorder
    }
}

@MainActor
struct CloseTestAccount: ScarecrowiOSAccountProviding {
    func accountState() async -> ScarecrowiOSAccountState { .available }
}

@MainActor
struct CloseTestMicrophone: ScarecrowiOSMicrophoneProviding {
    func currentState() -> ScarecrowiOSMicrophoneState { .authorized }
    func requestAccess() async -> ScarecrowiOSMicrophoneState { .authorized }
}

@MainActor
final class CloseAwareUploader: @unchecked Sendable, ScarecrowiOSUploadProviding {
    private(set) var didCommitRecording = false

    func upload(
        sessionID: String,
        createdAt: Date,
        audioURL: URL,
        manifestURL: URL,
        byteCount: Int64,
        audioSHA256: String,
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws -> ScarecrowUploadResult {
        let data = try Data(contentsOf: audioURL)
        let digest = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
        return .init(
            sessionID: sessionID,
            manifestDigest: digest,
            chunkRecordName: "chunk-\(sessionID)",
            manifestRecordName: "manifest-\(sessionID)"
        )
    }

    func commitRecordingToLibrary(
        sessionID: String,
        createdAt: Date,
        audioURL: URL,
        displayTitle: String?,
        details: String?
    ) async throws {
        XCTAssertFalse((try Data(contentsOf: audioURL)).isEmpty)
        didCommitRecording = true
    }
}

/// Collects worker sink calls across queues without adding main-actor state to
/// the audio path under test.
final class ScarecrowWorkerProbe: @unchecked Sendable {
    private let lock = NSLock()
    private var peakValue: Double = 0
    private var mainQueueSeen = false
    private var failureMessage: String?

    func recordPeak(_ value: Double, onMain: Bool) {
        lock.withLock {
            peakValue = max(peakValue, value)
            mainQueueSeen = mainQueueSeen || onMain
        }
    }

    func recordFailure(_ message: String) { lock.withLock { failureMessage = message } }

    var peak: Double { lock.withLock { peakValue } }
    var sawMainQueue: Bool { lock.withLock { mainQueueSeen } }
    var failure: String? { lock.withLock { failureMessage } }
}

final class ScarecrowAnalyzerInputProbe: @unchecked Sendable {
    private let lock = NSLock()
    private var receivedFrameCount = 0

    func record(frameCount: Int) { lock.withLock { receivedFrameCount = frameCount } }

    var frameCount: Int { lock.withLock { receivedFrameCount } }
}
