import CryptoKit
import Darwin
@preconcurrency import Foundation
import Network
import ScarecrowShared

enum ScarecrowNearbyClientDeadline {
    static func interval(
        expiresAt: Date,
        idle: TimeInterval? = nil,
        now: Date = Date()
    ) -> TimeInterval {
        let remaining = max(0, expiresAt.timeIntervalSince(now))
        return idle.map { min(max(0, $0), remaining) } ?? remaining
    }
}

public protocol ScarecrowNearbySending: Sendable {
    func send(
        record: ScarecrowOutboxRecord,
        packageDirectory: URL,
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws -> ScarecrowNearbyReceiptEnvelope
}

public protocol ScarecrowNearbyEndpointDiscovering: Sendable {
    func discoverTransferEndpoint(
        timeout: TimeInterval,
        onStatus: @Sendable @escaping (String) -> Void
    ) async throws -> NWEndpoint
}

/// User-started Bonjour pairing client. Constructing this type does not browse;
/// the Local Network prompt can only be reached from `pair`, after the UI tap.
public protocol ScarecrowNearbyPairing: Sendable {
    func pair(
        displayName: String?,
        timeout: TimeInterval,
        onStatus: @MainActor @Sendable @escaping (String) -> Void,
        approval: @MainActor @Sendable @escaping (String) async -> Bool
    ) async throws -> ScarecrowNearbyPairRecord
}

public final class ScarecrowNearbyPairingClient: ScarecrowNearbyPairing, @unchecked Sendable {
    public typealias Approval = @MainActor @Sendable (String) async -> Bool

    private let keychain: ScarecrowNearbyKeychain
    private let queue = DispatchQueue(label: "com.zerodelta.scarecrow.nearby.pairing-client")

    public init(keychain: ScarecrowNearbyKeychain) { self.keychain = keychain }

    public func pair(
        displayName: String?,
        timeout: TimeInterval = ScarecrowNearbyConstants.pairingWindow,
        onStatus: @MainActor @Sendable @escaping (String) -> Void,
        approval: @escaping Approval
    ) async throws -> ScarecrowNearbyPairRecord {
        await onStatus("Discovering a Mac in pairing mode")
        let endpoint = try await discover(timeout: timeout)
        let expiresAt = Date().addingTimeInterval(max(1, timeout))
        let connection = NWConnection(to: endpoint, using: ScarecrowNearbyParameters.pairing())
        defer { connection.cancel() }
        try await ready(connection, expiresAt: expiresAt)

        let identity = try keychain.loadOrCreateIdentity()
        let session = try ScarecrowNearbyPairingSession(
            role: .phone,
            identity: identity,
            displayName: displayName)
        let phoneOfferBytes = try ScarecrowNearbyPairingOffer.canonicalBytes(session.offer)
        let commitment = try ScarecrowNearbyPairingCommitment(offerBytes: phoneOfferBytes)
        try await send(.init(kind: .pairingCommit, sequence: 0, payload: try encode(commitment)), on: connection, expiresAt: expiresAt)
        let offerFrame = try await receive(on: connection, expiresAt: expiresAt)
        guard offerFrame.kind == .pairingOffer, offerFrame.sequence == 0 else {
            await onStatus(ScarecrowNearbyError.pairingProtocolMismatch.localizedDescription)
            throw ScarecrowNearbyError.pairingProtocolMismatch
        }
        let peer = try JSONDecoder().decode(ScarecrowNearbyPairingOffer.self, from: offerFrame.payload)
        do {
            try peer.validateVersion()
        } catch {
            await onStatus(error.localizedDescription)
            throw error
        }
        guard peer.role == .mac else { throw ScarecrowNearbyError.wrongRole }
        try await send(.init(kind: .pairingOffer, sequence: 1, payload: phoneOfferBytes), on: connection, expiresAt: expiresAt)
        let transcript = try session.transcript(with: peer)
        await onStatus("Confirm the code shown on both devices")
        guard try await approve(transcript.shortCode, approval: approval, expiresAt: expiresAt) else {
            try? await send(.init(kind: .pairingDenied, sequence: 2, payload: Data()), on: connection, expiresAt: expiresAt)
            throw ScarecrowNearbyError.pairingDenied
        }
        let localConfirmation = try session.confirmation(for: peer, role: .phone)
        try await send(.init(
            kind: .pairingConfirm,
            sequence: 2,
            payload: try encode(localConfirmation)), on: connection, expiresAt: expiresAt)
        let confirmationFrame = try await receive(on: connection, expiresAt: expiresAt)
        guard confirmationFrame.kind == .pairingConfirm, confirmationFrame.sequence == 2 else {
            throw ScarecrowNearbyError.pairingDenied
        }
        try session.validateConfirmation(
            JSONDecoder().decode(ScarecrowNearbyPairingConfirmation.self, from: confirmationFrame.payload),
            from: peer)
        let materialFrame = try await receive(on: connection, expiresAt: expiresAt)
        guard materialFrame.kind == .pairingRecord, materialFrame.sequence == 3 else {
            throw ScarecrowNearbyError.invalidFrame("missing encrypted pairing material")
        }
        let material = try session.openMaterial(materialFrame.payload, from: peer)
        let pair = try material.pairRecord(for: peer)
        try keychain.savePair(pair)
        await onStatus("Paired with this Mac")
        return pair
    }

