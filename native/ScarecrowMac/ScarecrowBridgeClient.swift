import Darwin
import Foundation
import ScarecrowShared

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
                let stdout = Pipe()
                let stderr = Pipe()
                let diagnostics = ScarecrowBridgeStartupDiagnostics(
                    stdout: stdout.fileHandleForReading,
                    stderr: stderr.fileHandleForReading)
                process.executableURL = URL(fileURLWithPath: executable)
                process.arguments = arguments
                process.environment = environment
                process.standardInput = FileHandle.nullDevice
                process.standardOutput = stdout
                process.standardError = stderr
                process.terminationHandler = { _ in diagnostics.finish() }
                do {
                    try process.run()
                    diagnostics.start()
                    return ScarecrowBridgeProcess(process, diagnostics: diagnostics)
                } catch {
                    diagnostics.close()
                    throw error
                }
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
    // Retains both nonblocking readers for the full lifetime of this owned Process.
    private let diagnostics: ScarecrowBridgeStartupDiagnostics
    init(_ process: Process, diagnostics: ScarecrowBridgeStartupDiagnostics) {
        self.process = process
        self.diagnostics = diagnostics
    }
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
                response.message ?? response.errorCode ?? "The recorder rejected this action.",
                code: response.errorCode))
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
public final class ScarecrowBridgeClient: ScarecrowBridgeServing, ScarecrowComponentCommandServing {
    private let componentTransport = ScarecrowBridgeComponentTransportState()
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
    private let documentAwaiter = ScarecrowBridgeDocumentResponseAwaiter()
    private var documentListeners: [UUID: @Sendable (ScarecrowRecordingDocumentResponse) -> Void] = [:]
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
        componentTransport.reset()
        documentCapability = nil
        documentNegotiation = nil
        generation += 1
        supervisionTask?.cancel()
        supervisionTask = nil
        transport?.close()
        transport = nil
        responseAwaiter.failAll(ScarecrowBridgeClientError.unavailable("Local recorder disconnected before confirming the action."))
        documentAwaiter.failAll(ScarecrowBridgeClientError.unavailable("Local recorder disconnected before confirming the action."))
        if let child = process {
            process = nil
            let sleep = dependencies.sleep
            pendingReap = Task { await Self.reap(child, sleep: sleep) }
        }
        onConnectionState?(.disconnected)
        componentTransport.publish(.disconnected)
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

    public func subscribeDocumentEvents(
        _ handler: @escaping @Sendable (ScarecrowRecordingDocumentResponse) -> Void
    ) -> ScarecrowBridgeCancellable {
        let id = UUID()
        documentListeners[id] = handler
        return ScarecrowBridgeAnyCancellable { [weak self] in
            Task { @MainActor in
                self?.documentListeners.removeValue(forKey: id)
            }
        }
    }

    private var documentCapability: Bool?
    private var documentNegotiation: (version: Int, epoch: String)?

    public func sendDocumentCommand(
        name: String,
        payload: [String: Any],
        requestID: String = UUID().uuidString
    ) async throws -> ScarecrowRecordingDocumentResponse {
        guard let transport else { throw ScarecrowBridgeClientError.unavailable("Local recorder is disconnected.") }
        guard let documentCapability else { throw ScarecrowBridgeClientError.unavailable("Recorder capabilities are not confirmed.") }
        guard documentCapability else { throw ScarecrowBridgeClientError.unsupportedDocuments }
        guard let negotiation = documentNegotiation else { throw ScarecrowBridgeClientError.unsupportedDocuments }
        let frame = try ScarecrowBridgeFrameParser.documentCommand(name, payload: payload, requestID: requestID, negotiation: negotiation)
        return try await documentAwaiter.wait(
            requestID: requestID,
            command: name,
            timeout: max(responseTimeout, 10.0)
        ) {
            try transport.write(frame)
        }
    }

    public func subscribeComponentConnectionStates(
        _ handler: @escaping @MainActor (ScarecrowBridgeConnectionState) -> Void
    ) -> ScarecrowBridgeCancellable { componentTransport.subscribe(handler) }

