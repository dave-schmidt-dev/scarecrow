import CryptoKit
import Darwin
@preconcurrency import Foundation
import Network
import ScarecrowShared

enum ScarecrowNearbyReceiverRuntime {
    enum DiagnosticBoundary: String, Sendable {
        case connectionReady = "connection_ready"
        case authenticatedHello = "authenticated_hello"
        case durableReceipt = "durable_receipt"
        case transfer
    }

    enum DiagnosticEvent: Sendable {
        case connectionReady
        case authenticatedHello
        case durableReceipt
        case failed(DiagnosticBoundary)
    }

    struct Diagnostic: Equatable, Sendable {
        let level: ScarecrowLogLevel
        let category: String
        let message: String
    }

    static func diagnostic(
        _ event: DiagnosticEvent,
        elapsedMilliseconds: UInt64
    ) -> Diagnostic {
        let level: ScarecrowLogLevel
        let boundary: DiagnosticBoundary
        let outcome: String
        switch event {
        case .connectionReady:
            level = .notice; boundary = .connectionReady; outcome = "succeeded"
        case .authenticatedHello:
            level = .notice; boundary = .authenticatedHello; outcome = "succeeded"
        case .durableReceipt:
            level = .notice; boundary = .durableReceipt; outcome = "sent"
        case .failed(let failedBoundary):
            level = .error; boundary = failedBoundary; outcome = "failed"
        }
        return .init(
            level: level,
            category: ScarecrowLogCategory.outbox,
            message: "boundary=\(boundary.rawValue) outcome=\(outcome) elapsed_ms=\(elapsedMilliseconds)")
    }

    static func awaitBoundedSend(
        timeout: TimeInterval,
        phase: String,
        queue: DispatchQueue,
        cancel: @escaping @Sendable () -> Void,
        start: @escaping @Sendable (@escaping @Sendable (Error?) -> Void) -> Void
    ) async throws {
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
            final class State: @unchecked Sendable {
                let lock = NSLock()
                var done = false
            }
            let state = State()
            let timer = DispatchWorkItem {
                if state.lock.withLock({ guard !state.done else { return false }; state.done = true; return true }) {
                    cancel()
                    continuation.resume(throwing: ScarecrowNearbyError.timeout(phase))
                }
            }
            start { error in
                guard state.lock.withLock({ guard !state.done else { return false }; state.done = true; return true }) else { return }
                timer.cancel()
                if let error {
                    _ = error
                    continuation.resume(throwing: ScarecrowNearbyError.invalidFrame("send failed"))
                } else {
                    continuation.resume()
                }
            }
            queue.asyncAfter(deadline: .now() + max(0.001, timeout), execute: timer)
        }
    }

    /// Hash-verified event bytes that fail canonical decoding fail the same
    /// way on every attempt, so the receiver must answer with a terminal
    /// rejection; a dropped connection reads as transport failure and the
    /// phone would retry the row forever. Returns the decode error, or nil
    /// when the events decode. A read failure still throws.
    static func eventsContentError(at url: URL) throws -> (any Error)? {
        let data = try Data(contentsOf: url, options: .mappedIfSafe)
        do {
            _ = try ScarecrowEventsAsset.decodeCanonicalJSONL(data)
            return nil
        } catch {
            return error
        }
    }

    static func receiptSendTimeout(
        deadline: inout ScarecrowNearbyTransferDeadline,
        now: Date = Date()
    ) throws -> TimeInterval {
        deadline.noteActivity(at: now)
        return try deadline.remaining(at: now, handshake: false)
    }
}

public final class ScarecrowNearbyReceiver: @unchecked Sendable {
    public typealias Status = @Sendable (ScarecrowNearbyReceiverEvent) -> Void
    public typealias Committed = @Sendable () -> Void

    private let pair: ScarecrowNearbyPairRecord
    private let identity: ScarecrowInstallIdentity
    private let committer: ScarecrowMacCanonicalCommitter
    private let quota: ScarecrowMacImportQuota
    private let queue = DispatchQueue(label: "com.zerodelta.scarecrow.nearby.receiver")
    private let onStatus: Status
    private let onCommitted: Committed
    private let lock = NSLock()
    private let connectionLimiter = ScarecrowNearbyConnectionLimiter()
    private var listener: NWListener?
    private var consumedNonces: Set<Data> = []
    private var activeConnections: [UUID: NWConnection] = [:]

