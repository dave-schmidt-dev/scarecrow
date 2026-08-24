import Darwin
import Foundation

public enum ScarecrowBridgeConnectionState: Equatable, Sendable {
    case disconnected
    case connecting
    case connected
    case restarting(attempt: Int)
    case degraded(String)
}

public enum ScarecrowBridgeRuntimeState: String, Sendable {
    case idle, recording, paused, processing, stopped, discarded, error
}

public struct ScarecrowBridgeDecisionRequest: Equatable, Sendable, Identifiable {
    public let id: String
    public let kind: String
    public let prompt: String
    public let options: [String]

    public init(id: String, kind: String, prompt: String, options: [String]) {
        self.id = id
        self.kind = kind
        self.prompt = prompt
        self.options = options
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

    public init(
        name: String,
        state: ScarecrowBridgeRuntimeState?,
        text: String?,
        source: String?,
        micLevel: Double?,
        systemLevel: Double?,
        elapsed: Double?,
        decision: ScarecrowBridgeDecisionRequest?
    ) {
        self.name = name
        self.state = state
        self.text = text
        self.source = source
        self.micLevel = micLevel
        self.systemLevel = systemLevel
        self.elapsed = elapsed
        self.decision = decision
    }
}

public enum ScarecrowBridgeClientError: Error, Equatable, LocalizedError, Sendable {
    case unavailable(String)
    case invalidFrame
    case commandFailed(String)

    public var errorDescription: String? {
        switch self {
        case .unavailable(let message): return message
        case .invalidFrame: return "The local recorder sent an invalid message."
        case .commandFailed(let message): return message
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
}

/// Test seam and presentation-facing contract for the local recorder bridge.
@MainActor
public protocol ScarecrowBridgeServing: AnyObject {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)? { get set }
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)? { get set }
    func connect() async
    func disconnect()
    func send(command: String, payload: [String: String]) async throws
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool) async throws
}

public enum ScarecrowBridgeFrameParser {
    public static let protocolName = "scarecrow.native.bridge"
    public static let version = 1

    public static func hello() throws -> Data {
        try encode(["protocol": protocolName, "type": "hello", "versions": [version]])
    }

    public static func command(_ name: String, payload: [String: String], requestID: String) throws -> Data {
        try encode([
            "protocol": protocolName,
            "version": version,
            "type": "command",
            "command": name,
            "request_id": requestID,
            "payload": payload,
        ])
    }

