import CoreFoundation
import Darwin
import Foundation
import ScarecrowShared

enum ScarecrowPriorContextSeriesValidation {
    static let maxTitleCharacters = 200
    static let maxStartPayloadBytes = 32 * 1024

    static func validAddress(_ value: String) -> Bool {
        let nonPrintableCategories: Set<Unicode.GeneralCategory> = [
            .control, .format, .surrogate, .privateUse, .unassigned,
            .lineSeparator, .paragraphSeparator,
        ]
        return !value.isEmpty
            && value.unicodeScalars.count <= 255
            && !value.hasPrefix(".")
            && !value.contains("/")
            && !value.contains("\\")
            && value.unicodeScalars.allSatisfy { scalar in
                scalar.value == 0x20
                    || (!CharacterSet.whitespacesAndNewlines.contains(scalar)
                        && !nonPrintableCategories.contains(scalar.properties.generalCategory))
            }
    }
}

public enum ScarecrowBridgeConnectionState: Equatable, Sendable {
    case disconnected
    case connecting
    case connected
    case restarting(attempt: Int, maximum: Int)
    case degraded(ScarecrowBridgeDiagnostic)
}

public enum ScarecrowBridgeStartupPhase: String, Equatable, Sendable {
    case launcherValidation = "launcher-validation"
    case childLaunch = "child-launch"
    case socketReadiness = "socket-readiness"
    case acknowledgement = "acknowledgement"
    case connected
    case heartbeat
    case disconnect
    case restartExhausted = "restart-exhausted"
}

public enum ScarecrowBridgeFailureKind: String, Equatable, Sendable {
    case launcherUnavailable = "launcher-unavailable"
    case childLaunchFailed = "child-launch-failed"
    case childExitedBeforeBind = "child-exited-before-bind"
    case socketRefused = "socket-refused"
    case socketReadinessTimeout = "socket-readiness-timeout"
    case acknowledgementMissing = "acknowledgement-missing"
    case acknowledgementTimeout = "acknowledgement-timeout"
    case acknowledgementInvalid = "acknowledgement-invalid"
    case staleEndpoint = "stale-endpoint"
    case childExitedBeforeAcknowledgement = "child-exited-before-acknowledgement"
    case peerDisconnected = "peer-disconnected"
    case heartbeatTimeout = "heartbeat-timeout"
    case restartExhausted = "restart-exhausted"
    /// The failure is not classified; keep the safe generic retry guidance.
    case unknown
}

/// The complete allowlist for bridge lifecycle evidence. No child output,
/// environment value, path, prompt, or exception text can enter this value.
public struct ScarecrowBridgeDiagnostic: Equatable, Sendable {
    public let phase: ScarecrowBridgeStartupPhase
    public let errorKind: ScarecrowBridgeFailureKind
    public let exitStatus: Int32?
    public let elapsedMilliseconds: Int

    public init(
        phase: ScarecrowBridgeStartupPhase,
        errorKind: ScarecrowBridgeFailureKind,
        exitStatus: Int32? = nil,
        elapsedMilliseconds: Int
    ) {
        self.phase = phase
        self.errorKind = errorKind
        self.exitStatus = exitStatus
        self.elapsedMilliseconds = max(0, elapsedMilliseconds)
    }

    public var presentation: String {
        var fields = [
            "phase=\(phase.rawValue)",
            "error=\(errorKind.rawValue)",
        ]
        if let exitStatus { fields.append("exit=\(exitStatus)") }
        fields.append("elapsed_ms=\(elapsedMilliseconds)")
        return fields.joined(separator: " ")
    }
}

public enum ScarecrowBridgeRuntimeState: String, Sendable {
    case idle, recording, paused, processing, stopped, discarded, error
}

public enum ScarecrowBridgeClientError: Error, Equatable, LocalizedError, Sendable {
    case unavailable(String)
    case invalidFrame
    case commandFailed(String, code: String? = nil)
    case unsupportedDocuments
    case lifecycle(ScarecrowBridgeDiagnostic)
    /// The recorder did not answer a command in time. Only the bridge's waiter was abandoned; the
    /// recorder may still be running the operation.
    case responseTimeout