    public init(
        pair: ScarecrowNearbyPairRecord,
        identity: ScarecrowInstallIdentity,
        committer: ScarecrowMacCanonicalCommitter,
        quota: ScarecrowMacImportQuota,
        onStatus: @escaping Status,
        onCommitted: @escaping Committed = {}
    ) {
        self.pair = pair
        self.identity = identity
        self.committer = committer
        self.quota = quota
        self.onStatus = onStatus
        self.onCommitted = onCommitted
    }

    /// Advertises only while the caller considers the foreground Mac eligible.
    public func start() throws {
        // Reclaim stages a crash stranded. This may run after a new transfer
        // creates its stage; the one-hour change gate keeps that stage.
        let committer = self.committer
        Task { await committer.sweepStaleNearbyStaging() }
        let parameters = try ScarecrowNearbyTLSProfile.parameters(
            psk: pair.psk,
            opaqueIdentity: pair.pskIdentity,
            server: true)
        let listener = try NWListener(using: parameters)
        listener.service = .init(name: nil, type: ScarecrowNearbyConstants.transferServiceType)
        listener.newConnectionHandler = { [weak self] connection in
            guard let self else { return }
            guard let token = try? self.connectionLimiter.acquire() else {
                connection.cancel()
                self.onStatus(.receiverBusy)
                return
            }
            self.lock.withLock { self.activeConnections[token] = connection }
            Task { await self.handle(connection, token: token) }
        }
        listener.stateUpdateHandler = { [weak self] state in
            switch state {
            case .ready: self?.onStatus(.listenerReady)
            case .failed(let error):
                ScarecrowLog.shared.error(
                    ScarecrowLogCategory.outbox, "nearby transfer listener failed: \(error.localizedDescription)")
                self?.onStatus(.listenerStopped)
            default: break
            }
        }
        self.listener = listener
        listener.start(queue: queue)
    }

    public func stop() {
        listener?.cancel()
        listener = nil
        let connections = lock.withLock { () -> [NWConnection] in
            defer { activeConnections.removeAll() }
            return Array(activeConnections.values)
        }
        connections.forEach { $0.cancel() }
        onStatus(.listenerPaused)
    }