    public func sendComponentCommand(name: String, payload: [String: Any], requestID: String,
                                     timeout: TimeInterval) async throws -> ScarecrowRecordingDocumentResponse {
        guard let transport else { throw ScarecrowBridgeClientError.unavailable("Local recorder is disconnected.") }
        return try await componentTransport.send(name: name, payload: payload, requestID: requestID,
                                                  timeout: timeout) { try transport.write($0) }
    }

    private func supervise(generation expectedGeneration: Int) async {
        for attempt in 0...maximumRestarts {
            guard generation == expectedGeneration, !Task.isCancelled else { return }
            let startedAt = dependencies.now()
            onConnectionState?(attempt == 0 ? .connecting : .restarting(attempt: attempt))
            componentTransport.publish(attempt == 0 ? .connecting : .restarting(attempt: attempt))
            do {
                let child = try launchChild(startedAt: startedAt)
                process = child
                let (connectedTransport, acknowledgement) = try await openOwnedSocket(child: child, startedAt: startedAt)
                transport = connectedTransport
                guard child.isRunning else {
                    throw lifecycle(.acknowledgement, .childExitedBeforeAcknowledgement, child: child, startedAt: startedAt)
                }
                guard generation == expectedGeneration, !Task.isCancelled else { return }
                documentNegotiation = ScarecrowBridgeFrameParser.documentNegotiation(from: acknowledgement)
                documentCapability = ScarecrowBridgeFrameParser.capabilities(fromHelloAcknowledgement: acknowledgement).contains("recording_documents")
                componentTransport.negotiated(Set(ScarecrowBridgeFrameParser.capabilities(fromHelloAcknowledgement: acknowledgement)))
                onConnectionState?(.connected)
                ScarecrowLog.shared.info(
                    ScarecrowLogCategory.bridge,
                    "recorder_startup phase=client_ready")
                componentTransport.publish(.connected)
                onEvent?(.init(
                    name: "capabilities", state: nil, text: nil, source: nil,
                    micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
                    capabilities: ScarecrowBridgeFrameParser.capabilities(fromHelloAcknowledgement: acknowledgement)))
                try await monitorConnection(connectedTransport, child: child, startedAt: startedAt)
            } catch {
                componentTransport.reset()
                responseAwaiter.failAll(ScarecrowBridgeClientError.unavailable(
                    "Local recorder disconnected before confirming the action."))
                documentAwaiter.failAll(ScarecrowBridgeClientError.unavailable(
                    "Local recorder disconnected before confirming the action."))
                transport?.close()
                transport = nil
                documentCapability = nil
                documentNegotiation = nil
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
                    componentTransport.publish(.degraded(terminal.presentation))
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
        if let response = try? ScarecrowBridgeFrameParser.parseDocumentResponse(frame),
           ScarecrowBridgeComponentTransportState.commands.contains(response.command) {
            guard frame.count <= 65_536 else { throw ScarecrowBridgeClientError.invalidFrame }
            _ = componentTransport.awaiter.resolve(response)
            return true
        }
        if let docResponse = try? ScarecrowBridgeFrameParser.parseDocumentResponse(frame),
           ScarecrowBridgeFrameParser.documentCommands.contains(docResponse.command) {
            _ = documentAwaiter.resolve(docResponse)
            for listener in documentListeners.values {
                listener(docResponse)
            }
            return true
        }
        var parsed = false
        var matchedResponse = false
        if let response = try ScarecrowBridgeFrameParser.response(from: frame) {
            matchedResponse = responseAwaiter.resolve(response)
            parsed = true
        }
        if let event = try ScarecrowBridgeFrameParser.parse(frame) {
            // Capture state belongs only to the send that registered this reply.
            // Late or duplicate frames must not enter another VM request's stage.
            if !matchedResponse && (event.responseCommand == "capture_snapshot"
                || event.responseCommand == "capture_preferences_update") {
                return parsed
            }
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