    private func discover(timeout: TimeInterval) async throws -> NWEndpoint {
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<NWEndpoint, Error>) in
            final class State: @unchecked Sendable {
                let lock = NSLock(); var finished = false; var browser: NWBrowser?
            }
            let state = State()
            let browser = NWBrowser(
                for: .bonjour(type: ScarecrowNearbyConstants.pairingServiceType, domain: nil),
                using: ScarecrowNearbyParameters.pairing())
            state.browser = browser
            let deadline = DispatchWorkItem {
                if state.lock.withLock({ guard !state.finished else { return false }; state.finished = true; return true }) {
                    browser.cancel()
                    continuation.resume(throwing: ScarecrowNearbyError.pairingExpired)
                }
            }
            browser.stateUpdateHandler = { value in
                if case .failed = value,
                   state.lock.withLock({ guard !state.finished else { return false }; state.finished = true; return true }) {
                    deadline.cancel(); browser.cancel()
                    continuation.resume(throwing: ScarecrowNearbyError.pairingDenied)
                }
            }
            browser.browseResultsChangedHandler = { results, _ in
                guard let endpoint = results.first?.endpoint,
                      state.lock.withLock({ guard !state.finished else { return false }; state.finished = true; return true }) else { return }
                deadline.cancel(); browser.cancel(); continuation.resume(returning: endpoint)
            }
            browser.start(queue: queue)
            queue.asyncAfter(deadline: .now() + max(1, timeout), execute: deadline)
        }
    }

    private func ready(_ connection: NWConnection, expiresAt: Date) async throws {
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
            final class State: @unchecked Sendable { let lock = NSLock(); var done = false }
            let state = State()
            let deadline = DispatchWorkItem {
                if state.lock.withLock({ guard !state.done else { return false }; state.done = true; return true }) {
                    connection.cancel()
                    continuation.resume(throwing: ScarecrowNearbyError.pairingExpired)
                }
            }
            connection.stateUpdateHandler = { value in
                switch value {
                case .ready:
                    if state.lock.withLock({ guard !state.done else { return false }; state.done = true; return true }) {
                        deadline.cancel(); continuation.resume()
                    }
                case .failed, .cancelled:
                    if state.lock.withLock({ guard !state.done else { return false }; state.done = true; return true }) {
                        deadline.cancel(); continuation.resume(throwing: ScarecrowNearbyError.pairingDenied)
                    }
                default: break
                }
            }
            connection.start(queue: queue)
            queue.asyncAfter(
                deadline: .now() + ScarecrowNearbyClientDeadline.interval(expiresAt: expiresAt),
                execute: deadline)
        }
    }

    private func send(
        _ frame: ScarecrowNearbyFrame,
        on connection: NWConnection,
        expiresAt: Date
    ) async throws {
        let data = try ScarecrowNearbyFrameCodec.encode(frame)
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
            final class State: @unchecked Sendable { let lock = NSLock(); var done = false }
            let state = State()
            let deadline = DispatchWorkItem {
                if state.lock.withLock({ guard !state.done else { return false }; state.done = true; return true }) {
                    connection.cancel()
                    continuation.resume(throwing: ScarecrowNearbyError.pairingExpired)
                }
            }
            connection.send(content: data, completion: .contentProcessed { error in
                guard state.lock.withLock({ guard !state.done else { return false }; state.done = true; return true }) else { return }
                deadline.cancel()
                error == nil ? continuation.resume() : continuation.resume(throwing: ScarecrowNearbyError.pairingDenied)
            })
            queue.asyncAfter(
                deadline: .now() + ScarecrowNearbyClientDeadline.interval(expiresAt: expiresAt),
                execute: deadline)
        }
    }

    private func receive(on connection: NWConnection, expiresAt: Date) async throws -> ScarecrowNearbyFrame {
        let prefix = try await receiveExact(4, on: connection, expiresAt: expiresAt)
        let length = prefix.reduce(UInt32(0)) { ($0 << 8) | UInt32($1) }
        guard length <= UInt32(ScarecrowNearbyConstants.maximumFrameBytes) else {
            throw ScarecrowNearbyError.frameTooLarge(Int(length))
        }
        return try ScarecrowNearbyFrameCodec.decode(
            prefix + (try await receiveExact(Int(length), on: connection, expiresAt: expiresAt)))
    }

    private func receiveExact(_ count: Int, on connection: NWConnection, expiresAt: Date) async throws -> Data {
        var result = Data()
        while result.count < count {
            let chunk: Data = try await withCheckedThrowingContinuation { continuation in
                final class State: @unchecked Sendable { let lock = NSLock(); var done = false }
                let state = State()
                let deadline = DispatchWorkItem {
                    if state.lock.withLock({ guard !state.done else { return false }; state.done = true; return true }) {
                        connection.cancel()
                        continuation.resume(throwing: ScarecrowNearbyError.pairingExpired)
                    }
                }
                connection.receive(minimumIncompleteLength: 1, maximumLength: count - result.count) { data, _, complete, error in
                    guard state.lock.withLock({ guard !state.done else { return false }; state.done = true; return true }) else { return }
                    deadline.cancel()
                    if let data, !data.isEmpty { continuation.resume(returning: data) }
                    else if complete || error != nil { continuation.resume(throwing: ScarecrowNearbyError.pairingDenied) }
                    else { continuation.resume(throwing: ScarecrowNearbyError.invalidFrame("empty pairing receive")) }
                }
                queue.asyncAfter(
                    deadline: .now() + ScarecrowNearbyClientDeadline.interval(expiresAt: expiresAt),
                    execute: deadline)
            }
            result.append(chunk)
        }
        return result
    }

    func approve(
        _ code: String,
        approval: @escaping Approval,
        expiresAt: Date
    ) async throws -> Bool {
        let remaining = expiresAt.timeIntervalSinceNow
        guard remaining > 0 else { throw ScarecrowNearbyError.pairingExpired }
        return try await withCheckedThrowingContinuation { continuation in
            final class State: @unchecked Sendable { let lock = NSLock(); var done = false }
            let state = State()
            let deadline = DispatchWorkItem {
                if state.lock.withLock({ guard !state.done else { return false }; state.done = true; return true }) {
                    continuation.resume(throwing: ScarecrowNearbyError.pairingExpired)
                }
            }
            Task { @MainActor in
                let result = await approval(code)
                guard state.lock.withLock({ guard !state.done else { return false }; state.done = true; return true }) else { return }
                deadline.cancel()
                continuation.resume(returning: result)
            }
            queue.asyncAfter(deadline: .now() + remaining, execute: deadline)
        }
    }

    private func encode<T: Encodable>(_ value: T) throws -> Data {
        let encoder = JSONEncoder(); encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        return try encoder.encode(value)
    }
}