    private func handle(_ connection: NWConnection, token: UUID) async {
        defer {
            connection.cancel()
            _ = lock.withLock { activeConnections.removeValue(forKey: token) }
            connectionLimiter.release(token)
        }
        var transferStage: URL?
        let attemptStartedAt = DispatchTime.now().uptimeNanoseconds
        var diagnosticStage: ScarecrowNearbyReceiverRuntime.DiagnosticBoundary = .connectionReady
        do {
            var deadline = ScarecrowNearbyTransferDeadline()
            try await ready(connection, timeout: deadline.remaining(handshake: true))
            log(.connectionReady, since: attemptStartedAt)
            diagnosticStage = .authenticatedHello
            try ScarecrowNearbyTLSProfile.validate(
                metadata: connection.metadata(definition: NWProtocolTLS.definition) as? NWProtocolTLS.Metadata)
            onStatus(.verifying)
            let helloFrame = try await receiveFrame(
                on: connection,
                timeout: deadline.remaining(handshake: true),
                timeoutPhase: "handshake")
            deadline.noteActivity()
            guard helloFrame.kind == .hello, helloFrame.sequence == 0 else {
                throw ScarecrowNearbyError.invalidFrame("missing phone hello")
            }
            let phoneHello = try JSONDecoder().decode(ScarecrowNearbyHello.self, from: helloFrame.payload)
            _ = try ScarecrowCanonicalSessionID.validate(phoneHello.sessionID)
            try lock.withLock {
                try phoneHello.validate(
                    pair: pair,
                    expectedRole: .phone,
                    expectedSessionID: phoneHello.sessionID,
                    expectedPeerNonce: Data(repeating: 0, count: 32),
                    consumedNonces: &consumedNonces)
            }
            guard phoneHello.transcriptDigest == pair.pairingTranscriptDigest else {
                throw ScarecrowNearbyError.identityMismatch
            }
            // The fully authenticated hello is the contact point. Keep only a
            // local, non-secret freshness hint for the Settings screen.
            ScarecrowNearbyContactStore.markSeen(pairID: pair.pairID)
            let localNonce = try ScarecrowSecureRandom.data(count: 32)
            let hello = try ScarecrowNearbyHello.make(
                role: .mac,
                identity: identity,
                pairID: pair.pairID,
                sessionID: phoneHello.sessionID,
                nonce: localNonce,
                peerNonce: phoneHello.nonce,
                transcriptDigest: pair.pairingTranscriptDigest)
            try await sendFrame(
                .init(kind: .hello, sequence: 0, payload: try encode(hello)),
                on: connection,
                timeout: deadline.remaining(handshake: true),
                timeoutPhase: "handshake")
            log(.authenticatedHello, since: attemptStartedAt)
            diagnosticStage = .transfer

            let headerFrame = try await receiveFrame(
                on: connection,
                timeout: deadline.remaining(handshake: false),
                timeoutPhase: "idle transfer")
            deadline.noteActivity()
            guard headerFrame.kind == .manifest, headerFrame.sequence == 1 else {
                throw ScarecrowNearbyError.invalidFrame("missing package header")
            }
            guard Int64(headerFrame.payload.count) <= ScarecrowNearbyConstants.maximumManifestBytes else {
                throw ScarecrowNearbyError.frameTooLarge(headerFrame.payload.count)
            }
            let header = try JSONDecoder().decode(ScarecrowNearbyPackageHeader.self, from: headerFrame.payload)
            try header.validate()
            guard header.sessionID == phoneHello.sessionID else { throw ScarecrowNearbyError.wrongSession }
            let made = try SessionManifestDocument.make(
                sessionID: header.sessionID,
                chunkSHA256: header.audioSHA256,
                chunkBytes: header.audioBytes,
                eventsSHA256: header.eventsSHA256,
                eventsBytes: header.eventsBytes,
                createdAt: header.createdAt)
            guard made.manifestDigest == header.manifestDigest else {
                throw ScarecrowNearbyError.integrityMismatch
            }
            // Disk admission before any byte is staged. A refusal closes the
            // connection, which the phone treats as retryable, never terminal.
            let reservation = try quota.reserve(audioBytes: header.audioBytes, eventsBytes: header.eventsBytes)
            defer { quota.release(reservation) }
            let stage = try await committer.createNearbyStagingDirectory()
            transferStage = stage
            let audioURL = stage.appendingPathComponent("audio.wav")
            // This is the immutable transport asset. The committer derives
            // transcript.jsonl only after the byte-identical sidecar is
            // validated and durably retained.
            let eventsURL = stage.appendingPathComponent("iphone_events.jsonl")
            let audio = try ScarecrowNearbyStagedWriter(
                url: audioURL,
                expectedBytes: header.audioBytes,
                expectedDigest: header.audioSHA256)
            let events = try header.eventsBytes.map { bytes in
                try ScarecrowNearbyStagedWriter(
                    url: eventsURL,
                    expectedBytes: bytes,
                    expectedDigest: header.eventsSHA256!)
            }
            onStatus(.receiving)
            var sequence = 2
            var receivingAudio = false
            while true {
                guard sequence < ScarecrowNearbyConstants.maximumTransferFrames else {
                    throw ScarecrowNearbyError.invalidFrame("too many transfer frames")
                }
                let frame = try await receiveFrame(
                    on: connection,
                    timeout: deadline.remaining(handshake: false),
                    timeoutPhase: "idle transfer")
                deadline.noteActivity()
                guard frame.sequence == sequence else {
                    throw ScarecrowNearbyError.invalidFrame("sequence mismatch")
                }
                sequence += 1
                switch frame.kind {
                case .events:
                    guard !receivingAudio, let events else {
                        throw ScarecrowNearbyError.invalidFrame("unexpected events frame")
                    }
                    try events.append(frame.payload)
                case .audio:
                    receivingAudio = true
                    try audio.append(frame.payload)
                case .packageEnd:
                    let end = try JSONDecoder().decode(ScarecrowNearbyTransferEnd.self, from: frame.payload)
                    try end.validate(against: header, nextSequence: sequence)
                    try audio.finalize()
                    try events?.finalize()
                    if events != nil,
                       let contentError = try ScarecrowNearbyReceiverRuntime.eventsContentError(at: eventsURL) {
                        let reason = "The received events failed canonical validation"
                        try await rejectContent(
                            sessionID: header.sessionID, reason: reason, detail: String(describing: contentError),
                            sequence: sequence, on: connection, deadline: &deadline)
                        try? FileManager.default.removeItem(at: stage)
                        transferStage = nil
                        onStatus(.rejected(reason: reason))
                        return
                    }
                    let committed = try await committer.commitStaged(
                        .init(
                            document: made.document,
                            manifestDigest: made.manifestDigest,
                            audioURL: audioURL,
                            eventsURL: events == nil ? nil : eventsURL),
                        onProgress: { [onStatus] progress in onStatus(.committing(progress.message)) })
                    guard committed.disposition != .quarantined,
                          let receipt = committed.receipt else {
                        let reason = "The received package failed canonical validation"
                        try await rejectContent(
                            sessionID: header.sessionID, reason: reason, detail: nil,
                            sequence: sequence, on: connection, deadline: &deadline)
                        try? FileManager.default.removeItem(at: stage)
                        transferStage = nil
                        onStatus(.rejected(reason: reason))
                        return
                    }
                    let receiptData = try receipt.canonicalData()
                    let envelope = ScarecrowNearbyReceiptEnvelope(
                        sessionID: receipt.sessionID,
                        receiptDigest: try receipt.receiptDigest(),
                        receipt: receiptData)
                    try await sendFrame(
                        .init(kind: .receipt, sequence: sequence, payload: try encode(envelope)),
                        on: connection,
                        timeout: ScarecrowNearbyReceiverRuntime.receiptSendTimeout(deadline: &deadline),
                        timeoutPhase: "idle transfer")
                    log(.durableReceipt, since: attemptStartedAt)
                    try? FileManager.default.removeItem(at: stage)
                    transferStage = nil
                    onStatus(.committed)
                    onCommitted()
                    return
                default:
                    throw ScarecrowNearbyError.invalidFrame("unexpected package frame")
                }
            }
        } catch {
            if let transferStage { try? FileManager.default.removeItem(at: transferStage) }
            log(.failed(diagnosticStage), since: attemptStartedAt)
            ScarecrowLog.shared.error(
                ScarecrowLogCategory.outbox,
                "nearby transfer failed boundary=\(diagnosticStage.rawValue) error=\(error.localizedDescription)")
            onStatus(.failed(error: error.localizedDescription))
        }
    }

