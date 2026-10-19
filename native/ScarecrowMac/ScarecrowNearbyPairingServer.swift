@preconcurrency import Foundation
import Network
import ScarecrowShared

/// The pairing server's single slot. An admitted peer must finish the
/// unauthenticated commit and reveal exchange within a short handshake lease;
/// once its commitment verifies, the lease extends to the window end, so only
/// the human code check is bounded by the window. A silent peer therefore
/// cannot hold the only slot for the whole window.
struct ScarecrowNearbyPairingSlot: Equatable {
    private(set) var holder: ObjectIdentifier?
    private(set) var leaseDeadline: Date?

    /// Admits `id` while the window is open and the slot is free or its lease lapsed.
    mutating func admit(
        _ id: ObjectIdentifier, now: Date, window: Date?, handshake: TimeInterval
    ) -> Bool {
        guard let window, window > now else { return false }
        if holder != nil, let leaseDeadline, leaseDeadline > now { return false }
        holder = id
        leaseDeadline = min(window, now.addingTimeInterval(max(0.001, handshake)))
        return true
    }

    /// Extends the current holder's unexpired lease to the window end.
    mutating func extend(_ id: ObjectIdentifier, now: Date, window: Date?) -> Bool {
        guard !isExpired(id, now: now), let window, window > now else { return false }
        leaseDeadline = window
        return true
    }

    func lease(for id: ObjectIdentifier) -> Date? { holder == id ? leaseDeadline : nil }

    /// True when `id` no longer holds the slot or its lease has lapsed.
    func isExpired(_ id: ObjectIdentifier, now: Date) -> Bool {
        guard holder == id, let leaseDeadline else { return true }
        return leaseDeadline <= now
    }

    mutating func release(_ id: ObjectIdentifier) {
        guard holder == id else { return }
        holder = nil
        leaseDeadline = nil
    }
}

/// Finite, user-started Bonjour pairing window. Pairing uses ephemeral ECDH;
/// the displayed SAS authenticates the exchange but is never used as a key.
public final class ScarecrowNearbyPairingServer: @unchecked Sendable {
    public typealias Approval = @MainActor @Sendable (String) async -> Bool
    public typealias Paired = @MainActor @Sendable (ScarecrowNearbyPairRecord) -> Void

    private let keychain: ScarecrowNearbyKeychain
    private let queue = DispatchQueue(label: "com.zerodelta.scarecrow.nearby.pairing-server")
    private let lock = NSLock()
    private var listener: NWListener?
    private var expiry: DispatchWorkItem?
    private var deadline: Date?
    private var slot = ScarecrowNearbyPairingSlot()
    private var activeConnections: [ObjectIdentifier: NWConnection] = [:]
    private let handshakeTimeout: TimeInterval

    public init(
        keychain: ScarecrowNearbyKeychain,
        handshakeTimeout: TimeInterval = ScarecrowNearbyConstants.handshakeTimeout
    ) {
        self.keychain = keychain
        self.handshakeTimeout = handshakeTimeout
    }

    public func start(
        duration: TimeInterval = ScarecrowNearbyConstants.pairingWindow,
        onStatus: @MainActor @Sendable @escaping (String) -> Void,
        approval: @escaping Approval,
        onPaired: @escaping Paired
    ) throws {
        stop()
        let listener = try NWListener(using: ScarecrowNearbyParameters.pairing())
        listener.service = .init(name: nil, type: ScarecrowNearbyConstants.pairingServiceType)
        listener.newConnectionHandler = { [weak self] connection in
            guard let self else { return }
            Task { await self.handle(connection, approval: approval, onStatus: onStatus, onPaired: onPaired) }
        }
        listener.stateUpdateHandler = { state in
            Task { @MainActor in
                switch state {
                case .ready: onStatus("Pairing window open for two minutes")
                case .failed: onStatus("Nearby pairing unavailable")
                default: break
                }
            }
        }
        let expiry = DispatchWorkItem { [weak self] in
            self?.stop()
            Task { @MainActor in onStatus("Pairing window expired") }
        }
        lock.withLock {
            self.listener = listener
            self.expiry = expiry
            self.deadline = Date().addingTimeInterval(max(1, duration))
        }
        listener.start(queue: queue)
        queue.asyncAfter(deadline: .now() + max(1, duration), execute: expiry)
    }