/// Loads credentials at delivery time so a newly completed pairing is usable without relaunching.
public final class ScarecrowKeychainNearbySender: ScarecrowNearbySending, @unchecked Sendable {
    private let keychain: ScarecrowNearbyKeychain

    public init(keychain: ScarecrowNearbyKeychain) { self.keychain = keychain }

    public func send(
        record: ScarecrowOutboxRecord,
        packageDirectory: URL,
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws -> ScarecrowNearbyReceiptEnvelope {
        _ = try ScarecrowCanonicalSessionID.validate(record.sessionID)
        guard let pair = try keychain.selectedPair() else {
            throw ScarecrowNearbyError.invalidFrame("no paired Mac")
        }
        return try await ScarecrowNearbySender(
            pair: pair,
            identity: keychain.loadOrCreateIdentity()
        ).send(record: record, packageDirectory: packageDirectory, onProgress: onProgress)
    }
}

public final class ScarecrowBonjourTransferDiscovery: ScarecrowNearbyEndpointDiscovering, @unchecked Sendable {
    private let queue = DispatchQueue(label: "com.zerodelta.scarecrow.nearby.discovery")

    public init() {}

    public func discoverTransferEndpoint(
        timeout: TimeInterval = 8,
        onStatus: @Sendable @escaping (String) -> Void
    ) async throws -> NWEndpoint {
        onStatus("Looking for the paired Mac on the local network")
        return try await ScarecrowNearbyCancellation.run { cancellation in
            try await withCheckedThrowingContinuation { continuation in
                    let browser = NWBrowser(
                        for: .bonjour(type: ScarecrowNearbyConstants.transferServiceType, domain: nil),
                        using: ScarecrowNearbyParameters.transfer())
                    final class State: @unchecked Sendable {
                        let lock = NSLock()
                        var finished = false
                        var browser: NWBrowser?
                    }
                    let state = State()
                    state.browser = browser
                    let deadline = DispatchWorkItem {
                        let shouldResume = state.lock.withLock {
                            guard !state.finished else { return false }
                            state.finished = true
                            return true
                        }
                        if shouldResume {
                            browser.cancel()
                            continuation.resume(throwing: ScarecrowNearbyError.invalidFrame("discovery timed out"))
                        }
                    }
                    cancellation.onCancel {
                        let shouldResume = state.lock.withLock {
                            guard !state.finished else { return false }
                            state.finished = true
                            return true
                        }
                        if shouldResume {
                            deadline.cancel()
                            browser.cancel()
                            continuation.resume(throwing: CancellationError())
                        }
                    }
                    browser.stateUpdateHandler = { browserState in
                        if case .failed = browserState {
                            let shouldResume = state.lock.withLock {
                                guard !state.finished else { return false }
                                state.finished = true
                                return true
                            }
                            if shouldResume {
                                deadline.cancel()
                                browser.cancel()
                                continuation.resume(throwing: ScarecrowNearbyError.invalidFrame("discovery failed"))
                            }
                        }
                    }
                    browser.browseResultsChangedHandler = { results, _ in
                        guard let endpoint = results.first?.endpoint else { return }
                        let shouldResume = state.lock.withLock {
                            guard !state.finished else { return false }
                            state.finished = true
                            return true
                        }
                        if shouldResume {
                            deadline.cancel()
                            browser.cancel()
                            continuation.resume(returning: endpoint)
                        }
                    }
                    browser.start(queue: queue)
                    queue.asyncAfter(deadline: .now() + max(1, timeout), execute: deadline)
            }
        }
    }
}

public final class ScarecrowNearbySender: ScarecrowNearbySending, @unchecked Sendable {
    private let pair: ScarecrowNearbyPairRecord
    private let identity: ScarecrowInstallIdentity
    private let discovery: any ScarecrowNearbyEndpointDiscovering
    private let queue = DispatchQueue(label: "com.zerodelta.scarecrow.nearby.sender")
    private let discoveryTimeout: TimeInterval
    private let transferIdleTimeout: TimeInterval
    private let transferOverallTimeout: TimeInterval

