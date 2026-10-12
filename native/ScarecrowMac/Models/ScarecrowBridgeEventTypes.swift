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
    public let id: String
    public let kind: String
    public let prompt: String
    public let options: [String]
    public let summary: String?
    public let tasks: [String]?
    public let suggestion: ScarecrowBridgeDecisionSuggestion?
    public let prefill: String?

    public init(
        id: String,
        kind: String,
        prompt: String,
        options: [String],
        summary: String? = nil,
        tasks: [String]? = nil,
        suggestion: ScarecrowBridgeDecisionSuggestion? = nil,
        prefill: String? = nil
    ) {
        self.id = id
        self.kind = kind
        self.prompt = prompt
        self.options = options
        self.summary = summary
        self.tasks = tasks
        self.suggestion = suggestion
        self.prefill = prefill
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
    public let transcriptFormat: ScarecrowTranscriptFormat?
    public let recoveryKind: String?
    public let recoveryCount: Int?
    /// Known typed warning codes a command reply carried (`warnings` in its payload).
    public let responseWarnings: [String]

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
        responseWarnings: [String] = []
    ) {
        self.liveUpdate = liveUpdate
        self.liveSpeakers = liveSpeakers
        self.liveSummary = liveSummary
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