    public func stop() {
        let state = lock.withLock { () -> (NWListener?, DispatchWorkItem?, [NWConnection]) in
            defer {
                listener = nil; expiry = nil; deadline = nil
                slot = .init(); activeConnections.removeAll()
            }
            return (listener, expiry, Array(activeConnections.values))
        }
        state.1?.cancel(); state.0?.cancel(); state.2.forEach { $0.cancel() }
    }

    private func handle(
        _ connection: NWConnection,
        approval: @escaping Approval,
        onStatus: @MainActor @Sendable @escaping (String) -> Void,
        onPaired: @escaping Paired
    ) async {
        let identifier = ObjectIdentifier(connection)
        let admitted = lock.withLock { () -> Bool in
            guard slot.admit(identifier, now: Date(), window: deadline, handshake: handshakeTimeout) else {
                return false
            }
            activeConnections[identifier] = connection
            return true
        }
        guard admitted else { connection.cancel(); return }
        armLeaseTimer(identifier, connection: connection)
        defer {
            connection.cancel()
            lock.withLock {
                activeConnections.removeValue(forKey: identifier)
                slot.release(identifier)
            }
        }
        do {
            try await ready(connection)
            try requireOpenWindow()
            let commitmentFrame = try await receive(on: connection)
            try requireOpenWindow()
            guard commitmentFrame.kind == .pairingCommit, commitmentFrame.sequence == 0 else {
                throw ScarecrowNearbyError.pairingProtocolMismatch
            }
            let commitment = try JSONDecoder().decode(
                ScarecrowNearbyPairingCommitment.self,
                from: commitmentFrame.payload)
            try commitment.validate()
            let identity = try keychain.loadOrCreateIdentity()
            let localDisplayName = ScarecrowNearbyPairingOffer.normalizedDisplayName(
                Host.current().localizedName)
                ?? ScarecrowNearbyPairingOffer.normalizedDisplayName(ProcessInfo.processInfo.hostName)
            let session = try ScarecrowNearbyPairingSession(
                role: .mac,
                identity: identity,
                displayName: localDisplayName)
            try await send(.init(kind: .pairingOffer, sequence: 0, payload: try encode(session.offer)), on: connection)
            let phoneFrame = try await receive(on: connection)
            try requireOpenWindow()
            guard phoneFrame.kind == .pairingOffer, phoneFrame.sequence == 1 else {
                throw ScarecrowNearbyError.pairingProtocolMismatch
            }
            try commitment.verify(reveal: phoneFrame.payload)
            let phone = try JSONDecoder().decode(ScarecrowNearbyPairingOffer.self, from: phoneFrame.payload)
            try phone.validateVersion()
            guard phone.role == .phone else { throw ScarecrowNearbyError.wrongRole }
            // The verified reveal ends the unauthenticated exchange; the human
            // code check may now use the rest of the window.
            guard lock.withLock({ slot.extend(identifier, now: Date(), window: deadline) }) else {
                throw ScarecrowNearbyError.pairingExpired
            }
            armLeaseTimer(identifier, connection: connection)
            let transcript = try session.transcript(with: phone)
            await onStatus("Confirm this code on iPhone")
            guard await approval(transcript.shortCode) else {
                try? await send(.init(kind: .pairingDenied, sequence: 2, payload: Data()), on: connection)
                throw ScarecrowNearbyError.pairingDenied
            }
            try requireOpenWindow()
            let phoneConfirmationFrame = try await receive(on: connection)
            try requireOpenWindow()
            guard phoneConfirmationFrame.kind == .pairingConfirm,
                  phoneConfirmationFrame.sequence == 2 else { throw ScarecrowNearbyError.pairingDenied }
            try session.validateConfirmation(
                JSONDecoder().decode(ScarecrowNearbyPairingConfirmation.self, from: phoneConfirmationFrame.payload),
                from: phone)
            let macConfirmation = try session.confirmation(for: phone, role: .mac)
            try await send(.init(kind: .pairingConfirm, sequence: 2, payload: try encode(macConfirmation)), on: connection)

            let material = try ScarecrowNearbyPairingMaterial.make(transcriptDigest: transcript.digest)
            let sealed = try session.sealMaterial(material, for: phone)
            try requireOpenWindow()
            try await send(.init(kind: .pairingRecord, sequence: 3, payload: sealed), on: connection)
            let pair = try material.pairRecord(for: phone)
            try keychain.savePair(pair)
            stop()
            await onPaired(pair)
            await onStatus("Paired with this iPhone")
        } catch {
            let leaseLapsed = lock.withLock {
                (deadline.map { $0 > Date() } ?? false) && slot.isExpired(identifier, now: Date())
            }
            await onStatus(leaseLapsed ? "Pairing attempt timed out; try again" : error.localizedDescription)
        }
    }

