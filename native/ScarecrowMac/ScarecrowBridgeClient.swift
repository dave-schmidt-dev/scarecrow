import Darwin
import Foundation
import ScarecrowShared

public enum ScarecrowBridgeConnectionState: Equatable, Sendable {
    case disconnected
    case connecting
    case connected
    case restarting(attempt: Int)
    case degraded(String)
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
///
/// The recorder owns the canonical create/update/delete history; this is what
/// a (re)connecting client is told that history currently means. The tag ->
/// command mapping is done by the recorder, not here, so the two surfaces
/// cannot drift.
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
    /// The recorder's actual active input, when the inventory response carries it.
    /// A missing value is not inferred from the inventory order.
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
    /// Non-nil only on an `annotation_snapshot` reply. An EMPTY array is
    /// meaningful — it means every annotation was deleted — so this must stay
    /// optional rather than defaulting to `[]`.
    public let annotations: [ScarecrowBridgeAnnotation]?
    public let annotationRevision: Int?
    public let annotationSessionID: String?
    /// The command a response answers, as the recorder named it. Nil on live
    /// events, and on replies from a recorder too old to send it.
    public let responseCommand: String?
    /// The recorder's own wall clock for this frame.
    public let timestamp: Date?
    /// The recorder's canonical session start. Nil when nothing is recording,
    /// or when the peer does not send one.
    public let sessionStartedAt: Date?
    /// Counters the recorder actually measured. Nil means "not measured" --
    /// which is not the same as measured zeroes.
    public let telemetry: [String: Double]?
    /// True only when a speaker recall gave up part-way through its scan.
    public let recallTimedOut: Bool?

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
        recallTimedOut: Bool? = nil
    ) {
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
        self.annotations = annotations
        self.annotationRevision = annotationRevision
        self.annotationSessionID = annotationSessionID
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

public enum ScarecrowBridgeClientError: Error, Equatable, LocalizedError, Sendable {
    case unavailable(String)
    case invalidFrame
    case commandFailed(String)
    case lifecycle(ScarecrowBridgeDiagnostic)

    public var errorDescription: String? {
        switch self {
        case .unavailable(let message): return message
        case .invalidFrame: return "The local recorder sent an invalid message."
        case .commandFailed(let message): return message
        case .lifecycle(let diagnostic): return diagnostic.presentation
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

    /// Preserve the launcher's ambient environment while supplying the active
    /// local recording root to the Python bridge.
    public static func environment(
        byInjectingRecordingsDirectory recordingsDirectory: URL,
        into environment: [String: String]
    ) -> [String: String] {
        var result = environment
        result["SCARECROW_DEFAULT_RECORDINGS_DIR"] = recordingsDirectory.standardizedFileURL.path
        return result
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
}

public extension ScarecrowBridgeServing {
    func stopWithoutSummary() async throws {
        try await send(command: "stop_without_summary", payload: [:])
    }

    func speakerRecall() async throws {
        try await send(command: "speaker_recall", payload: [:])
    }
}

public enum ScarecrowBridgeFrameParser {
    public static let protocolName = "scarecrow.native.bridge"
    public static let version = 1

    public static func hello(ownerToken: String? = nil) throws -> Data {
        var frame: [String: Any] = ["protocol": protocolName, "type": "hello", "versions": [version]]
        if let ownerToken { frame["owner_token"] = ownerToken }
        return try encode(frame)
    }

    public static func heartbeat(requestID: String = UUID().uuidString) throws -> Data {
        try encode(["protocol": protocolName, "version": version, "type": "heartbeat", "request_id": requestID])
    }

    public static func validatesHelloAcknowledgement(_ data: Data, ownerToken: String? = nil) -> Bool {
        guard let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return false }
        let ownerMatches = ownerToken == nil || object["owner_token"] as? String == ownerToken
        return ownerMatches
            && object["protocol"] as? String == protocolName
            && object["version"] as? Int == version
            && object["type"] as? String == "hello_ack"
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
        return try encode([
            "protocol": protocolName,
            "version": version,
            "type": "command",
            "command": name,
            "request_id": requestID,
            "payload": typedPayload,
        ])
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

    public static func parse(_ data: Data) throws -> ScarecrowBridgeEvent? {
        guard let object = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        if object["type"] as? String == "error" {
            throw ScarecrowBridgeClientError.commandFailed(object["error"] as? String ?? "Bridge error")
        }
        if object["type"] as? String == "response" {
            let payload = object["payload"] as? [String: Any] ?? [:]
            let devicePayload = payload["devices"] as? [[String: Any]]
            let devices = (devicePayload ?? []).compactMap { item -> ScarecrowBridgeInputDevice? in
                guard let id = (item["id"] as? NSNumber)?.intValue,
                      let name = item["name"] as? String else { return nil }
                return .init(id: id, name: name)
            }
            let activeInputID = (payload["active_device_id"] as? NSNumber)?.intValue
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
            // The recorder names the command it is answering. A refused reply
            // carries no payload at all, so without that name the only way to
            // identify one is to guess from contents that are not there.
            let responseCommand = object["command"] as? String
            let eventName: String
            if let responseCommand, let named = responseEventName(for: responseCommand, ok: ok) {
                eventName = named
            } else if devicePayload != nil {
                // No command field: an older recorder, so fall back to the
                // previous shape-based guess rather than dropping the reply.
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
                recallTimedOut: payload["timed_out"] as? Bool)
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
                tasks: context?["tasks"] as? [String],
                suggestion: suggestion,
                prefill: prefill)
        } else {
            decision = nil
        }
        let wordCount = (payload["word_count"] as? NSNumber)?.intValue
        let summarySkipped = payload["summary_skipped"] as? Bool
        let processingSkipped = payload["processing_skipped"] as? Bool
        let discarded = payload["discarded"] as? Bool
        return .init(
            name: name,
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
            // Carried on every event so a client can tell which session a
            // reply it is holding actually belongs to.
            annotationSessionID: payload["session_id"] as? String,
            timestamp: date(object["timestamp"]),
            sessionStartedAt: date(payload["started_at"]))
    }

    /// The canonical reply name for a command, or nil when the command is not
    /// one whose reply the UI routes by kind.
    private static func responseEventName(for command: String, ok: Bool?) -> String? {
        switch command {
        case "input_devices": return "input_devices"
        case "annotations": return "annotation_snapshot"
        case "speaker_recall": return "speaker_recall"
        default: return ok == false ? "command_error" : "command_response"
        }
    }

    /// Epoch seconds to a `Date`. Zero means "nothing is recording", which is
    /// not the same as 1970 and must not be rendered as a clock.
    private static func date(_ value: Any?) -> Date? {
        guard let seconds = (value as? NSNumber)?.doubleValue, seconds > 0 else { return nil }
        return Date(timeIntervalSince1970: seconds)
    }

    /// Measured counters, or nil when the recorder reported none. An empty
    /// dictionary would claim the recorder measured nothing; nil says it did
    /// not measure at all.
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
        data.append(0x0A)
        return data
    }
}

@MainActor
public protocol ScarecrowBridgeOwnedChild: AnyObject {
    var isRunning: Bool { get }
    var exitStatus: Int32? { get }
    func terminate()
    func forceKill()
}

@MainActor
public protocol ScarecrowBridgeTransport: AnyObject {
    func write(_ data: Data) throws
    /// Returns nil only when the finite read deadline expires.
    func readFrame(timeout: TimeInterval) async throws -> Data?
    func close()
}

@MainActor
public struct ScarecrowBridgeLifecycleDependencies {
    public var isExecutable: (String) -> Bool
    public var endpointExists: (String) -> Bool
    public var launch: (String, [String], [String: String]) throws -> any ScarecrowBridgeOwnedChild
    public var connect: (String) -> (any ScarecrowBridgeTransport)?
    public var sleep: (TimeInterval) async -> Void
    public var now: () -> Date

    public init(
        isExecutable: @escaping (String) -> Bool,
        endpointExists: @escaping (String) -> Bool,
        launch: @escaping (String, [String], [String: String]) throws -> any ScarecrowBridgeOwnedChild,
        connect: @escaping (String) -> (any ScarecrowBridgeTransport)?,
        sleep: @escaping (TimeInterval) async -> Void,
        now: @escaping () -> Date = Date.init
    ) {
        self.isExecutable = isExecutable
        self.endpointExists = endpointExists
        self.launch = launch
        self.connect = connect
        self.sleep = sleep
        self.now = now
    }

    fileprivate static var live: Self {
        .init(
            isExecutable: FileManager.default.isExecutableFile(atPath:),
            endpointExists: FileManager.default.fileExists(atPath:),
            launch: { executable, arguments, environment in
                let process = Process()
                process.executableURL = URL(fileURLWithPath: executable)
                process.arguments = arguments
                process.environment = environment
                process.standardInput = FileHandle.nullDevice
                process.standardOutput = FileHandle.nullDevice
                process.standardError = FileHandle.nullDevice
                try process.run()
                return ScarecrowBridgeProcess(process)
            },
            connect: ScarecrowBridgeSocketTransport.connect,
            sleep: { interval in try? await Task.sleep(for: .seconds(max(0, interval))) })
    }
}

enum ScarecrowBridgeSocketAddress {
    static let pathCapacity = MemoryLayout.size(ofValue: sockaddr_un().sun_path)
    static let headerLength = MemoryLayout<UInt8>.size + MemoryLayout<sa_family_t>.size

    static func length(pathByteCount: Int) -> socklen_t? {
        guard pathByteCount > 0, pathByteCount <= pathCapacity else { return nil }
        let length = headerLength + pathByteCount
        guard length <= MemoryLayout<sockaddr_un>.size, length <= Int(UInt8.max) else { return nil }
        return socklen_t(length)
    }
}

@MainActor
private final class ScarecrowBridgeProcess: ScarecrowBridgeOwnedChild {
    private let process: Process
    init(_ process: Process) { self.process = process }
    var isRunning: Bool { process.isRunning }
    var exitStatus: Int32? { process.isRunning ? nil : process.terminationStatus }
    func terminate() { if process.isRunning { process.terminate() } }
    func forceKill() { if process.isRunning { Darwin.kill(process.processIdentifier, SIGKILL) } }
}

@MainActor
private final class ScarecrowBridgeSocketTransport: ScarecrowBridgeTransport {
    private final class State: @unchecked Sendable {
        private let lock = NSLock()
        private var descriptor: Int32
        private var buffer = Data()
        private var activeReads = 0
        private var closing = false

        init(descriptor: Int32) { self.descriptor = descriptor }

        func write(_ data: Data) throws {
            lock.lock()
            defer { lock.unlock() }
            guard descriptor >= 0, !closing else { throw ScarecrowBridgeClientError.invalidFrame }
            try data.withUnsafeBytes { bytes in
                var offset = 0
                while offset < bytes.count {
                    let count = Darwin.write(descriptor, bytes.baseAddress!.advanced(by: offset), bytes.count - offset)
                    guard count > 0 else { throw ScarecrowBridgeClientError.invalidFrame }
                    offset += count
                }
            }
        }

        func readFrame(timeout: TimeInterval) throws -> Data? {
            lock.lock()
            guard descriptor >= 0, !closing else {
                lock.unlock()
                throw ScarecrowBridgeClientError.invalidFrame
            }
            let readDescriptor = descriptor
            activeReads += 1
            lock.unlock()
            defer { finishRead() }

            let deadline = Date().addingTimeInterval(max(0.01, timeout))
            while Date() < deadline {
                lock.lock()
                if let newline = buffer.firstIndex(of: 0x0A) {
                    let frame = Data(buffer[..<newline])
                    buffer.removeSubrange(...newline)
                    lock.unlock()
                    return frame
                }
                let unavailable = closing || descriptor != readDescriptor
                lock.unlock()
                if unavailable { throw ScarecrowBridgeClientError.invalidFrame }

                var descriptorPoll = pollfd(fd: readDescriptor, events: Int16(POLLIN), revents: 0)
                let remaining = max(1, min(50, Int32(deadline.timeIntervalSinceNow * 1_000)))
                let result = Darwin.poll(&descriptorPoll, 1, remaining)
                if result < 0 {
                    if errno == EINTR { continue }
                    throw ScarecrowBridgeClientError.invalidFrame
                }
                if result == 0 { continue }

                lock.lock()
                guard !closing, descriptor == readDescriptor else {
                    lock.unlock()
                    throw ScarecrowBridgeClientError.invalidFrame
                }
                var bytes = [UInt8](repeating: 0, count: 4_096)
                let count = Darwin.read(readDescriptor, &bytes, bytes.count)
                if count > 0 { buffer.append(contentsOf: bytes.prefix(count)) }
                lock.unlock()
                guard count > 0 else { throw ScarecrowBridgeClientError.invalidFrame }
            }
            return nil
        }

        func close() {
            lock.lock()
            guard descriptor >= 0, !closing else { lock.unlock(); return }
            closing = true
            _ = Darwin.shutdown(descriptor, SHUT_RDWR)
            if activeReads == 0 {
                Darwin.close(descriptor)
                descriptor = -1
                buffer.removeAll()
            }
            lock.unlock()
        }

        private func finishRead() {
            lock.lock()
            activeReads -= 1
            if closing, activeReads == 0, descriptor >= 0 {
                Darwin.close(descriptor)
                descriptor = -1
                buffer.removeAll()
            }
            lock.unlock()
        }

        deinit { close() }
    }

    private let state: State

    private init(descriptor: Int32) { state = State(descriptor: descriptor) }

    static func connect(path: String) -> (any ScarecrowBridgeTransport)? {
        let descriptor = socket(AF_UNIX, SOCK_STREAM, 0)
        guard descriptor >= 0 else { return nil }
        var noSignal = Int32(1)
        guard setsockopt(
            descriptor,
            SOL_SOCKET,
            SO_NOSIGPIPE,
            &noSignal,
            socklen_t(MemoryLayout<Int32>.size)) == 0 else {
            Darwin.close(descriptor)
            return nil
        }
        var address = sockaddr_un()
        let bytes = Array(path.utf8CString)
        guard let length = ScarecrowBridgeSocketAddress.length(pathByteCount: bytes.count) else {
            Darwin.close(descriptor)
            return nil
        }
        address.sun_len = UInt8(length)
        address.sun_family = sa_family_t(AF_UNIX)
        let pathCapacity = MemoryLayout.size(ofValue: address.sun_path)
        path.withCString { source in
            withUnsafeMutablePointer(to: &address.sun_path.0) { destination in
                _ = strlcpy(destination, source, pathCapacity)
            }
        }
        let result = withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.connect(descriptor, $0, length)
            }
        }
        guard result == 0 else {
            Darwin.close(descriptor)
            return nil
        }
        return ScarecrowBridgeSocketTransport(descriptor: descriptor)
    }

    func write(_ data: Data) throws {
        try state.write(data)
    }

    func readFrame(timeout: TimeInterval) async throws -> Data? {
        let state = state
        return try await Task.detached(priority: .userInitiated) {
            try state.readFrame(timeout: timeout)
        }.value
    }

    func close() { state.close() }
}