    public init(
        pair: ScarecrowNearbyPairRecord,
        identity: ScarecrowInstallIdentity,
        discovery: any ScarecrowNearbyEndpointDiscovering = ScarecrowBonjourTransferDiscovery(),
        timeout: TimeInterval = 12,
        transferIdleTimeout: TimeInterval = ScarecrowNearbyConstants.transferIdleTimeout,
        transferOverallTimeout: TimeInterval = ScarecrowNearbyConstants.transferOverallTimeout
    ) {
        self.pair = pair
        self.identity = identity
        self.discovery = discovery
        self.discoveryTimeout = timeout
        self.transferIdleTimeout = transferIdleTimeout
        self.transferOverallTimeout = transferOverallTimeout
    }

    public func send(
        record: ScarecrowOutboxRecord,
        packageDirectory: URL,
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws -> ScarecrowNearbyReceiptEnvelope {
        try await ScarecrowNearbyCancellation.run { cancellation in
            try await attempt(
                record: record, packageDirectory: packageDirectory,
                cancellation: cancellation, onProgress: onProgress)
        }
    }

    private func attempt(
        record: ScarecrowOutboxRecord,
        packageDirectory: URL,
        cancellation: ScarecrowNearbyCancellation,
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws -> ScarecrowNearbyReceiptEnvelope {
        let attemptStartedAt = DispatchTime.now().uptimeNanoseconds
        let endpoint = try await discovery.discoverTransferEndpoint(timeout: discoveryTimeout) { message in
            onProgress(.init(phase: .validating, message: message, fraction: 0.05))
        }
        let expiresAt = Date().addingTimeInterval(max(1, transferOverallTimeout))
        onProgress(.init(phase: .validating, message: "Connecting to the paired Mac", fraction: 0.12))
        let parameters = try ScarecrowNearbyTLSProfile.parameters(
            psk: pair.psk,
            opaqueIdentity: pair.pskIdentity,
            server: false)
        let connection = NWConnection(to: endpoint, using: parameters)
        defer { connection.cancel() }
        // Cancelling the connection fails every pending ready, send and
        // receive wait, which releases the delivery lease promptly.
        cancellation.onCancel { connection.cancel() }
        try Task.checkCancellation()
        do {
            try await ready(connection, expiresAt: expiresAt)
        } catch {
            ScarecrowLog.shared.warning(
                ScarecrowLogCategory.outbox,
                "boundary=connection_ready outcome=failed elapsed_ms=\(Self.elapsedMilliseconds(since: attemptStartedAt))")
            throw error
        }
        ScarecrowLog.shared.notice(
            ScarecrowLogCategory.outbox,
            "boundary=connection_ready outcome=succeeded elapsed_ms=\(Self.elapsedMilliseconds(since: attemptStartedAt))")
        onProgress(.init(phase: .validating, message: "Verifying the paired Mac", fraction: 0.15))

        do {
            try ScarecrowNearbyTLSProfile.validate(
                metadata: connection.metadata(definition: NWProtocolTLS.definition) as? NWProtocolTLS.Metadata)
            let localNonce = try ScarecrowSecureRandom.data(count: 32)
            let hello = try ScarecrowNearbyHello.make(
                role: .phone,
                identity: identity,
                pairID: pair.pairID,
                sessionID: record.sessionID,
                nonce: localNonce,
                peerNonce: Data(repeating: 0, count: 32),
                transcriptDigest: pair.pairingTranscriptDigest)
            try await sendFrame(
                .init(kind: .hello, sequence: 0, payload: try encode(hello)),
                on: connection,
                expiresAt: expiresAt,
                phase: "hello send")
            let peerFrame = try await receiveFrame(on: connection, expiresAt: expiresAt, phase: "hello receive")
            guard peerFrame.kind == .hello, peerFrame.sequence == 0 else {
                throw ScarecrowNearbyError.invalidFrame("missing Mac hello")
            }
            let peerHello = try JSONDecoder().decode(ScarecrowNearbyHello.self, from: peerFrame.payload)
            var consumed = Set<Data>()
            try peerHello.validate(
                pair: pair,
                expectedRole: .mac,
                expectedSessionID: record.sessionID,
                expectedPeerNonce: localNonce,
                consumedNonces: &consumed)
            guard peerHello.transcriptDigest == pair.pairingTranscriptDigest else {
                throw ScarecrowNearbyError.identityMismatch
            }
        } catch {
            ScarecrowLog.shared.warning(
                ScarecrowLogCategory.outbox,
                "boundary=authenticated_hello outcome=failed elapsed_ms=\(Self.elapsedMilliseconds(since: attemptStartedAt))")
            throw error
        }
        ScarecrowLog.shared.notice(
            ScarecrowLogCategory.outbox,
            "boundary=authenticated_hello outcome=succeeded elapsed_ms=\(Self.elapsedMilliseconds(since: attemptStartedAt))")
        // The fully authenticated hello is the contact point. Keep only a
        // local, non-secret freshness hint for the Settings screen.
        ScarecrowNearbyContactStore.markSeen(pairID: pair.pairID)

        onProgress(.init(phase: .stagingManifest, message: "Sending package manifest", fraction: 0.2))
        let header = try ScarecrowNearbyPackageHeader(record: record)
        var sequence = 1
        try await sendFrame(
            .init(kind: .manifest, sequence: sequence, payload: try encode(header)),
            on: connection,
            expiresAt: expiresAt,
            phase: "manifest send")
        sequence += 1

        if let eventsName = record.eventsFileName {
            let eventsURL = packageDirectory.appendingPathComponent(eventsName)
            try await stream(
                url: eventsURL,
                kind: .events,
                expectedBytes: record.eventsByteCount!,
                startingSequence: &sequence,
                connection: connection,
                expiresAt: expiresAt,
                onProgress: onProgress,
                range: 0.25 ... 0.40)
        }
        try await stream(
            url: packageDirectory.appendingPathComponent(record.audioFileName),
            kind: .audio,
            expectedBytes: record.audioByteCount,
            startingSequence: &sequence,
            connection: connection,
            expiresAt: expiresAt,
            onProgress: onProgress,
            range: 0.40 ... 0.85)
        let end = ScarecrowNearbyTransferEnd(
            sessionID: record.sessionID,
            frameCount: sequence + 1,
            audioBytes: record.audioByteCount,
            eventsBytes: record.eventsByteCount)
        try await sendFrame(
            .init(kind: .packageEnd, sequence: sequence, payload: try encode(end)),
            on: connection,
            expiresAt: expiresAt,
            phase: "package end send")

        onProgress(.init(phase: .acknowledging, message: "Waiting for the Mac's durable receipt", fraction: 0.9))
        let receiptFrame = try await receiveFrame(on: connection, expiresAt: expiresAt, phase: "receipt receive")
        guard receiptFrame.sequence == sequence + 1 else {
            throw ScarecrowNearbyError.invalidFrame("missing exact receipt")
        }
        if receiptFrame.kind == .error {
            let failure = try JSONDecoder().decode(ScarecrowNearbyFailureEnvelope.self, from: receiptFrame.payload)
            guard failure.sessionID == record.sessionID else { throw ScarecrowNearbyError.wrongSession }
            switch failure.disposition {
            case .contentInvalid:
                throw ScarecrowNearbyError.terminalContentInvalid(failure.message)
            case .retryableIO, .localFault:
                throw ScarecrowNearbyError.timeout("paired Mac retryable failure: \(failure.message)")
            }
        }
        guard receiptFrame.kind == .receipt else {
            throw ScarecrowNearbyError.invalidFrame("missing exact receipt")
        }
        let envelope = try JSONDecoder().decode(ScarecrowNearbyReceiptEnvelope.self, from: receiptFrame.payload)
        guard envelope.sessionID == record.sessionID else { throw ScarecrowNearbyError.wrongSession }
        _ = try PhoneImportReceipt.validateExact(
            data: envelope.receipt,
            claimedDigest: envelope.receiptDigest,
            record: record)
        onProgress(.init(phase: .complete, message: "Transferred directly to the paired Mac", fraction: 1))
        return envelope
    }

    private static func elapsedMilliseconds(since startedAt: UInt64) -> UInt64 {
        (DispatchTime.now().uptimeNanoseconds - startedAt) / 1_000_000
    }

    private func ready(_ connection: NWConnection, expiresAt: Date) async throws {
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
                    final class State: @unchecked Sendable {
                        let lock = NSLock()
                        var finished = false
                    }
                    let state = State()
                    let deadline = DispatchWorkItem {
                        let resume = state.lock.withLock {
                            guard !state.finished else { return false }
                            state.finished = true
                            return true
                        }
                        if resume {
                            connection.cancel()
                            continuation.resume(throwing: ScarecrowNearbyError.timeout("connection handshake"))
                        }
                    }
                    connection.stateUpdateHandler = { value in
                        switch value {
                        case .ready:
                            let resume = state.lock.withLock {
                                guard !state.finished else { return false }
                                state.finished = true
                                return true
                            }
                            if resume { deadline.cancel(); continuation.resume() }
                        case .failed, .cancelled:
                            let resume = state.lock.withLock {
                                guard !state.finished else { return false }
                                state.finished = true
                                return true
                            }
                            if resume { deadline.cancel(); continuation.resume(throwing: ScarecrowNearbyError.invalidFrame("connection failed")) }
                        default: break
                        }
                    }
                    connection.start(queue: queue)
                    queue.asyncAfter(
                        deadline: .now() + operationTimeout(expiresAt: expiresAt),
                        execute: deadline)
        }
    }

    private func stream(
        url: URL,
        kind: ScarecrowNearbyFrameKind,
        expectedBytes: Int64,
        startingSequence sequence: inout Int,
        connection: NWConnection,
        expiresAt: Date,
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void,
        range: ClosedRange<Double>
    ) async throws {
        let descriptor = open(url.path, O_RDONLY | O_NOFOLLOW)
        guard descriptor >= 0 else { throw ScarecrowNearbyError.integrityMismatch }
        defer { close(descriptor) }
        var info = stat()
        guard fstat(descriptor, &info) == 0,
              (info.st_mode & S_IFMT) == S_IFREG,
              Int64(info.st_size) == expectedBytes else {
            throw ScarecrowNearbyError.integrityMismatch
        }
        let handle = FileHandle(fileDescriptor: descriptor, closeOnDealloc: false)
        let chunkSize = ScarecrowNearbyConstants.maximumPayloadBytes
        var offset: Int64 = 0
        while let data = try handle.read(upToCount: chunkSize), !data.isEmpty {
            try Task.checkCancellation()
            guard offset <= expectedBytes - Int64(data.count) else {
                throw ScarecrowNearbyError.integrityMismatch
            }
            try await sendFrame(
                .init(kind: kind, sequence: sequence, payload: data),
                on: connection,
                expiresAt: expiresAt,
                phase: kind == .audio ? "audio send" : "events send")
            offset += Int64(data.count)
            sequence += 1
            guard sequence < ScarecrowNearbyConstants.maximumTransferFrames else {
                throw ScarecrowNearbyError.invalidFrame("too many transfer frames")
            }
            let fraction = expectedBytes == 0 ? 1 : Double(offset) / Double(expectedBytes)
            onProgress(.init(
                phase: kind == .audio ? .savingChunk : .savingEvents,
                message: kind == .audio ? "Sending recording directly" : "Sending recording events directly",
                fraction: range.lowerBound + fraction * (range.upperBound - range.lowerBound)))
        }
        guard offset == expectedBytes else { throw ScarecrowNearbyError.integrityMismatch }
    }

    private func sendFrame(
        _ frame: ScarecrowNearbyFrame,
        on connection: NWConnection,
        expiresAt: Date,
        phase: String
    ) async throws {
        let data = try ScarecrowNearbyFrameCodec.encode(frame)
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
            final class State: @unchecked Sendable { let lock = NSLock(); var done = false }
            let state = State()
            let deadline = DispatchWorkItem {
                if state.lock.withLock({ guard !state.done else { return false }; state.done = true; return true }) {
                    connection.cancel()
                    continuation.resume(throwing: ScarecrowNearbyError.timeout(phase))
                }
            }
            connection.send(content: data, completion: .contentProcessed { error in
                guard state.lock.withLock({ guard !state.done else { return false }; state.done = true; return true }) else { return }
                deadline.cancel()
                if error == nil { continuation.resume() }
                else { continuation.resume(throwing: ScarecrowNearbyError.invalidFrame("send failed")) }
            })
            queue.asyncAfter(deadline: .now() + operationTimeout(expiresAt: expiresAt), execute: deadline)
        }
    }