    public var errorDescription: String? {
        switch self {
        case .unavailable(let message): return message
        case .invalidFrame: return "The local recorder sent an invalid message."
        case .commandFailed(let message, _): return message
        case .unsupportedDocuments: return "This recorder does not support recording documents."
        case .lifecycle(let diagnostic): return diagnostic.presentation
        case .responseTimeout: return "Recorder response timed out."
        }
    }
}

public enum ScarecrowBridgeConfiguration {
    public static func socketPath(
        environment: [String: String] = ProcessInfo.processInfo.environment,
        applicationSupport: URL? = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first
    ) -> String {
        if let configured = environment["SCARECROW_BRIDGE_SOCKET"], !configured.isEmpty { return configured }
        return (applicationSupport ?? FileManager.default.temporaryDirectory)
            .appendingPathComponent("Scarecrow/Runtime/native-bridge.sock").path
    }

    public static func launcherCommand(
        environment: [String: String] = ProcessInfo.processInfo.environment,
        infoLauncher: String? = Bundle.main.object(forInfoDictionaryKey: "ScarecrowBridgeLauncher") as? String
    ) -> [String] {
        if let override = environment["SCARECROW_NATIVE_BRIDGE_LAUNCHER"], !override.isEmpty { return [override] }
        if let stamped = infoLauncher, !stamped.isEmpty { return [stamped] }
        return []
    }

    public static func environment(
        byInjectingRecordingsDirectory recordingsDirectory: URL,
        into environment: [String: String]
    ) -> [String: String] {
        var result = environment
        result["SCARECROW_DEFAULT_RECORDINGS_DIR"] = recordingsDirectory.standardizedFileURL.path
        return result
    }
}

public protocol ScarecrowBridgeCancellable: Sendable {
    func cancel()
}

public struct ScarecrowBridgeAnyCancellable: ScarecrowBridgeCancellable, @unchecked Sendable {
    private let onCancel: @Sendable () -> Void
    public init(_ onCancel: @escaping @Sendable () -> Void) {
        self.onCancel = onCancel
    }
    public func cancel() {
        onCancel()
    }
}

/// Test seam and presentation-facing contract for the local recorder bridge.
@MainActor
public protocol ScarecrowBridgeServing: AnyObject {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)? { get set }
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)? { get set }
    func connect() async
    func disconnect()
    func reconfigure(recordingsDirectory: URL) async
    func send(command: String, payload: [String: String]) async throws
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws
    func stopWithoutSummary() async throws
    func speakerRecall() async throws
    func subscribeDocumentEvents(_ handler: @escaping @Sendable (ScarecrowRecordingDocumentResponse) -> Void) -> ScarecrowBridgeCancellable
    func sendDocumentCommand(name: String, payload: [String: Any], requestID: String) async throws -> ScarecrowRecordingDocumentResponse
    func sendDocumentCommand(name: String, payload: [String: Any], requestID: String, timeout: TimeInterval) async throws -> ScarecrowRecordingDocumentResponse
    func subscribeEnrichmentEvents(_ handler: @escaping @MainActor (ScarecrowEnrichmentTransportEvent) -> Void) -> ScarecrowBridgeCancellable
}

public extension ScarecrowBridgeServing {
    func subscribeEnrichmentEvents(_ handler: @escaping @MainActor (ScarecrowEnrichmentTransportEvent) -> Void) -> ScarecrowBridgeCancellable { ScarecrowBridgeAnyCancellable {} }

    func stopWithoutSummary() async throws {
        try await send(command: "stop_without_summary", payload: [:])
    }

    func speakerRecall() async throws {
        try await send(command: "speaker_recall", payload: [:])
    }

    /// Answers the after-Stop review: the typed answer becomes the decision's JSON `value`.
    func sendReviewDecision(_ request: ScarecrowBridgeDecisionRequest, answer: ScarecrowReviewAnswer) async throws {
        try await sendDecision(request, value: answer.wireValue, accepted: true, note: nil)
    }

    func subscribeDocumentEvents(_ handler: @escaping @Sendable (ScarecrowRecordingDocumentResponse) -> Void) -> ScarecrowBridgeCancellable {
        return ScarecrowBridgeAnyCancellable {}
    }

    func sendDocumentCommand(name: String, payload: [String: Any], requestID: String = UUID().uuidString) async throws -> ScarecrowRecordingDocumentResponse {
        throw ScarecrowBridgeClientError.unsupportedDocuments
    }

