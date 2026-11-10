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
final class SlowAnalyzerFinalizingRecorder: ScarecrowiOSAudioRecording {
    private(set) var isRecording = false
    private var url: URL?
    let closeStarted = XCTestExpectation(description: "speech finalization started")
    private var finalization: CheckedContinuation<Void, Never>?

    func start() throws { isRecording = true }

    func stop() {
        isRecording = false
    }

    func close() async -> ScarecrowSpeechCloseOutcome {
        closeStarted.fulfill()
        await withCheckedContinuation { finalization = $0 }
        isRecording = false
        if let url {
            try? Data([82, 73, 70, 70, 1, 2, 3, 4]).write(to: url, options: .atomic)
        }
        return .complete
    }

    func configure(url: URL) { self.url = url }

    func releaseFinalization() {
        finalization?.resume()
        finalization = nil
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
