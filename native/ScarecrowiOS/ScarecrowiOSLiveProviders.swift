import AVFoundation
import Foundation

@MainActor
public final class LiveScarecrowiOSAccountProvider: ScarecrowiOSAccountProviding {
    public init() {}

    public func accountState() async -> ScarecrowiOSAccountState {
        // Live capture and nearby delivery have no iCloud account prerequisite.
        .available
    }
}

@MainActor
public final class LiveScarecrowiOSMicrophoneProvider: ScarecrowiOSMicrophoneProviding {
    public init() {}

    public func currentState() -> ScarecrowiOSMicrophoneState {
        AVAudioApplication.shared.recordPermission == .granted ? .authorized :
            AVAudioApplication.shared.recordPermission == .denied ? .denied : .unknown
    }

    public func requestAccess() async -> ScarecrowiOSMicrophoneState {
        let granted = await withCheckedContinuation { continuation in
            AVAudioApplication.requestRecordPermission { allowed in
                continuation.resume(returning: allowed)
            }
        }
        return granted ? .authorized : .denied
    }
}

@MainActor
public final class LiveScarecrowiOSAudioRecorder: ScarecrowiOSLiveAudioRecording {
    private let speechEngine: ScarecrowSpeechEngine

    public var onTranscripts: (@Sendable ([ScarecrowSpeechTranscript]) -> Void)? {
        get { speechEngine.onTranscripts }
        set { speechEngine.onTranscripts = newValue }
    }

    public var onPeak: (@Sendable (Double) -> Void)? {
        get { speechEngine.onPeak }
        set { speechEngine.onPeak = newValue }
    }

    public var onCaptureIssue: (@Sendable (ScarecrowSpeechCaptureIssue) -> Void)? {
        get { speechEngine.onCaptureIssue }
        set { speechEngine.onCaptureIssue = newValue }
    }

    public var onCaptureTransition: (@Sendable (ScarecrowCaptureTransitionRecord) -> Void)? {
        get { speechEngine.onCaptureTransition }
        set { speechEngine.onCaptureTransition = newValue }
    }

    public var onModelState: (@Sendable (ScarecrowSpeechModelState) -> Void)? {
        get { speechEngine.onModelState }
        set { speechEngine.onModelState = newValue }
    }

    public var onAdvancingFrames: (@Sendable (Int64) -> Void)? {
        get { speechEngine.onAdvancingFrames }
        set { speechEngine.onAdvancingFrames = newValue }
    }

    public var currentAudioSampleFrame: Int64 { speechEngine.currentAudioSampleFrame }

    public var lastAudioProgressAt: Date? { speechEngine.lastAudioProgressAt }

    public func markBackgroundCaptureStalled(since date: Date) {
        speechEngine.markBackgroundCaptureStalled(since: date)
    }

    public init(url: URL) throws {
        speechEngine = ScarecrowSpeechEngine(url: url)
    }

    public var isRecording: Bool { speechEngine.isRecording }

    public func start() throws { try speechEngine.start() }

    public func pause() { speechEngine.pause() }

    public func resume() throws { try speechEngine.resume() }

    public func stop() { speechEngine.stop() }

    public func close() async -> ScarecrowSpeechCloseOutcome { await speechEngine.close() }
}

@MainActor
public final class LiveScarecrowiOSAudioRecorderProvider: ScarecrowiOSAudioRecorderProviding {
    public init() {}

    public func makeRecorder(at url: URL) throws -> any ScarecrowiOSAudioRecording {
        return try LiveScarecrowiOSAudioRecorder(url: url)
    }
}