@MainActor
public final class ScarecrowBridgeResponseAwaiter {
    private struct Pending {
        let continuation: CheckedContinuation<Void, Error>
        let timeoutTask: Task<Void, Never>
    }
    private var pending: [String: Pending] = [:]

    public init() {}

    public func wait(
        requestID: String,
        timeout: TimeInterval,
        send: () throws -> Void
    ) async throws {
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
            guard pending[requestID] == nil else {
                continuation.resume(throwing: ScarecrowBridgeClientError.commandFailed(
                    "A response for this request is already pending."))
                return
            }
            let timeoutTask = Task { [weak self] in
                try? await Task.sleep(for: .seconds(max(0.01, timeout)))
                guard !Task.isCancelled else { return }
                self?.fail(requestID: requestID, error: ScarecrowBridgeClientError.commandFailed("Recorder response timed out."))
            }
            pending[requestID] = .init(continuation: continuation, timeoutTask: timeoutTask)
            do { try send() }
            catch { fail(requestID: requestID, error: error) }
        }
    }

    @discardableResult
    public func resolve(_ response: ScarecrowBridgeResponse) -> Bool {
        guard let item = pending.removeValue(forKey: response.requestID) else { return false }
        item.timeoutTask.cancel()
        if response.succeeded {
            item.continuation.resume()
        } else {
            item.continuation.resume(throwing: ScarecrowBridgeClientError.commandFailed(
                response.message ?? response.errorCode ?? "The recorder rejected this action."))
        }
        return true
    }

    public func failAll(_ error: Error) {
        let items = pending.values
        pending.removeAll()
        for item in items {
            item.timeoutTask.cancel()
            item.continuation.resume(throwing: error)
        }
    }

    private func fail(requestID: String, error: Error) {
        guard let item = pending.removeValue(forKey: requestID) else { return }
        item.timeoutTask.cancel()
        item.continuation.resume(throwing: error)
    }
}

