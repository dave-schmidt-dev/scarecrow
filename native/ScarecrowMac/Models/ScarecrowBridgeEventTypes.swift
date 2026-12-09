import Foundation

// Bridge event, decision, annotation and response value types, split out of
// ScarecrowBridgeWireTypes.swift to keep that file under the size ceiling.

public struct ScarecrowBridgeDecisionSuggestion: Equatable, Sendable {
    public let name: String
    public let confidence: String
    public let score: Double

    public init(name: String, confidence: String, score: Double) {
        self.name = name
        self.confidence = confidence
        self.score = score
    }

    public var displayLabel: String {
        let conf = confidence.prefix(1).uppercased() + confidence.dropFirst()
        return String(format: "%@ %@ (%.2f)", conf, name, score)
    }
}

public struct ScarecrowBridgeDecisionRequest: Equatable, Sendable, Identifiable {
    /// The review context's `notice` after a correction that could not be applied.
    public static let correctionFailedNotice = "correction_failed"

    public let id: String
    public let kind: String
    public let prompt: String
    public let options: [String]
    public let summary: String?
    public let tasks: [ScarecrowReviewTask]?
    public let substitutions: [ScarecrowReviewSubstitution]
    public let notice: String?
    public let suggestion: ScarecrowBridgeDecisionSuggestion?
    public let prefill: String?
    public let speakerEvidence: ScarecrowSpeakerDecisionEvidence?

    public init(
        id: String,
        kind: String,
        prompt: String,
        options: [String],
        summary: String? = nil,
        tasks: [ScarecrowReviewTask]? = nil,
        substitutions: [ScarecrowReviewSubstitution] = [],
        notice: String? = nil,
        suggestion: ScarecrowBridgeDecisionSuggestion? = nil,
        prefill: String? = nil,
        speakerEvidence: ScarecrowSpeakerDecisionEvidence? = nil
    ) {
        self.id = id
        self.kind = kind
        self.prompt = prompt
        self.options = options
        self.summary = summary
        self.tasks = tasks
        self.substitutions = substitutions
        self.notice = notice
        self.suggestion = suggestion
        self.prefill = prefill
        self.speakerEvidence = speakerEvidence
    }

    /// The one after-Stop review of the summary and its tasks.
    public var isReview: Bool { kind.caseInsensitiveCompare("summary") == .orderedSame }

    /// A re-ask after the previous correction could not be applied.
    public var hasFailedCorrection: Bool { notice == Self.correctionFailedNotice }

    /// Explicit recording names carried by the existing decision options field.
    public var speakerNameChoices: [String] {
        guard kind.caseInsensitiveCompare("speaker") == .orderedSame else { return [] }
        var seen = Set<String>()
        return options.compactMap { option in
            let name = option.split(whereSeparator: \.isWhitespace).joined(separator: " ")
            let key = ScarecrowParticipantRows.identity(name)
            guard !key.isEmpty, key != "skip", seen.insert(key).inserted else { return nil }
            return name
        }
    }
}

public struct ScarecrowBridgeInputDevice: Equatable, Sendable, Identifiable {
    public let id: Int
    public let name: String

    public init(id: Int, name: String) {
        self.id = id
        self.name = name
    }
}

/// One durable annotation as the recorder projects it.
public struct ScarecrowBridgeAnnotation: Equatable, Sendable {
    public let id: String
    public let command: String
    public let text: String
    public let elapsed: Double
    public let source: String

    public init(id: String, command: String, text: String, elapsed: Double, source: String) {
        self.id = id
        self.command = command
        self.text = text
        self.elapsed = elapsed
        self.source = source
    }
}

public struct ScarecrowLegacyRecoveryNotice: Equatable, Sendable {
    public let count: Int
    public let message: String

    public init(count: Int, message: String) {
        self.count = count
        self.message = message
    }
}

/// One Process step from a `processing_step` event. The wire shape is documented in
/// `scarecrow/processing_steps.py`; `detail` and `error` are content-free by contract.
public struct ScarecrowProcessingStep: Equatable, Sendable, Identifiable {
    public enum Step: String, CaseIterable, Sendable {
        case admission, diarize
        case speakerReview = "speaker_review"
        case generate, review, publish, compress
    }