    func sendDocumentCommand(name: String, payload: [String: Any], requestID: String, timeout: TimeInterval) async throws -> ScarecrowRecordingDocumentResponse {
        try await sendDocumentCommand(name: name, payload: payload, requestID: requestID)
    }
}

public enum ScarecrowBridgeFrameParser {
    public static let protocolName = "scarecrow.native.bridge"
    public static let version = 1
    public static let priorContextCapability = "prior_context_v1"
    public static let priorContextChainCapability = "prior_context_chain_v1"
    public static let agendaCapability = "agenda_v1"
    public static let recordingAttachmentsCapability = "recording_attachments_v1"

    public static let documentCommands: Set<String> = [
        "recording_enrichment", "recording_document", "recording_export",
        "recording_report_templates", "recording_report_submit",
        "recording_report_status", "recording_report_cancel",
        "archive_job_admit", "archive_job_start", "archive_job_status", "archive_job_cancel",
        "import_audio_begin", "import_audio_status", "import_audio_cancel", "import_audio_resume",
        "phone_import_admit", "phone_import_status", "phone_import_hold", "phone_import_resume",
        "phone_import_reconcile",
        "recording_trash_prepare", "recording_trash_status", "recording_trash_move",
        "recording_trash_result", "recording_trash_reconcile",
        "recording_read", "recording_agenda", "recording_attachments",
        "recording_edit",
        "recording_undo",
        "recording_search",
     "recording_voice_read", "recording_voice_assign", "recording_voice_preview", "recording_voice_bulk_assign",
        "recording_snapshot", "recording_summary_select",
        "phone_result_snapshot",
        "recording_summary_admit", "recording_summary_regenerate",
        "recording_summary_list", "recording_summary_read",
        "voice_clip_open", "voice_clip_page", "voice_clip_cancel",
        "voice_inference_submit", "voice_inference_status", "voice_inference_cancel",
        "voice_inference_stop", "recording_voice_reference", "live_speaker_op", "prior_context",
        "live_summary_snapshot", "agenda_set", "agenda_snapshot"
    ]

    /// Opts this client in to `live_speakers_delta` frames (`ScarecrowLiveSpeakerDeltaChain`).
    static let liveSpeakerDeltasCapability = "live_speaker_deltas_v1"

    public static func hello(ownerToken: String? = nil) throws -> Data {
        var frame: [String: Any] = ["protocol": protocolName, "type": "hello", "versions": [version], "recording_document_versions": [1, 2, 3, 4],
                                    "capabilities": [liveSpeakerDeltasCapability]]
        if let ownerToken { frame["owner_token"] = ownerToken }
        return try encode(frame)
    }

    public static func heartbeat(requestID: String = UUID().uuidString) throws -> Data {
        try encode(["protocol": protocolName, "version": version, "type": "heartbeat", "request_id": requestID])
    }