/// Owns exactly one Python bridge child at a time and validates transport,
/// acknowledgement, and heartbeat liveness before presenting readiness.
@MainActor
public final class ScarecrowBridgeClient: ScarecrowBridgeServing {
    /// Finite readiness budget for the launcher to reach its Unix socket.
    ///
    /// The app-parent launch path can pay macOS process and security startup
    /// latency before the repository Python process binds. Keep this budget
    /// long enough for that cold path while retaining a deterministic
    /// never-bind failure.
    public static let defaultSocketConnectTimeout: TimeInterval = 5
    /// Allows local transcription work to delay a pong without mistaking a
    /// busy bridge for a dead one. Heartbeats still go out every ten seconds.
    public static let defaultHeartbeatTimeout: TimeInterval = 30
    /// Finite budget for Stop to flush, synchronize, and close durable audio.
    public static let durableCloseResponseTimeout: TimeInterval = 120
    /// Outwaits the recorder's bounded 32-second synchronous dispatch while
    /// retaining a finite failure for a Start request that never answers.
    public static let startResponseTimeout: TimeInterval = 35
    /// Pause synchronously stops the recorder's audio resources before it
    /// replies. Keep this beyond the expected stop interval, but finite.
    public static let pauseResponseTimeout: TimeInterval = 10
    /// Matches `scarecrow.speaker_recall.RECALL_SCAN_DEADLINE` (3s) plus room
    /// for the round trip, so a bounded scan always outlives the client's wait.
    public static let recallResponseTimeout: TimeInterval = 6