    public enum State: String, CaseIterable, Sendable {
        case pending, running, waiting, done, failed, skipped
    }

    public let step: Step
    public let state: State
    public let index: Int
    public let total: Int
    public let detail: String
    public let elapsed: Double
    public let error: String?
    public var id: Step { step }

    public init(step: Step, state: State, index: Int, total: Int,
                detail: String = "", elapsed: Double = 0, error: String? = nil) {
        self.step = step
        self.state = state
        self.index = index
        self.total = total
        self.detail = detail
        self.elapsed = elapsed
        self.error = error
    }

    /// Nil for anything but the documented payload, so a malformed progress frame is
    /// dropped instead of failing the parse, which would tear down the bridge.
    public static func decode(_ payload: [String: Any]) -> ScarecrowProcessingStep? {
        guard let step = (payload["step"] as? String).flatMap(Step.init(rawValue:)),
              let state = (payload["state"] as? String).flatMap(State.init(rawValue:)),
              let index = recordingWireInteger(payload["index"]),
              let total = recordingWireInteger(payload["total"]),
              index >= 1, index <= total,
              let detail = payload["detail"] as? String,
              let elapsed = payload["elapsed_s"] as? NSNumber,
              CFGetTypeID(elapsed) != CFBooleanGetTypeID(),
              elapsed.doubleValue.isFinite, elapsed.doubleValue >= 0 else { return nil }
        let error: String?
        switch payload["error"] {
        case nil, is NSNull: error = nil
        case let text as String: error = String(text.prefix(200))
        default: return nil
        }
        return .init(step: step, state: state, index: index, total: total,
                     detail: String(detail.prefix(200)), elapsed: elapsed.doubleValue, error: error)
    }

    /// `steps` with `update` in place of that step's previous event, in run order.
    public static func merging(_ update: Self, into steps: [Self]) -> [Self] {
        (steps.filter { $0.step != update.step } + [update]).sorted { $0.index < $1.index }
    }
}

public struct ScarecrowBridgeEvent: Equatable, Sendable {
    public let name: String
    public let state: ScarecrowBridgeRuntimeState?
    public let text: String?
    public let source: String?
    public let micLevel: Double?
    public let systemLevel: Double?
    public let elapsed: Double?
    public let decision: ScarecrowBridgeDecisionRequest?
    public let capabilities: Set<String>
    public let inputDevices: [ScarecrowBridgeInputDevice]
    public let activeInputID: Int?
    public let success: Bool?
    public let errorCode: String?
    public let requestID: String?
    public let wordCount: Int?
    public let summarySkipped: Bool?
    public let processingSkipped: Bool?
    public let discarded: Bool?
    /// The finished recording's folder name on `pipeline_finished`; nil when nothing remains.
    public let recordingAddress: String?
    public let reviewTimedOut: Bool?
    public let recallHint: String?
    public let recallPriorSession: String?
    public let annotations: [ScarecrowBridgeAnnotation]?
    public let annotationRevision: Int?
    public let annotationSessionID: String?
    public let responseCommand: String?
    public let timestamp: Date?
    public let sessionStartedAt: Date?
    public let telemetry: [String: Double]?
    public let recallTimedOut: Bool?
    public let captureSnapshot: ScarecrowCaptureSnapshot?
    public let liveUpdate: ScarecrowLiveUpdate?
    public let liveSpeakers: ScarecrowLiveSpeakers?
    public let liveSummary: ScarecrowLiveSummary?
    public let agenda: ScarecrowAgendaState?
    public let transcriptFormat: ScarecrowTranscriptFormat?
    public let recoveryKind: String?
    public let recoveryCount: Int?
    public let processingStep: ScarecrowProcessingStep?
    /// Known typed warning codes a command reply carried (`warnings` in its payload).
    public let responseWarnings: [String]
    /// The recorder's event counter value on an event frame (`sequence`).
    public let sequence: Int?
    /// The latest event sequence read atomically with a response's state (`state_sequence`).
    public let stateSequence: Int?
    /// The feature whose payload failed to decode on a `feature_decode_failed` event.
    public let failedFeature: ScarecrowBridgeFeature?