    public static func validatesHelloAcknowledgement(_ data: Data, ownerToken: String? = nil) -> Bool {
        guard let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return false }
        guard object["capabilities"] == nil || object["capabilities"] is [String] else { return false }
        if object["recording_document_version"] != nil || object["recording_document_epoch"] != nil {
            guard let documentVersion = recordingWireInteger(object["recording_document_version"]), [1, 2, 3, 4].contains(documentVersion),
                  let epoch = object["recording_document_epoch"] as? String, epoch.count == 32,
                  epoch.allSatisfy({ "0123456789abcdef".contains($0) }) else { return false }
        }
        let ownerMatches = ownerToken == nil || object["owner_token"] as? String == ownerToken
        return ownerMatches
            && object["protocol"] as? String == protocolName
            && recordingWireInteger(object["version"]) == version
            && object["type"] as? String == "hello_ack"
    }

    public static func documentNegotiation(from data: Data) -> (version: Int, epoch: String)? {
        guard validatesHelloAcknowledgement(data),
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return nil }
        if object["recording_document_version"] == nil { return (2, "") }
        guard let version = recordingWireInteger(object["recording_document_version"]),
              [1, 2, 3, 4].contains(version),
              let epoch = object["recording_document_epoch"] as? String,
              epoch.count == 32, epoch.allSatisfy({ "0123456789abcdef".contains($0) }) else { return nil }
        return (version, epoch)
    }

    public static func capabilities(fromHelloAcknowledgement data: Data) -> Set<String> {
        guard validatesHelloAcknowledgement(data),
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return [] }
        return Set(object["capabilities"] as? [String] ?? [])
    }

    public static func pongRequestID(from data: Data) throws -> String? {
        guard let object = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        guard object["type"] as? String == "pong" else { return nil }
        return object["request_id"] as? String
    }

    public static func command(_ name: String, payload: [String: String], requestID: String) throws -> Data {
        var typedPayload = Dictionary(uniqueKeysWithValues: payload.map { ($0.key, $0.value as Any) })
        if let muted = payload["muted"] { typedPayload["muted"] = muted == "true" }
        if let deviceID = payload["device_id"], let value = Int(deviceID) { typedPayload["device_id"] = value }
        if name == "start", let encodedMicDefaults = payload["mic_speaker_defaults"] {
            guard let data = encodedMicDefaults.data(using: .utf8),
                  let names = try? JSONDecoder().decode([String].self, from: data) else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            typedPayload["mic_speaker_defaults"] = names
        }
        if name == "start", let automaticReport = payload["automatic_report"] {
            guard automaticReport == "true" || automaticReport == "false" else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            typedPayload["automatic_report"] = automaticReport == "true"
        }
        if name == "start", let encodedSeries = payload["prior_context_series"] {
            typedPayload["prior_context_series"] = try seriesStartPayload(encodedSeries)
        }
        if name == "capture_snapshot" {
            typedPayload = try ScarecrowCaptureWire.snapshotPayload(payload)
        }
        if name == "capture_preferences_update" {
            typedPayload = try ScarecrowCaptureWire.updatePayload(payload)
        }
        return try encode([
            "protocol": protocolName,
            "version": version,
            "type": "command",
            "command": name,
            "request_id": requestID,
            "payload": typedPayload,
        ])
    }

    private static func seriesStartPayload(_ encoded: String) throws -> [String: Any] {
        let memberKeys: Set<String> = [
            "recording_key", "address_hint", "date_hint", "title", "verified",
        ]
        guard encoded.utf8.count <= ScarecrowPriorContextSeriesValidation.maxStartPayloadBytes,
              let data = encoded.data(using: .utf8),
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              Set(object.keys) == ["series_id", "registry_revision", "start_token", "members"],
              let seriesID = object["series_id"] as? String,
              seriesID.range(of: #"^[0-9a-f]{32}$"#, options: .regularExpression) != nil,
              seriesRevision(object["registry_revision"]) != nil,
              let token = object["start_token"] as? String,
              token.range(of: #"^[0-9a-f]{32}$"#, options: .regularExpression) != nil,
              let members = object["members"] as? [[String: Any]], members.count <= 3 else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        var seen = Set<String>()
        for member in members {
            guard Set(member.keys) == memberKeys,
                  let key = member["recording_key"] as? String,
                  key.range(of: #"^rk:[0-9a-f]{64}$"#, options: .regularExpression) != nil,
                  seen.insert(key).inserted,
                  let address = member["address_hint"] as? String,
                  ScarecrowPriorContextSeriesValidation.validAddress(address),
                  let date = member["date_hint"] as? String,
                  date.unicodeScalars.count <= 40,
                  let title = member["title"] as? String,
                  title.unicodeScalars.count
                    <= ScarecrowPriorContextSeriesValidation.maxTitleCharacters,
                  let verified = member["verified"] as? NSNumber,
                  CFGetTypeID(verified) == CFBooleanGetTypeID() else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
        }
        return object
    }

    private static func seriesRevision(_ value: Any?) -> Int? {
        guard let number = value as? NSNumber,
              CFGetTypeID(number) != CFBooleanGetTypeID(),
              number.doubleValue.isFinite,
              number.doubleValue.rounded() == number.doubleValue,
              number.doubleValue >= 0,
              number.doubleValue < 9_007_199_254_740_992 else { return nil }
        return number.intValue
    }

    public static func documentCommand(_ name: String, payload: [String: Any], requestID: String,
                                       negotiation: (version: Int, epoch: String)? = nil) throws -> Data {
        let hasParticipantMetadata = payload["participant_metadata"] != nil || payload["op"] as? String == "participant_metadata"
            || payload["participant_metadata_context"] as? Bool == true
        let hasSpeakerSplit = payload["speaker_split"] != nil
        if hasParticipantMetadata && (negotiation?.version ?? 0) < 3 {
            throw ScarecrowBridgeClientError.unsupportedDocuments
        }
        if hasSpeakerSplit && (negotiation?.version ?? 0) < 4 {
            throw ScarecrowBridgeClientError.unsupportedDocuments
        }
        var object: [String: Any] = ["protocol": protocolName, "version": version, "type": "command",
                                      "command": name, "request_id": requestID, "payload": payload]
        if let negotiation, negotiation.version >= 3,
           (name.hasPrefix("recording_") || hasParticipantMetadata || hasSpeakerSplit) {
            object["recording_document_epoch"] = negotiation.epoch
        }
        return try encode(object)
    }

    public static func decision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String? = nil) throws -> Data {
        var payload: [String: Any] = [
            "protocol": protocolName,
            "version": version,
            "type": "decision",
            "request_id": request.id,
            "kind": request.kind,
            "value": value,
            "accepted": accepted,
        ]
        if let note, !note.isEmpty { payload["note"] = note }
        return try encode(payload)
    }

    public static func isDocumentReply(_ object: [String: Any]) -> Bool {
        guard object["type"] as? String == "response" else { return false }
        if let cmd = object["command"] as? String, documentCommands.contains(cmd) {
            return true
        }
        return false
    }

    public static func parseDocumentResponse(_ data: Data) throws -> ScarecrowRecordingDocumentResponse? {
        guard data.count <= 256 * 1024 else { throw ScarecrowBridgeClientError.invalidFrame }
        guard let object = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        guard object["type"] as? String == "response" else { return nil }
        guard object["protocol"] as? String == protocolName,
              recordingWireInteger(object["version"]) == version else { throw ScarecrowBridgeClientError.invalidFrame }
        guard let requestID = object["request_id"] as? String,
              let ok = object["ok"] as? Bool else {
            return nil
        }
        guard let state = object["state"] as? String,
              ScarecrowBridgeRuntimeState(rawValue: state) != nil else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        let command = object["command"] as? String ?? ""
        let payloadDict = object["payload"] as? [String: Any] ?? [:]
        let payloadData = (try? JSONSerialization.data(withJSONObject: payloadDict)) ?? Data()
        return ScarecrowRecordingDocumentResponse(
            requestID: requestID,
            command: command,
            ok: ok,
            state: state,
            payloadData: payloadData,
            errorCode: object["error_code"] as? String,
            error: object["error"] as? String
        )
    }

    public static func parse(_ data: Data) throws -> ScarecrowBridgeEvent? {
        guard data.count <= 256 * 1024 else { throw ScarecrowBridgeClientError.invalidFrame }
        guard let object = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        if object["type"] as? String == "error" {
            throw ScarecrowBridgeClientError.commandFailed(object["error"] as? String ?? "Bridge error")
        }
        if object["type"] as? String == "response" {
            let responseCommand = object["command"] as? String
            // Dedicated document replies are routed outside Capture onEvent.
            if let responseCommand, documentCommands.contains(responseCommand) {
                return nil
            }
            let captureSnapshot = try ScarecrowCaptureWire.snapshot(from: object)
            let payload = object["payload"] as? [String: Any] ?? [:]
            let devicePayload = payload["devices"] as? [[String: Any]]
            let devices = (devicePayload ?? []).compactMap { item -> ScarecrowBridgeInputDevice? in
                guard let id = (item["id"] as? NSNumber)?.intValue,
                      let name = item["name"] as? String else { return nil }
                return .init(id: id, name: name)
            }
            let activeInputID = ScarecrowCaptureWire.snapshotCommands.contains(responseCommand ?? "")
                ? captureSnapshot?.activeDeviceID
                : (payload["active_device_id"] as? NSNumber)?.intValue
            let isRecall = payload.keys.contains("hint") || payload.keys.contains("prior_session")
            let annotationPayload = payload["annotations"] as? [[String: Any]]
            let annotations = annotationPayload.map { items in
                items.compactMap { item -> ScarecrowBridgeAnnotation? in
                    guard let id = item["annotation_id"] as? String,
                          let command = item["command"] as? String else { return nil }
                    return .init(
                        id: id,
                        command: command,
                        text: item["text"] as? String ?? "",
                        elapsed: (item["elapsed"] as? NSNumber)?.doubleValue ?? 0,
                        source: item["source"] as? String ?? "")
                }
            }
            let recallHint = payload["hint"] as? String
            let recallPriorSession = payload["prior_session"] as? String
            let ok = object["ok"] as? Bool
            let eventName: String
            if let responseCommand, let named = responseEventName(for: responseCommand, ok: ok) {
                eventName = named
            } else if devicePayload != nil {
                eventName = "input_devices"
            } else if annotationPayload != nil {
                eventName = "annotation_snapshot"
            } else if isRecall {
                eventName = "speaker_recall"
            } else if ok == false {
                eventName = "command_error"
            } else {
                eventName = "command_response"
            }
            return .init(
                name: eventName,
                state: (object["state"] as? String).flatMap(ScarecrowBridgeRuntimeState.init(rawValue:)),
                text: object["error"] as? String,
                source: nil, micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
                inputDevices: devices, activeInputID: activeInputID, success: ok,
                errorCode: object["error_code"] as? String,
                requestID: object["request_id"] as? String,
                recallHint: recallHint,
                recallPriorSession: recallPriorSession,
                annotations: annotations,
                annotationRevision: (payload["revision"] as? NSNumber)?.intValue,
                annotationSessionID: payload["session_id"] as? String,
                responseCommand: responseCommand,
                timestamp: date(object["timestamp"]),
                sessionStartedAt: date(payload["started_at"]),
                telemetry: telemetry(payload["telemetry"]),
                recallTimedOut: payload["timed_out"] as? Bool,
                captureSnapshot: captureSnapshot,
                responseWarnings: knownWarnings(in: payload),
                stateSequence: recordingWireInteger(object["state_sequence"]))
        }
        guard object["type"] as? String == "event", let name = object["event"] as? String else { return nil }
        let payload = object["payload"] as? [String: Any] ?? [:]
        let state = (object["state"] as? String).flatMap(ScarecrowBridgeRuntimeState.init(rawValue:))
        let decision: ScarecrowBridgeDecisionRequest?
        if name == "decision_request", let id = payload["request_id"] as? String, let kind = payload["kind"] as? String {
            let context = payload["context"] as? [String: Any]
            let suggestion: ScarecrowBridgeDecisionSuggestion?
            if let suggDict = context?["suggestion"] as? [String: Any],
               let suggName = suggDict["name"] as? String,
               let confidence = suggDict["confidence"] as? String,
               let score = (suggDict["score"] as? NSNumber)?.doubleValue {
                suggestion = .init(name: suggName, confidence: confidence, score: score)
            } else {
                suggestion = nil
            }
            let prefill = context?["prefill"] as? String
            decision = .init(
                id: id,
                kind: kind,
                prompt: payload["prompt"] as? String ?? "Review this decision",
                options: payload["options"] as? [String] ?? [],
                summary: context?["summary"] as? String,
                tasks: ScarecrowReviewTask.decodeList(context?["tasks"]),
                substitutions: ScarecrowReviewSubstitution.decodeList(context?["substitutions"]),
                notice: context?["notice"] as? String,
                suggestion: suggestion,
                prefill: prefill,
                speakerEvidence: kind.caseInsensitiveCompare("speaker") == .orderedSame
                    ? ScarecrowSpeakerDecisionEvidence.decode(context) : nil)
        } else {
            decision = nil
        }
        let wordCount = (payload["word_count"] as? NSNumber)?.intValue
        let summarySkipped = payload["summary_skipped"] as? Bool
        let processingSkipped = payload["processing_skipped"] as? Bool
        let discarded = payload["discarded"] as? Bool
        let features = ScarecrowBridgeFeaturePayloads(name: name, payload: payload)
        let recoveryKind = payload["recovery_kind"] as? String
        let recoveryCount = recoveryKind == "legacy"
            ? recordingWireInteger(payload["recovery_count"]).flatMap { $0 > 0 ? $0 : nil }
            : nil
        return .init(
            name: features.failed == nil ? name : "feature_decode_failed",
            state: state,
            text: payload["text"] as? String ?? payload["message"] as? String,
            source: payload["source"] as? String,
            micLevel: number(payload["mic"]),
            systemLevel: number(payload["system"]),
            elapsed: number(payload["elapsed"]),
            decision: decision,
            success: payload["success"] as? Bool,
            errorCode: payload["code"] as? String,
            wordCount: wordCount,
            summarySkipped: summarySkipped,
            processingSkipped: processingSkipped,
            discarded: discarded,
            recordingAddress: payload["recording_address"] as? String,
            reviewTimedOut: payload["review_timed_out"] as? Bool,
            annotationSessionID: payload["session_id"] as? String,
            timestamp: date(object["timestamp"]),
            sessionStartedAt: date(payload["started_at"]),
            liveUpdate: features.liveUpdate,
            liveSpeakers: features.liveSpeakers,
            liveSummary: features.liveSummary,
            transcriptFormat: features.transcriptFormat,
            recoveryKind: recoveryKind,
            recoveryCount: recoveryCount,
            processingStep: name == "processing_step" ? ScarecrowProcessingStep.decode(payload) : nil,
            agenda: name == "agenda" ? ScarecrowAgendaState.decode(payload) : nil,
            sequence: recordingWireInteger(object["sequence"]),
            failedFeature: features.failed)
    }

    /// The typed warning codes in a reply payload that this client has copy for, sorted.
    private static func knownWarnings(in payload: [String: Any]) -> [String] {
        let codes = (payload["warnings"] as? [Any])?.compactMap { $0 as? String } ?? []
        return Array(Set(codes).intersection(ScarecrowBridgeEvent.knownResponseWarnings)).sorted()
    }

    private static func responseEventName(for command: String, ok: Bool?) -> String? {
        switch command {
        case "input_devices": return "input_devices"
        case "annotations": return "annotation_snapshot"
        case "speaker_recall": return "speaker_recall"
        default: return ok == false ? "command_error" : "command_response"
        }
    }

    private static func date(_ value: Any?) -> Date? {
        guard let seconds = (value as? NSNumber)?.doubleValue, seconds > 0 else { return nil }
        return Date(timeIntervalSince1970: seconds)
    }

    private static func telemetry(_ value: Any?) -> [String: Double]? {
        guard let raw = value as? [String: Any] else { return nil }
        var counters: [String: Double] = [:]
        for (key, item) in raw {
            if let number = item as? NSNumber { counters[key] = number.doubleValue }
        }
        return counters
    }

    public static func response(from data: Data) throws -> ScarecrowBridgeResponse? {
        guard let object = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        guard object["type"] as? String == "response" else { return nil }
        guard object["protocol"] as? String == protocolName,
              recordingWireInteger(object["version"]) == version else { throw ScarecrowBridgeClientError.invalidFrame }
        guard let requestID = object["request_id"] as? String,
              let succeeded = object["ok"] as? Bool else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        return .init(
            requestID: requestID,
            succeeded: succeeded,
            message: object["error"] as? String,
            errorCode: object["error_code"] as? String)
    }

    private static func number(_ value: Any?) -> Double? {
        (value as? NSNumber)?.doubleValue
    }

    private static func encode(_ object: [String: Any]) throws -> Data {
        var data = try JSONSerialization.data(withJSONObject: object, options: [.sortedKeys])
        guard data.count + 1 <= 256 * 1024 else {
            throw ScarecrowBridgeClientError.commandFailed("Command exceeds the bridge frame capacity.", code: "document_capacity")
        }
        data.append(0x0A)
        return data
    }
}

/// Decode the original Task 11.1 row/evidence values at an injected transport seam.
/// This does not add a bridge handler or discover a runtime observation source.
enum ScarecrowComponentWire {
    static func rows(from data: Data, requestID: String, generation: Int,
                     now: Date = Date(), maxAge: TimeInterval = 30) throws -> [ScarecrowComponentRow] {
        guard data.count <= 64 * 1024,
              !requestID.isEmpty, requestID.count <= 128,
              generation >= 0, generation < 9_007_199_254_740_992,
              let frame = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              frame["type"] as? String == "response",
              frame["version"] as? Int == ScarecrowBridgeFrameParser.version,
              frame["request_id"] as? String == requestID,
              frame["ok"] as? Bool == true,
              ["component_list", "component_status"].contains(frame["command"] as? String ?? ""),
              let payload = frame["payload"] as? [String: Any],
              payload["request_id"] as? String == requestID,
              integer(payload["generation"]) == generation,
              let values = payload["rows"] as? [[String: Any]], values.count == 4 else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        var seen = Set<ScarecrowComponentRole>()
        return try values.map { value in
            guard let role = role(value["role"]), seen.insert(role).inserted,
                  let rawState = value["state"] as? String,
                  let state = state(rawState) else { throw ScarecrowBridgeClientError.invalidFrame }
            let configured = try optionalObject(value["configured"], decode: identity)
            let observed = try optionalObject(value["observation"], decode: observation)
            let row = ScarecrowComponentRow(role: role, configured: configured,
                                            observation: observed, now: now, maxAge: maxAge)
            // Expiry is independently recomputed. A wire label never creates evidence.
            guard observed == nil ? state == .unknown : observed?.role == role else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            return row
        }
    }

    private static func integer(_ value: Any?) -> Int? {
        guard let number = value as? NSNumber,
              CFGetTypeID(number) != CFBooleanGetTypeID(),
              number.doubleValue.isFinite,
              number.doubleValue.rounded() == number.doubleValue,
              number.doubleValue >= 0, number.doubleValue < 9_007_199_254_740_992 else { return nil }
        return number.intValue
    }

    private static func role(_ value: Any?) -> ScarecrowComponentRole? {
        guard let text = value as? String else { return nil }
        if text == "voice_identification" { return .voiceIdentification }
        return ScarecrowComponentRole(rawValue: text)
    }

    private static func state(_ text: String) -> ScarecrowComponentState? {
        switch text {
        case "absent_daemon": return .absentDaemon
        case "missing_dependency": return .missingDependency
        default: return ScarecrowComponentState(rawValue: text)
        }
    }

    private static func optionalObject<T>(_ value: Any?, decode: ([String: Any]) throws -> T) throws -> T? {
        guard let value, !(value is NSNull) else { return nil }
        guard let object = value as? [String: Any] else { throw ScarecrowBridgeClientError.invalidFrame }
        return try decode(object)
    }

    private static func text(_ value: Any?) throws -> String? {
        guard let value, !(value is NSNull) else { return nil }
        guard let text = value as? String, text.count <= 512 else { throw ScarecrowBridgeClientError.invalidFrame }
        return text
    }

    private static func timestamp(_ value: Any?) throws -> Date {
        guard let number = value as? NSNumber,
              CFGetTypeID(number) != CFBooleanGetTypeID(), number.doubleValue.isFinite else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        return Date(timeIntervalSince1970: number.doubleValue)
    }

    private static func identity(_ value: [String: Any]) throws -> ScarecrowComponentIdentity {
        guard let modelID = try text(value["model_id"]) else { throw ScarecrowBridgeClientError.invalidFrame }
        var size: Int64?
        if let raw = value["verified_size_bytes"], !(raw is NSNull) {
            guard let number = raw as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID(),
                  number.doubleValue.isFinite, number.doubleValue >= 0,
                  number.doubleValue < 9_223_372_036_854_775_808,
                  number.doubleValue.rounded() == number.doubleValue else { throw ScarecrowBridgeClientError.invalidFrame }
            size = number.int64Value
        }
        let result = ScarecrowComponentIdentity(
            modelID: modelID, revision: try text(value["revision"]), runtime: try text(value["runtime"]),
            location: try text(value["location"]), format: try text(value["format"]),
            quantization: try text(value["quantization"]), verifiedSizeBytes: size,
            verifiedLicense: try text(value["verified_license"]))
        guard result.isValid else { throw ScarecrowBridgeClientError.invalidFrame }
        return result
    }

    private static func evidence(_ value: [String: Any]) throws -> ScarecrowComponentEvidence {
        guard let object = value["identity"] as? [String: Any],
              let source = try text(value["source"]) else { throw ScarecrowBridgeClientError.invalidFrame }
        let result = ScarecrowComponentEvidence(identity: try identity(object), source: source,
                                                observedAt: try timestamp(value["observed_at"]))
        guard result.isValid else { throw ScarecrowBridgeClientError.invalidFrame }
        return result
    }

    private static func observation(_ value: [String: Any]) throws -> ScarecrowComponentObservation {
        guard let role = role(value["role"]), let rawState = value["state"] as? String,
              let state = state(rawState), let source = try text(value["source"]) else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        let result = ScarecrowComponentObservation(
            role: role, state: state, observedAt: try timestamp(value["observed_at"]), source: source,
            asset: try optionalObject(value["asset"], decode: evidence),
            runtime: try optionalObject(value["runtime"], decode: evidence), dependency: try text(value["dependency"]))
        guard result.isValid else { throw ScarecrowBridgeClientError.invalidFrame }
        return result
    }
}
