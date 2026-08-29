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
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool) async throws
}

/// Main-actor heartbeat timer used by the bridge client. Keeping timer
/// ownership explicit makes cancellation deterministic during reconnects and
/// teardown, and keeps test coverage independent of a child process.
@MainActor
public final class ScarecrowBridgeHeartbeatScheduler {
    private var task: Task<Void, Never>?
    private var tick: (@MainActor () throws -> Void)?
    private var failure: (@MainActor (Error) -> Void)?

    public var isRunning: Bool { task != nil }

    public init() {}

    public func start(
        interval: TimeInterval,
        tick: @escaping @MainActor () throws -> Void,
        onFailure: @escaping @MainActor (Error) -> Void = { _ in }
    ) {
        stop()
        self.tick = tick
        self.failure = onFailure
        let interval = max(0.01, interval)
        task = Task { [weak self] in
            do {
                while !Task.isCancelled {
                    try await Task.sleep(for: .seconds(interval))
                    guard let self, !Task.isCancelled else { return }
                    try self.tick?()
                }
            } catch {
                guard !Task.isCancelled, let self else { return }
                let failure = self.failure
                self.stop()
                failure?(error)
            }
        }
    }

    public func stop() {
        task?.cancel()
        task = nil
        tick = nil
        failure = nil
    }

    deinit { task?.cancel() }
}

/// Tracks one outstanding heartbeat without depending on wall-clock sleeps.
/// The bridge uses this to distinguish a live socket from a live recorder.
@MainActor
public final class ScarecrowBridgeHeartbeatMonitor {
    private let timeout: TimeInterval
    private var pendingRequest: (id: String, sentAt: Date)?

    public var awaitingResponse: Bool { pendingRequest != nil }

    public init(timeout: TimeInterval) {
        self.timeout = max(0.01, timeout)
    }

    public func markSent(requestID: String, at date: Date) {
        pendingRequest = (requestID, date)
    }

    @discardableResult
    public func markPong(requestID: String, at date: Date) -> Bool {
        guard pendingRequest?.id == requestID else { return false }
        pendingRequest = nil
        return true
    }

    public func hasTimedOut(at date: Date) -> Bool {
        guard let pendingRequest else { return false }
        return date.timeIntervalSince(pendingRequest.sentAt) >= timeout
    }

    public func reset() {
        pendingRequest = nil
    }
}

public enum ScarecrowBridgeFrameParser {
    public static let protocolName = "scarecrow.native.bridge"
    public static let version = 1

    public static func hello() throws -> Data {
        try encode(["protocol": protocolName, "type": "hello", "versions": [version]])
    }

    public static func heartbeat(requestID: String = UUID().uuidString) throws -> Data {
        try encode(["protocol": protocolName, "version": version, "type": "heartbeat", "request_id": requestID])
    }

    public static func pongRequestID(from data: Data) throws -> String? {
        guard let object = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        guard object["type"] as? String == "pong" else { return nil }
        return object["request_id"] as? String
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
    private var bridgeEnvironment: [String: String]
    private let maximumRestarts: Int
    private let heartbeatInterval: TimeInterval
    private let heartbeatMonitor: ScarecrowBridgeHeartbeatMonitor
    private var process: Process?
    private var socketHandle: FileHandle?
    private var readTask: Task<Void, Never>?
    private let heartbeatScheduler = ScarecrowBridgeHeartbeatScheduler()
    private var heartbeatFailure: ScarecrowBridgeClientError?
    private var stopped = false

    public init(
        socketPath: String,
        bridgeCommand: [String] = ScarecrowBridgeConfiguration.launcherCommand(),
        environment: [String: String] = ProcessInfo.processInfo.environment,
        maximumRestarts: Int = 3,
        heartbeatInterval: TimeInterval = 10
    ) {
        self.socketPath = socketPath
        self.bridgeCommand = bridgeCommand
        self.bridgeEnvironment = environment
        self.maximumRestarts = max(0, maximumRestarts)
        self.heartbeatInterval = max(1, heartbeatInterval)
        self.heartbeatMonitor = ScarecrowBridgeHeartbeatMonitor(timeout: max(1, heartbeatInterval * 2))
    }

    deinit {
        // The scheduler owns and cancels its task in deinit. Client deinit is
        // nonisolated, so actor-isolated cleanup belongs to disconnect() and
        // the scheduler's own teardown rather than an unsafe cross-actor call.
        readTask?.cancel()
        socketHandle?.closeFile()
        if process?.isRunning == true { process?.terminate() }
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
        stopHeartbeat()
        socketHandle?.closeFile()
        socketHandle = nil
        requestBridgeTermination()
        process = nil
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
        guard let socketHandle else { throw ScarecrowBridgeClientError.unavailable("Local recorder is disconnected.") }
        try write(ScarecrowBridgeFrameParser.command(command, payload: payload, requestID: UUID().uuidString), to: socketHandle)
    }

    public func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool) async throws {
        guard let socketHandle else { throw ScarecrowBridgeClientError.unavailable("Local recorder is disconnected.") }
        try write(ScarecrowBridgeFrameParser.decision(request, value: value, accepted: accepted), to: socketHandle)
    }