    private func receiveFrame(
        on connection: NWConnection,
        expiresAt: Date,
        phase: String
    ) async throws -> ScarecrowNearbyFrame {
        let prefix = try await receiveExact(4, on: connection, expiresAt: expiresAt, phase: phase)
        let length = prefix.reduce(UInt32(0)) { ($0 << 8) | UInt32($1) }
        guard length <= UInt32(ScarecrowNearbyConstants.maximumFrameBytes) else {
            throw ScarecrowNearbyError.frameTooLarge(Int(length))
        }
        let body = try await receiveExact(Int(length), on: connection, expiresAt: expiresAt, phase: phase)
        return try ScarecrowNearbyFrameCodec.decode(prefix + body)
    }

    private func receiveExact(
        _ count: Int,
        on connection: NWConnection,
        expiresAt: Date,
        phase: String
    ) async throws -> Data {
        var result = Data()
        while result.count < count {
            let chunk: Data = try await withCheckedThrowingContinuation { continuation in
                final class State: @unchecked Sendable { let lock = NSLock(); var done = false }
                let state = State()
                let deadline = DispatchWorkItem {
                    if state.lock.withLock({ guard !state.done else { return false }; state.done = true; return true }) {
                        connection.cancel()
                        continuation.resume(throwing: ScarecrowNearbyError.timeout(phase))
                    }
                }
                connection.receive(
                    minimumIncompleteLength: 1,
                    maximumLength: count - result.count
                ) { data, _, complete, error in
                    guard state.lock.withLock({ guard !state.done else { return false }; state.done = true; return true }) else { return }
                    deadline.cancel()
                    if let data, !data.isEmpty { continuation.resume(returning: data) }
                    else if complete || error != nil { continuation.resume(throwing: ScarecrowNearbyError.invalidFrame("connection closed")) }
                    else { continuation.resume(throwing: ScarecrowNearbyError.invalidFrame("empty receive")) }
                }
                queue.asyncAfter(deadline: .now() + operationTimeout(expiresAt: expiresAt), execute: deadline)
            }
            result.append(chunk)
        }
        return result
    }

    private func operationTimeout(expiresAt: Date) -> TimeInterval {
        ScarecrowNearbyClientDeadline.interval(expiresAt: expiresAt, idle: transferIdleTimeout)
    }

    private func encode<T: Encodable>(_ value: T) throws -> Data {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        return try encoder.encode(value)
    }
}