    /// Sends the terminal content rejection the phone treats as final.
    private func rejectContent(
        sessionID: String,
        reason: String,
        detail: String?,
        sequence: Int,
        on connection: NWConnection,
        deadline: inout ScarecrowNearbyTransferDeadline
    ) async throws {
        ScarecrowLog.shared.warning(
            ScarecrowLogCategory.outbox,
            "nearby transfer rejected session=\(sessionID) reason=\(reason)" + (detail.map { " error=\($0)" } ?? ""))
        let failure = ScarecrowNearbyFailureEnvelope(sessionID: sessionID, disposition: .contentInvalid, message: reason)
        try await sendFrame(
            .init(kind: .error, sequence: sequence, payload: try encode(failure)),
            on: connection,
            timeout: ScarecrowNearbyReceiverRuntime.receiptSendTimeout(deadline: &deadline),
            timeoutPhase: "terminal failure send")
    }

    private func log(_ event: ScarecrowNearbyReceiverRuntime.DiagnosticEvent, since startedAt: UInt64) {
        let diagnostic = ScarecrowNearbyReceiverRuntime.diagnostic(
            event,
            elapsedMilliseconds: Self.elapsedMilliseconds(since: startedAt))
        ScarecrowLog.shared.log(diagnostic.level, diagnostic.category, diagnostic.message)
    }

    private static func elapsedMilliseconds(since startedAt: UInt64) -> UInt64 {
        (DispatchTime.now().uptimeNanoseconds - startedAt) / 1_000_000
    }