    public static func decision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool) throws -> Data {
        try encode([
            "protocol": protocolName,
            "version": version,
            "type": "decision",
            "request_id": request.id,
            "kind": request.kind,
            "value": value,
            "accepted": accepted,
        ])
    }

    public static func parse(_ data: Data) throws -> ScarecrowBridgeEvent? {
        guard let object = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        if object["type"] as? String == "error" {
            throw ScarecrowBridgeClientError.commandFailed(object["error"] as? String ?? "Bridge error")
        }
        guard object["type"] as? String == "event", let name = object["event"] as? String else { return nil }
        let payload = object["payload"] as? [String: Any] ?? [:]
        let state = (object["state"] as? String).flatMap(ScarecrowBridgeRuntimeState.init(rawValue:))
        let decision: ScarecrowBridgeDecisionRequest?
        if name == "decision_request", let id = payload["request_id"] as? String, let kind = payload["kind"] as? String {
            decision = .init(
                id: id,
                kind: kind,
                prompt: payload["prompt"] as? String ?? "Review this decision",
                options: payload["options"] as? [String] ?? [])
        } else {
            decision = nil
        }
        return .init(
            name: name,
            state: state,
            text: payload["text"] as? String ?? payload["message"] as? String,
            source: payload["source"] as? String,
            micLevel: number(payload["mic"]),
            systemLevel: number(payload["system"]),
            elapsed: number(payload["elapsed"]),
            decision: decision)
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

/// Supervises the Python bridge and reconnects a bounded number of times.
@MainActor
public final class ScarecrowBridgeClient: ScarecrowBridgeServing {
    public var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    public var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?

    private let socketPath: String
    private let bridgeCommand: [String]
    private let maximumRestarts: Int
    private var process: Process?
    private var socketHandle: FileHandle?
    private var readTask: Task<Void, Never>?
    private var stopped = false

    public init(
        socketPath: String,
        bridgeCommand: [String] = ScarecrowBridgeConfiguration.launcherCommand(),
        maximumRestarts: Int = 3
    ) {
        self.socketPath = socketPath
        self.bridgeCommand = bridgeCommand
        self.maximumRestarts = max(0, maximumRestarts)
    }

    public func connect() async {
        guard readTask == nil else { return }
        stopped = false
        readTask = Task { [weak self] in await self?.supervise() }
    }

    public func disconnect() {
        stopped = true
        readTask?.cancel()
        readTask = nil
        socketHandle?.closeFile()
        socketHandle = nil
        if process?.isRunning == true { process?.terminate() }
        process = nil
        onConnectionState?(.disconnected)
    }

    public func send(command: String, payload: [String: String] = [:]) async throws {
        guard let socketHandle else { throw ScarecrowBridgeClientError.unavailable("Local recorder is disconnected.") }
        try socketHandle.write(contentsOf: ScarecrowBridgeFrameParser.command(command, payload: payload, requestID: UUID().uuidString))
    }

    public func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool) async throws {
        guard let socketHandle else { throw ScarecrowBridgeClientError.unavailable("Local recorder is disconnected.") }
        try socketHandle.write(contentsOf: ScarecrowBridgeFrameParser.decision(request, value: value, accepted: accepted))
    }

    private func supervise() async {
        for attempt in 0...maximumRestarts {
            guard !stopped, !Task.isCancelled else { return }
            onConnectionState?(attempt == 0 ? .connecting : .restarting(attempt: attempt))
            do {
                try launchBridge()
                let handle = try await openSocket()
                socketHandle = handle
                try handle.write(contentsOf: ScarecrowBridgeFrameParser.hello())
                onConnectionState?(.connected)
                try await readFrames(handle)
                if stopped || Task.isCancelled { return }
                throw ScarecrowBridgeClientError.unavailable("Local recorder stopped unexpectedly.")
            } catch {
                socketHandle?.closeFile()
                socketHandle = nil
                if attempt == maximumRestarts {
                    onConnectionState?(.degraded(error.localizedDescription))
                    return
                }
                try? await Task.sleep(for: .milliseconds(200 * (attempt + 1)))
            }
        }
    }

    private func launchBridge() throws {
        guard process?.isRunning != true else { return }
        guard let executable = bridgeCommand.first else {
            throw ScarecrowBridgeClientError.unavailable("Bridge command is empty.")
        }
        guard FileManager.default.isExecutableFile(atPath: executable) else {
            throw ScarecrowBridgeClientError.unavailable("Repository bridge launcher is unavailable at \(executable).")
        }
        let child = Process()
        child.executableURL = URL(fileURLWithPath: executable)
        child.arguments = Array(bridgeCommand.dropFirst()) + ["--socket", socketPath]
        child.standardInput = FileHandle.nullDevice
        child.standardOutput = FileHandle.nullDevice
        child.standardError = FileHandle.nullDevice
        try child.run()
        process = child
    }

    private func openSocket() async throws -> FileHandle {
        for _ in 0..<40 {
            if let handle = Self.connectUnixSocket(path: socketPath) { return handle }
            try await Task.sleep(for: .milliseconds(50))
        }
        throw ScarecrowBridgeClientError.unavailable("Local recorder did not become ready.")
    }

    private func readFrames(_ handle: FileHandle) async throws {
        var buffer = Data()
        for try await byte in handle.bytes {
            if byte == 0x0A {
                if !buffer.isEmpty, let event = try ScarecrowBridgeFrameParser.parse(buffer) { onEvent?(event) }
                buffer.removeAll(keepingCapacity: true)
            } else {
                buffer.append(byte)
            }
        }
    }

    nonisolated private static func connectUnixSocket(path: String) -> FileHandle? {
        let descriptor = socket(AF_UNIX, SOCK_STREAM, 0)
        guard descriptor >= 0 else { return nil }
        var address = sockaddr_un()
        address.sun_family = sa_family_t(AF_UNIX)
        let bytes = Array(path.utf8CString)
        guard bytes.count <= MemoryLayout.size(ofValue: address.sun_path) else { close(descriptor); return nil }
        let pathCapacity = MemoryLayout.size(ofValue: address.sun_path)
        path.withCString { source in
            withUnsafeMutablePointer(to: &address.sun_path.0) { destination in
                _ = strlcpy(destination, source, pathCapacity)
            }
        }
        let length = socklen_t(MemoryLayout<sa_family_t>.size + bytes.count)
        let result = withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { Darwin.connect(descriptor, $0, length) }
        }
        guard result == 0 else { close(descriptor); return nil }
        return FileHandle(fileDescriptor: descriptor, closeOnDealloc: true)
    }
}