    /// Cancels `connection` once its slot lease lapses, which fails any pending
    /// ready, receive or send and frees the slot. A later extension re-arms it.
    private func armLeaseTimer(_ identifier: ObjectIdentifier, connection: NWConnection) {
        guard let lease = lock.withLock({ slot.lease(for: identifier) }) else {
            connection.cancel()
            return
        }
        let timer = DispatchWorkItem { [weak self] in
            guard let self else { return }
            let (expired, current) = self.lock.withLock {
                (self.slot.isExpired(identifier, now: Date()), self.slot.lease(for: identifier))
            }
            if expired {
                connection.cancel()
            } else if current == lease {
                // Fired a hair early; an extension re-arms its own timer.
                self.armLeaseTimer(identifier, connection: connection)
            }
        }
        queue.asyncAfter(deadline: .now() + max(0, lease.timeIntervalSinceNow), execute: timer)
    }

    private func requireOpenWindow() throws {
        guard lock.withLock({ deadline.map { $0 > Date() } ?? false }) else {
            throw ScarecrowNearbyError.pairingExpired
        }
    }

    private func ready(_ connection: NWConnection) async throws {
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
            final class State: @unchecked Sendable { let lock = NSLock(); var done = false }
            let state = State()
            connection.stateUpdateHandler = { value in
                switch value {
                case .ready:
                    if state.lock.withLock({ guard !state.done else { return false }; state.done = true; return true }) { continuation.resume() }
                case .failed, .cancelled:
                    if state.lock.withLock({ guard !state.done else { return false }; state.done = true; return true }) {
                        continuation.resume(throwing: ScarecrowNearbyError.pairingDenied)
                    }
                default: break
                }
            }
            connection.start(queue: queue)
        }
    }

    private func send(_ frame: ScarecrowNearbyFrame, on connection: NWConnection) async throws {
        let data = try ScarecrowNearbyFrameCodec.encode(frame)
        try await withCheckedThrowingContinuation { continuation in
            connection.send(content: data, completion: .contentProcessed { error in
                error == nil ? continuation.resume() : continuation.resume(throwing: ScarecrowNearbyError.pairingDenied)
            })
        }
    }

    private func receive(on connection: NWConnection) async throws -> ScarecrowNearbyFrame {
        let prefix = try await receiveExact(4, on: connection)
        let length = prefix.reduce(UInt32(0)) { ($0 << 8) | UInt32($1) }
        guard length <= UInt32(ScarecrowNearbyConstants.maximumFrameBytes) else {
            throw ScarecrowNearbyError.frameTooLarge(Int(length))
        }
        return try ScarecrowNearbyFrameCodec.decode(prefix + (try await receiveExact(Int(length), on: connection)))
    }

    private func receiveExact(_ count: Int, on connection: NWConnection) async throws -> Data {
        var result = Data()
        while result.count < count {
            let chunk: Data = try await withCheckedThrowingContinuation { continuation in
                connection.receive(minimumIncompleteLength: 1, maximumLength: count - result.count) { data, _, complete, error in
                    if let data, !data.isEmpty { continuation.resume(returning: data) }
                    else if complete || error != nil { continuation.resume(throwing: ScarecrowNearbyError.pairingDenied) }
                    else { continuation.resume(throwing: ScarecrowNearbyError.invalidFrame("empty pairing receive")) }
                }
            }
            result.append(chunk)
        }
        return result
    }

    private func encode<T: Encodable>(_ value: T) throws -> Data {
        let encoder = JSONEncoder(); encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        return try encoder.encode(value)
    }
}