    /// Warning codes a command reply can carry that the Participants field has copy for.
    public static let knownResponseWarnings: Set<String> = [
        "participants_over_limit", "roster_unavailable",
    ]

    public init(
        name: String,
        state: ScarecrowBridgeRuntimeState?,
        text: String?,
        source: String?,
        micLevel: Double?,
        systemLevel: Double?,
        elapsed: Double?,
        decision: ScarecrowBridgeDecisionRequest?,
        capabilities: Set<String> = [],
        inputDevices: [ScarecrowBridgeInputDevice] = [],
        activeInputID: Int? = nil,
        success: Bool? = nil,
        errorCode: String? = nil,
        requestID: String? = nil,
        wordCount: Int? = nil,
        summarySkipped: Bool? = nil,
        processingSkipped: Bool? = nil,
        discarded: Bool? = nil,
        recordingAddress: String? = nil,
        reviewTimedOut: Bool? = nil,
        recallHint: String? = nil,
        recallPriorSession: String? = nil,
        annotations: [ScarecrowBridgeAnnotation]? = nil,
        annotationRevision: Int? = nil,
        annotationSessionID: String? = nil,
        responseCommand: String? = nil,
        timestamp: Date? = nil,
        sessionStartedAt: Date? = nil,
        telemetry: [String: Double]? = nil,
        recallTimedOut: Bool? = nil,
        captureSnapshot: ScarecrowCaptureSnapshot? = nil,
        liveUpdate: ScarecrowLiveUpdate? = nil,
        liveSpeakers: ScarecrowLiveSpeakers? = nil,
        liveSummary: ScarecrowLiveSummary? = nil,
        transcriptFormat: ScarecrowTranscriptFormat? = nil,
        recoveryKind: String? = nil,
        recoveryCount: Int? = nil,
        processingStep: ScarecrowProcessingStep? = nil,
        responseWarnings: [String] = [],
        agenda: ScarecrowAgendaState? = nil,
        sequence: Int? = nil,
        stateSequence: Int? = nil,
        failedFeature: ScarecrowBridgeFeature? = nil
    ) {
        self.sequence = sequence
        self.stateSequence = stateSequence
        self.failedFeature = failedFeature
        self.liveUpdate = liveUpdate
        self.liveSpeakers = liveSpeakers
        self.liveSummary = liveSummary
        self.agenda = agenda
        self.transcriptFormat = transcriptFormat
        self.name = name
        self.state = state
        self.text = text
        self.source = source
        self.micLevel = micLevel
        self.systemLevel = systemLevel
        self.elapsed = elapsed
        self.decision = decision
        self.capabilities = capabilities
        self.inputDevices = inputDevices
        self.activeInputID = activeInputID
        self.success = success
        self.errorCode = errorCode
        self.requestID = requestID
        self.wordCount = wordCount
        self.summarySkipped = summarySkipped
        self.processingSkipped = processingSkipped
        self.discarded = discarded
        self.recordingAddress = recordingAddress
        self.reviewTimedOut = reviewTimedOut
        self.recallHint = recallHint
        self.recallPriorSession = recallPriorSession
        self.responseCommand = responseCommand
        self.timestamp = timestamp
        self.sessionStartedAt = sessionStartedAt
        self.telemetry = telemetry
        self.recallTimedOut = recallTimedOut
        self.captureSnapshot = captureSnapshot
        self.annotations = annotations
        self.annotationRevision = annotationRevision
        self.annotationSessionID = annotationSessionID
        self.recoveryKind = recoveryKind
        self.recoveryCount = recoveryCount
        self.processingStep = processingStep
        self.responseWarnings = responseWarnings
    }
}

public struct ScarecrowBridgeResponse: Equatable, Sendable {
    public let requestID: String
    public let succeeded: Bool
    public let message: String?
    public let errorCode: String?

    public init(requestID: String, succeeded: Bool, message: String?, errorCode: String?) {
        self.requestID = requestID
        self.succeeded = succeeded
        self.message = message
        self.errorCode = errorCode
    }
}