    private func supervise() async {
        for attempt in 0...maximumRestarts {
            guard !stopped, !Task.isCancelled else { return }
            onConnectionState?(attempt == 0 ? .connecting : .restarting(attempt: attempt))
            do {
                try launchBridge()
                let handle = try await openSocket()
                socketHandle = handle
                try write(ScarecrowBridgeFrameParser.hello(), to: handle)
                onConnectionState?(.connected)
                startHeartbeat(for: handle)
                try await readFrames(handle)
                if stopped || Task.isCancelled { return }
                throw ScarecrowBridgeClientError.unavailable("Local recorder stopped unexpectedly.")
            } catch {
                let reportedError = heartbeatFailure ?? error
                heartbeatFailure = nil
                stopHeartbeat()
                socketHandle?.closeFile()
                socketHandle = nil
                if let child = process {
                    process = nil
                    await Self.reapBridgeProcess(child)
                }
                if attempt == maximumRestarts {
                    onConnectionState?(.degraded(reportedError.localizedDescription))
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
        child.environment = bridgeEnvironment
        child.standardInput = FileHandle.nullDevice
        child.standardOutput = FileHandle.nullDevice
        child.standardError = FileHandle.nullDevice
        try child.run()
        process = child
    }

    private func requestBridgeTermination() {
        guard let child = process, child.isRunning else { return }
        process = nil
        child.terminate()
        // disconnect() is synchronous by protocol, so finish the bounded
        // reap asynchronously without leaving the child attached to a future
        // reconnect attempt.
        Task { await Self.reapBridgeProcess(child) }
    }

    private static func reapBridgeProcess(_ process: Process) async {
        guard process.isRunning else { return }
        process.terminate()
        for _ in 0..<20 {
            guard process.isRunning else { return }
            try? await Task.sleep(for: .milliseconds(25))
        }
        if process.isRunning {
            Darwin.kill(process.processIdentifier, SIGKILL)
        }
    }

    private func startHeartbeat(for handle: FileHandle) {
        stopHeartbeat()
        heartbeatMonitor.reset()
        heartbeatScheduler.start(interval: heartbeatInterval, tick: { [weak self, weak handle] in
            guard let self, let handle, self.socketHandle === handle else {
                self?.stopHeartbeat()
                return
            }
            let now = Date()
            if self.heartbeatMonitor.hasTimedOut(at: now) {
                throw ScarecrowBridgeClientError.unavailable("Local recorder heartbeat timed out.")
            }
            guard !self.heartbeatMonitor.awaitingResponse else { return }
            let requestID = UUID().uuidString
            self.heartbeatMonitor.markSent(requestID: requestID, at: now)
            try self.write(ScarecrowBridgeFrameParser.heartbeat(requestID: requestID), to: handle)
        }, onFailure: { [weak self, weak handle] error in
            guard let self, let handle else { return }
            self.heartbeatFailure = .unavailable(error.localizedDescription)
            self.stopHeartbeat()
            handle.closeFile()
        })
    }

    private func stopHeartbeat() {
        heartbeatScheduler.stop()
    }

    private func write(_ data: Data, to handle: FileHandle) throws {
        // All bridge writes are MainActor-isolated, including heartbeat writes,
        // so a frame can never interleave with a command or decision.
        try handle.write(contentsOf: data)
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
                if !buffer.isEmpty {
                    if let requestID = try ScarecrowBridgeFrameParser.pongRequestID(from: buffer) {
                        heartbeatMonitor.markPong(requestID: requestID, at: Date())
                    } else if let event = try ScarecrowBridgeFrameParser.parse(buffer) {
                        onEvent?(event)
                    }
                }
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
