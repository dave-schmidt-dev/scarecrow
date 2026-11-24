import Foundation

/// A contiguous portion of a capture, expressed in the WAV's 16 kHz timeline.
public struct ScarecrowSpeechAudioRange: Equatable, Sendable {
    public let startSeconds: Double
    public let endSeconds: Double

    public init(startSeconds: Double, endSeconds: Double) {
        self.startSeconds = startSeconds
        self.endSeconds = endSeconds
    }
}

/// States which part of a durable WAV was delivered to speech analysis.
///
/// A transcript may be incomplete for several reasons. This keeps an
/// unavailable analyzer from being mistaken for a transcript of the whole WAV.
public struct ScarecrowSpeechAudioCoverage: Equatable, Sendable {
    public let coveredAudioRange: ScarecrowSpeechAudioRange?
    public let uncoveredAudioRange: ScarecrowSpeechAudioRange?

    public init(
        coveredAudioRange: ScarecrowSpeechAudioRange?,
        uncoveredAudioRange: ScarecrowSpeechAudioRange?
    ) {
        self.coveredAudioRange = coveredAudioRange
        self.uncoveredAudioRange = uncoveredAudioRange
    }

    public static func analyzerUnavailable(
        capturedAudioRange: ScarecrowSpeechAudioRange
    ) -> ScarecrowSpeechAudioCoverage {
        .init(coveredAudioRange: nil, uncoveredAudioRange: capturedAudioRange)
    }

    static func analyzerInputCovers(
        _ capturedAudioRange: ScarecrowSpeechAudioRange
    ) -> ScarecrowSpeechAudioCoverage {
        .init(coveredAudioRange: capturedAudioRange, uncoveredAudioRange: nil)
    }
}

/// The separately observable boundaries crossed while closing a capture.
///
/// Audio and speech finish independently: a durable WAV does not mean that
/// the final Speech result has arrived. Callers that package a transcript must
/// wait for this outcome rather than treating microphone shutdown as complete.
public struct ScarecrowSpeechCloseOutcome: Equatable, Sendable {
    public enum MicrophoneAcknowledgement: Equatable, Sendable {
        case stopped
        case unavailable
    }

    public enum AudioAcknowledgement: Equatable, Sendable {
        case durablyClosed
        case failed(reason: String)
        case zeroSamples
        case unavailable
    }

    public enum SpeechAcknowledgement: Equatable, Sendable {
        case finalized
        case incomplete(reason: String)
    }

    public let microphone: MicrophoneAcknowledgement
    public let audio: AudioAcknowledgement
    public let speech: SpeechAcknowledgement
    /// The final snapshot, when the recorder can supply one synchronously with
    /// the speech acknowledgement. Legacy recorders leave this as `nil`.
    public let transcripts: [ScarecrowSpeechTranscript]?
    /// The durable WAV span delivered to speech analysis, if this recorder can
    /// determine it. An unavailable analyzer explicitly leaves that span
    /// uncovered instead of making a partial transcript look complete.
    public let audioCoverage: ScarecrowSpeechAudioCoverage?
    /// The durable WAV duration present before a recovered capture resumed.
    /// This is measured at the audio-worker boundary, not inferred from
    /// transcript timing, which remains unavailable for that prefix.
    public let preResumeCaptureOffsetSeconds: Double?
    /// Exact 16 kHz mono WAV frames closed by this recorder.
    public let capturedSampleFrameCount: Int64?

    public init(
        microphone: MicrophoneAcknowledgement,
        audio: AudioAcknowledgement,
        speech: SpeechAcknowledgement,
        transcripts: [ScarecrowSpeechTranscript]? = nil,
        audioCoverage: ScarecrowSpeechAudioCoverage? = nil,
        preResumeCaptureOffsetSeconds: Double? = nil,
        capturedSampleFrameCount: Int64? = nil
    ) {
        self.microphone = microphone
        self.audio = audio
        self.speech = speech
        self.transcripts = transcripts
        self.audioCoverage = audioCoverage
        self.preResumeCaptureOffsetSeconds = preResumeCaptureOffsetSeconds
        self.capturedSampleFrameCount = capturedSampleFrameCount
    }

    public var isAudioProvenClosed: Bool {
        microphone == .stopped && audio == .durablyClosed
    }

    public static let unavailable = ScarecrowSpeechCloseOutcome(
        microphone: .unavailable, audio: .unavailable,
        speech: .incomplete(reason: "Capture close acknowledgement is unavailable."))

    public static let complete = ScarecrowSpeechCloseOutcome(
        microphone: .stopped,
        audio: .durablyClosed,
        speech: .finalized
    )
}