    private func ready(_ connection: NWConnection, timeout: TimeInterval) async throws {
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
            final class State: @unchecked Sendable { let lock = NSLock(); var done = false }
            let state = State()
            let timer = DispatchWorkItem {
                if state.lock.withLock({ guard !state.done else { return false }; state.done = true; return true }) {
                    connection.cancel()
                    continuation.resume(throwing: ScarecrowNearbyError.timeout("handshake"))
                }
            }
            connection.stateUpdateHandler = { value in
                switch value {
                case .ready:
                    if state.lock.withLock({ guard !state.done else { return false }; state.done = true; return true }) {
                        timer.cancel(); continuation.resume()
                    }
                case .failed, .cancelled:
                    if state.lock.withLock({ guard !state.done else { return false }; state.done = true; return true }) {
                        timer.cancel(); continuation.resume(throwing: ScarecrowNearbyError.invalidFrame("connection failed"))
                    }
                default: break
                }
            }
            connection.start(queue: queue)
            queue.asyncAfter(deadline: .now() + timeout, execute: timer)
        }
    }

    private func sendFrame(
        _ frame: ScarecrowNearbyFrame,
        on connection: NWConnection,
        timeout: TimeInterval,
        timeoutPhase: String
    ) async throws {
        let data = try ScarecrowNearbyFrameCodec.encode(frame)
        try await ScarecrowNearbyReceiverRuntime.awaitBoundedSend(
            timeout: timeout,
            phase: timeoutPhase,
            queue: queue,
            cancel: { connection.cancel() },
            start: { completion in
                connection.send(content: data, completion: .contentProcessed(completion))
            })
    }

    private func receiveFrame(
        on connection: NWConnection,
        timeout: TimeInterval,
        timeoutPhase: String
    ) async throws -> ScarecrowNearbyFrame {
        let expires = Date().addingTimeInterval(timeout)
        let prefix = try await receiveExact(4, on: connection, expires: expires, timeoutPhase: timeoutPhase)
        let length = prefix.reduce(UInt32(0)) { ($0 << 8) | UInt32($1) }
        guard length <= UInt32(ScarecrowNearbyConstants.maximumFrameBytes) else {
            throw ScarecrowNearbyError.frameTooLarge(Int(length))
        }
        return try ScarecrowNearbyFrameCodec.decode(prefix + (try await receiveExact(
            Int(length), on: connection, expires: expires, timeoutPhase: timeoutPhase)))
    }

    private func receiveExact(
        _ count: Int,
        on connection: NWConnection,
        expires: Date,
        timeoutPhase: String
    ) async throws -> Data {
        var result = Data()
        while result.count < count {
            let remaining = count - result.count
            let chunk: Data = try await withCheckedThrowingContinuation { continuation in
                final class State: @unchecked Sendable { let lock = NSLock(); var done = false }
                let state = State()
                let timer = DispatchWorkItem {
                    if state.lock.withLock({ guard !state.done else { return false }; state.done = true; return true }) {
                        connection.cancel()
                        continuation.resume(throwing: ScarecrowNearbyError.timeout(timeoutPhase))
                    }
                }
                connection.receive(minimumIncompleteLength: 1, maximumLength: remaining) { data, _, complete, error in
                    guard state.lock.withLock({ guard !state.done else { return false }; state.done = true; return true }) else { return }
                    timer.cancel()
                    if let data, !data.isEmpty { continuation.resume(returning: data) }
                    else if complete || error != nil { continuation.resume(throwing: ScarecrowNearbyError.invalidFrame("connection closed")) }
                    else { continuation.resume(throwing: ScarecrowNearbyError.invalidFrame("empty receive")) }
                }
                queue.asyncAfter(deadline: .now() + max(0.001, expires.timeIntervalSinceNow), execute: timer)
            }
            result.append(chunk)
        }
        return result
    }

    private func encode<T: Encodable>(_ value: T) throws -> Data {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        return try encoder.encode(value)
    }
}

private final class ScarecrowNearbyStagedWriter {
    private let descriptor: Int32
    private let expectedBytes: Int64
    private let expectedDigest: String
    private var byteCount: Int64 = 0
    private var hasher = SHA256()
    private var finalized = false

    init(url: URL, expectedBytes: Int64, expectedDigest: String) throws {
        guard expectedBytes >= 0 else { throw ScarecrowNearbyError.integrityMismatch }
        descriptor = open(url.path, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, S_IRUSR | S_IWUSR)
        guard descriptor >= 0 else { throw ScarecrowNearbyError.integrityMismatch }
        self.expectedBytes = expectedBytes
        self.expectedDigest = expectedDigest
    }

    deinit { if !finalized { close(descriptor) } }

    func append(_ data: Data) throws {
        guard !finalized, !data.isEmpty,
              byteCount <= expectedBytes - Int64(data.count) else {
            throw ScarecrowNearbyError.integrityMismatch
        }
        try data.withUnsafeBytes { rawBuffer in
            guard let base = rawBuffer.baseAddress else { return }
            var offset = 0
            while offset < rawBuffer.count {
                let written = Darwin.write(descriptor, base.advanced(by: offset), rawBuffer.count - offset)
                guard written > 0 else { throw ScarecrowNearbyError.integrityMismatch }
                offset += written
            }
        }
        byteCount += Int64(data.count)
        hasher.update(data: data)
    }

    func finalize() throws {
        guard !finalized, byteCount == expectedBytes else { throw ScarecrowNearbyError.integrityMismatch }
        let actual = hasher.finalize().map { String(format: "%02x", $0) }.joined()
        guard actual == expectedDigest, fsync(descriptor) == 0 else {
            throw ScarecrowNearbyError.integrityMismatch
        }
        guard close(descriptor) == 0 else { throw ScarecrowNearbyError.integrityMismatch }
        finalized = true
    }
}