    public var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    public var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?

    private let socketPath: String
    private let bridgeCommand: [String]
    private let ownerToken: String
    private var bridgeEnvironment: [String: String]
    private let maximumRestarts: Int
    private let heartbeatInterval: TimeInterval
    private let heartbeatTimeout: TimeInterval
    private let socketConnectTimeout: TimeInterval
    private let acknowledgementTimeout: TimeInterval
    private let responseTimeout: TimeInterval
    private let dependencies: ScarecrowBridgeLifecycleDependencies
    private let responseAwaiter = ScarecrowBridgeResponseAwaiter()
    private var process: (any ScarecrowBridgeOwnedChild)?
    private var transport: (any ScarecrowBridgeTransport)?
    private var supervisionTask: Task<Void, Never>?
    private var pendingReap: Task<Void, Never>?
    private var generation = 0

    public init(
        socketPath: String,
        bridgeCommand: [String] = ScarecrowBridgeConfiguration.launcherCommand(),
        environment: [String: String] = ProcessInfo.processInfo.environment,
        maximumRestarts: Int = 3,
        heartbeatInterval: TimeInterval = 10,
        heartbeatTimeout: TimeInterval = ScarecrowBridgeClient.defaultHeartbeatTimeout,
        socketConnectTimeout: TimeInterval = ScarecrowBridgeClient.defaultSocketConnectTimeout,
        acknowledgementTimeout: TimeInterval = 2,
        responseTimeout: TimeInterval = 2,
        ownerToken: String = UUID().uuidString,
        dependencies: ScarecrowBridgeLifecycleDependencies? = nil
    ) {
        self.socketPath = socketPath
        self.bridgeCommand = bridgeCommand
        self.ownerToken = ownerToken
        self.bridgeEnvironment = environment
        self.maximumRestarts = max(0, maximumRestarts)
        self.heartbeatInterval = max(0.01, heartbeatInterval)
        self.heartbeatTimeout = max(self.heartbeatInterval, heartbeatTimeout)
        self.socketConnectTimeout = max(0.01, socketConnectTimeout)
        self.acknowledgementTimeout = max(0.01, acknowledgementTimeout)
        self.responseTimeout = max(0.01, responseTimeout)
        self.dependencies = dependencies ?? .live
    }

    deinit {
        supervisionTask?.cancel()
    }

    public func connect() async {
        guard supervisionTask == nil else { return }
        generation += 1
        let connectionGeneration = generation
        supervisionTask = Task { [weak self] in
            guard let self else { return }
            await self.pendingReap?.value
            self.pendingReap = nil
            await self.supervise(generation: connectionGeneration)
            if self.generation == connectionGeneration { self.supervisionTask = nil }
        }
    }

    public func disconnect() {
        generation += 1
        supervisionTask?.cancel()
        supervisionTask = nil
        transport?.close()
        transport = nil
        responseAwaiter.failAll(ScarecrowBridgeClientError.unavailable("Local recorder disconnected before confirming the action."))
        if let child = process {
            process = nil
            let sleep = dependencies.sleep
            pendingReap = Task { await Self.reap(child, sleep: sleep) }
        }
        onConnectionState?(.disconnected)
    }

    public func reconfigure(recordingsDirectory: URL) async {
        bridgeEnvironment = ScarecrowBridgeConfiguration.environment(
            byInjectingRecordingsDirectory: recordingsDirectory,
            into: bridgeEnvironment)
        disconnect()
        await connect()
    }

    public func send(command: String, payload: [String: String] = [:]) async throws {
        guard let transport else { throw ScarecrowBridgeClientError.unavailable("Local recorder is disconnected.") }
        let requestID = UUID().uuidString
        let frame = try ScarecrowBridgeFrameParser.command(command, payload: payload, requestID: requestID)
        try await responseAwaiter.wait(
            requestID: requestID,
            timeout: Self.responseTimeout(for: command, defaultTimeout: responseTimeout)
        ) {
            try transport.write(frame)
        }
    }

    static func responseTimeout(for command: String, defaultTimeout: TimeInterval) -> TimeInterval {
        switch command {
        case "start":
            return max(defaultTimeout, startResponseTimeout)
        case "stop", "stop_without_summary":
            return max(defaultTimeout, durableCloseResponseTimeout)
        case "pause":
            return max(defaultTimeout, pauseResponseTimeout)
        case "speaker_recall":
            // The recorder bounds the library scan itself and dispatches it
            // inline on its reader thread. Abandoning the request earlier than
            // that would report a timeout for a reply still on its way.
            return max(defaultTimeout, recallResponseTimeout)
        default:
            return defaultTimeout
        }
    }

    public func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String? = nil) async throws {
        guard let transport else { throw ScarecrowBridgeClientError.unavailable("Local recorder is disconnected.") }
        let frame = try ScarecrowBridgeFrameParser.decision(request, value: value, accepted: accepted, note: note)
        try await responseAwaiter.wait(requestID: request.id, timeout: responseTimeout) {
            try transport.write(frame)
        }
    }

    public func stopWithoutSummary() async throws {
        try await send(command: "stop_without_summary")
    }

    public func speakerRecall() async throws {
        try await send(command: "speaker_recall")
    }

    private func supervise(generation expectedGeneration: Int) async {
        for attempt in 0...maximumRestarts {
            guard generation == expectedGeneration, !Task.isCancelled else { return }
            let startedAt = dependencies.now()
            onConnectionState?(attempt == 0 ? .connecting : .restarting(attempt: attempt))
            do {
                let child = try launchChild(startedAt: startedAt)
                process = child
                let (connectedTransport, acknowledgement) = try await openOwnedSocket(child: child, startedAt: startedAt)
                transport = connectedTransport
                guard child.isRunning else {
                    throw lifecycle(.acknowledgement, .childExitedBeforeAcknowledgement, child: child, startedAt: startedAt)
                }
                guard generation == expectedGeneration, !Task.isCancelled else { return }
                onConnectionState?(.connected)
                onEvent?(.init(
                    name: "capabilities", state: nil, text: nil, source: nil,
                    micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
                    capabilities: ScarecrowBridgeFrameParser.capabilities(fromHelloAcknowledgement: acknowledgement)))
                try await monitorConnection(connectedTransport, child: child, startedAt: startedAt)
            } catch {
                responseAwaiter.failAll(ScarecrowBridgeClientError.unavailable(
                    "Local recorder disconnected before confirming the action."))
                transport?.close()
                transport = nil
                if let child = process {
                    process = nil
                    await Self.reap(child, sleep: dependencies.sleep)
                }
                guard generation == expectedGeneration, !Task.isCancelled else { return }
                let diagnostic = (error as? ScarecrowBridgeClientError).flatMap { clientError -> ScarecrowBridgeDiagnostic? in
                    if case .lifecycle(let value) = clientError { return value }
                    return nil
                } ?? lifecycleDiagnostic(.disconnect, .peerDisconnected, startedAt: startedAt)
                if attempt == maximumRestarts {
                    let terminal = maximumRestarts == 0 ? diagnostic : lifecycleDiagnostic(
                        .restartExhausted, diagnostic.errorKind, exitStatus: diagnostic.exitStatus, startedAt: startedAt)
                    onConnectionState?(.degraded(terminal.presentation))
                    return
                }
                await dependencies.sleep(0.2 * Double(attempt + 1))
            }
        }
    }

    private func launchChild(startedAt: Date) throws -> any ScarecrowBridgeOwnedChild {
        guard let executable = bridgeCommand.first, dependencies.isExecutable(executable) else {
            throw lifecycle(.launcherValidation, .launcherUnavailable, startedAt: startedAt)
        }
        do {
            return try dependencies.launch(
                executable,
                Array(bridgeCommand.dropFirst()) + ["--socket", socketPath],
                bridgeEnvironment.merging([
                    "SCARECROW_BRIDGE_OWNER_TOKEN": ownerToken,
                    "SCARECROW_BRIDGE_OWNER_PID": String(getpid()),
                ]) { _, latest in latest })
        } catch {
            throw lifecycle(.childLaunch, .childLaunchFailed, startedAt: startedAt)
        }
    }

    private func openOwnedSocket(
        child: any ScarecrowBridgeOwnedChild,
        startedAt: Date
    ) async throws -> (any ScarecrowBridgeTransport, Data) {
        let deadline = dependencies.now().addingTimeInterval(socketConnectTimeout)
        var observedEndpoint = false
        var observedStaleEndpoint = false
        while dependencies.now() < deadline {
            guard child.isRunning else {
                throw lifecycle(.socketReadiness, .childExitedBeforeBind, child: child, startedAt: startedAt)
            }
            observedEndpoint = observedEndpoint || dependencies.endpointExists(socketPath)
            if let transport = dependencies.connect(socketPath) {
                do {
                    try transport.write(ScarecrowBridgeFrameParser.hello(ownerToken: ownerToken))
                    let acknowledgement: Data?
                    do {
                        acknowledgement = try await transport.readFrame(timeout: acknowledgementTimeout)
                    } catch {
                        transport.close()
                        throw lifecycle(.acknowledgement, .acknowledgementMissing, child: child, startedAt: startedAt)
                    }
                    guard let acknowledgement else {
                        transport.close()
                        throw lifecycle(.acknowledgement, .acknowledgementTimeout, child: child, startedAt: startedAt)
                    }
                    guard ScarecrowBridgeFrameParser.validatesHelloAcknowledgement(acknowledgement) else {
                        transport.close()
                        throw lifecycle(.acknowledgement, .acknowledgementInvalid, child: child, startedAt: startedAt)
                    }
                    if ScarecrowBridgeFrameParser.validatesHelloAcknowledgement(
                        acknowledgement, ownerToken: ownerToken
                    ) {
                        return (transport, acknowledgement)
                    }
                    observedStaleEndpoint = true
                    transport.close()
                    await dependencies.sleep(min(0.01, socketConnectTimeout))
                    continue
                } catch let error as ScarecrowBridgeClientError {
                    transport.close()
                    throw error
                } catch {
                    transport.close()
                    observedStaleEndpoint = true
                }
            }
            let remaining = max(0, deadline.timeIntervalSince(dependencies.now()))
            await dependencies.sleep(min(0.05, remaining))
        }
        let kind: ScarecrowBridgeFailureKind = observedStaleEndpoint
            ? .staleEndpoint
            : (observedEndpoint ? .socketRefused : .socketReadinessTimeout)
        throw lifecycle(.socketReadiness, kind, child: child, startedAt: startedAt)
    }

    private func monitorConnection(
        _ transport: any ScarecrowBridgeTransport,
        child: any ScarecrowBridgeOwnedChild,
        startedAt: Date
    ) async throws {
        var nextHeartbeatAt = dependencies.now().addingTimeInterval(heartbeatInterval)
        var lastInboundAt = dependencies.now()
        while !Task.isCancelled {
            guard child.isRunning else {
                throw lifecycle(.connected, .peerDisconnected, child: child, startedAt: startedAt)
            }
            let now = dependencies.now()
            if now.timeIntervalSince(lastInboundAt) >= heartbeatTimeout {
                throw lifecycle(.heartbeat, .heartbeatTimeout, child: child, startedAt: startedAt)
            }

            if now >= nextHeartbeatAt {
                let requestID = UUID().uuidString
                try transport.write(ScarecrowBridgeFrameParser.heartbeat(requestID: requestID))
                repeat {
                    nextHeartbeatAt = nextHeartbeatAt.addingTimeInterval(heartbeatInterval)
                } while nextHeartbeatAt <= now
            }

            // Heartbeats are scheduled independently of their acknowledgements.
            // The liveness deadline is based on any valid inbound frame, so a
            // busy recorder can continue delivering transcripts while pongs lag.
            let livenessDeadline = lastInboundAt.addingTimeInterval(heartbeatTimeout)
            let readDeadline = min(nextHeartbeatAt, livenessDeadline)
            let readTimeout = max(0.001, readDeadline.timeIntervalSince(dependencies.now()))
            guard let frame = try await transport.readFrame(timeout: readTimeout) else { continue }
            let receivedAt = dependencies.now()
            if let pongID = try ScarecrowBridgeFrameParser.pongRequestID(from: frame) {
                _ = pongID
                lastInboundAt = receivedAt
                continue
            }
            if try consume(frame, receivedAt: receivedAt) {
                lastInboundAt = receivedAt
            }
        }
    }

    @discardableResult
    func consume(_ frame: Data, receivedAt: Date? = nil) throws -> Bool {
        var parsed = false
        if let response = try ScarecrowBridgeFrameParser.response(from: frame) {
            _ = responseAwaiter.resolve(response)
            parsed = true
        }
        if let event = try ScarecrowBridgeFrameParser.parse(frame) {
            if event.name == "transcript" {
                let receipt = receivedAt ?? dependencies.now()
                let ageMs: Int
                if let timestamp = event.timestamp {
                    ageMs = max(0, Int((receipt.timeIntervalSince(timestamp) * 1_000).rounded()))
                } else {
                    ageMs = -1
                }
                ScarecrowLog.shared.info(
                    ScarecrowLogCategory.bridge,
                    "transcript_delivery stage=receipt age_ms=\(ageMs)")
                let invokeStart = dependencies.now()
                onEvent?(event)
                let durationMs = max(0, Int((dependencies.now().timeIntervalSince(invokeStart) * 1_000).rounded()))
                ScarecrowLog.shared.info(
                    ScarecrowLogCategory.bridge,
                    "transcript_delivery stage=callback duration_ms=\(durationMs)")
            } else {
                onEvent?(event)
            }
            parsed = true
        }
        return parsed
    }

    private func lifecycle(
        _ phase: ScarecrowBridgeStartupPhase,
        _ kind: ScarecrowBridgeFailureKind,
        child: (any ScarecrowBridgeOwnedChild)? = nil,
        startedAt: Date
    ) -> ScarecrowBridgeClientError {
        .lifecycle(lifecycleDiagnostic(phase, kind, exitStatus: child?.exitStatus, startedAt: startedAt))
    }

    private func lifecycleDiagnostic(
        _ phase: ScarecrowBridgeStartupPhase,
        _ kind: ScarecrowBridgeFailureKind,
        exitStatus: Int32? = nil,
        startedAt: Date
    ) -> ScarecrowBridgeDiagnostic {
        .init(
            phase: phase,
            errorKind: kind,
            exitStatus: exitStatus,
            elapsedMilliseconds: Int((max(0, dependencies.now().timeIntervalSince(startedAt)) * 1_000).rounded()))
    }

    private static func reap(
        _ child: any ScarecrowBridgeOwnedChild,
        sleep: (TimeInterval) async -> Void
    ) async {
        child.terminate()
        for _ in 0..<20 where child.isRunning { await sleep(0.025) }
        if child.isRunning { child.forceKill() }
        for _ in 0..<20 where child.isRunning { await sleep(0.025) }
    }
}
