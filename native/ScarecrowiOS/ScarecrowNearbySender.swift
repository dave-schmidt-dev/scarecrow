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
    /// Authenticated pair that would receive the next send.
    ///
    /// This is required so every sender, including test doubles, makes its
    /// destination explicit before the outbox can attempt delivery.
    func destinationPairID() throws -> String?

    func send(
        record: ScarecrowOutboxRecord,
        packageDirectory: URL,
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws -> ScarecrowNearbyReceiptEnvelope

}

/// Phone-side versioned result query. The phone asks only about a recording it
/// owns, and only the pair that received its bytes may answer.
public protocol ScarecrowNearbyResultQuerying: Sendable {
    func destinationPairID() throws -> String?
    func queryResult(
        source: ScarecrowNearbyResultSource,
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws -> ScarecrowNearbyResultSnapshot
}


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

    /// Every pairing operation is bounded by the absolute `expiresAt`.
    private func framePolicy(expiresAt: Date) -> ScarecrowFramedPolicy {
        ScarecrowFramedPolicy(
            deadline: .init(
                delay: { ScarecrowNearbyClientDeadline.interval(expiresAt: expiresAt) },
                error: ScarecrowNearbyError.pairingExpired),
            closedError: ScarecrowNearbyError.pairingDenied,
            emptyReadError: ScarecrowNearbyError.invalidFrame("empty pairing receive"),
            sendFailedError: ScarecrowNearbyError.pairingDenied)
    }

    private func send(
        _ frame: ScarecrowNearbyFrame,
        on connection: NWConnection,
        expiresAt: Date
    ) async throws {
        try await ScarecrowFramedConnection(connection: connection, queue: queue)
            .send(frame, policy: framePolicy(expiresAt: expiresAt))
    }

    private func receive(on connection: NWConnection, expiresAt: Date) async throws -> ScarecrowNearbyFrame {
        try await ScarecrowFramedConnection(connection: connection, queue: queue)
            .receive(policy: framePolicy(expiresAt: expiresAt))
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


public final class ScarecrowKeychainNearbySender: ScarecrowNearbySending, ScarecrowNearbyResultQuerying, @unchecked Sendable {
    private let keychain: ScarecrowNearbyKeychain

    public init(keychain: ScarecrowNearbyKeychain) { self.keychain = keychain }

    public func destinationPairID() throws -> String? {
        try keychain.selectedPair()?.pairID
    }

    public func queryResult(
        source: ScarecrowNearbyResultSource,
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws -> ScarecrowNearbyResultSnapshot {
        guard let pair = try keychain.selectedPair(), pair.pairID == source.pairID else {
            // An unpair or re-pair never rebinds an earlier recording's owner.
            throw ScarecrowNearbyResultError.notFound
        }
        return try await ScarecrowNearbySender(
            pair: pair,
            identity: keychain.loadOrCreateIdentity()
        ).queryResult(source: source, onProgress: onProgress)
    }

    public func send(
        record: ScarecrowOutboxRecord,
        packageDirectory: URL,
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws -> ScarecrowNearbyReceiptEnvelope {
        _ = try ScarecrowCanonicalSessionID.validate(record.sessionID)
        guard let pair = try keychain.selectedPair() else {
            throw ScarecrowOutboxError.destinationPairChanged
        }
        guard let destinationPairID = record.destinationPairID,
              destinationPairID == pair.pairID else {
            throw ScarecrowOutboxError.destinationPairChanged
        }
        return try await ScarecrowNearbySender(
            pair: pair,
            identity: keychain.loadOrCreateIdentity()
        ).send(record: record, packageDirectory: packageDirectory, onProgress: onProgress)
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
        guard record.destinationPairID == pair.pairID else {
            throw ScarecrowOutboxError.destinationPairChanged
        }
        return try await ScarecrowNearbyCancellation.run { cancellation in
            try await attempt(
                record: record, packageDirectory: packageDirectory,
                cancellation: cancellation, onProgress: onProgress)
        }
    }

    public func destinationPairID() throws -> String? { pair.pairID }

    /// Optional result operation. It shares the authenticated hello and frame
    /// deadlines with uploads but never sends package bytes.
    public func queryResult(
        source: ScarecrowNearbyResultSource,
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws -> ScarecrowNearbyResultSnapshot {
        try await ScarecrowNearbyCancellation.run { cancellation in
            try await queryAttempt(
                source: source, cancellation: cancellation, onProgress: onProgress)
        }
    }

    private func queryAttempt(
        source: ScarecrowNearbyResultSource,
        cancellation: ScarecrowNearbyCancellation,
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws -> ScarecrowNearbyResultSnapshot {
        guard pair.pairID == source.pairID else { throw ScarecrowNearbyResultError.notFound }
        let connection = try await openAuthenticatedConnection(
            sessionID: source.sessionID, cancellation: cancellation, onProgress: onProgress)
        defer { connection.cancel() }
        do {
            onProgress(.init(phase: .validating, message: "Asking the paired Mac for results", fraction: 0.2))
            var sequence = 1
            try await sendFrame(
                .init(
                    kind: .resultQuery,
                    sequence: sequence,
                    payload: try encode(ScarecrowNearbyResultQuery(source: source))),
                on: connection.connection,
                expiresAt: connection.expiresAt,
                phase: "result query send")
            sequence += 1
            let first = try await receiveFrame(
                on: connection.connection, expiresAt: connection.expiresAt, phase: "result query receive")
            guard first.sequence == sequence else {
                throw ScarecrowNearbyResultError.unsupported
            }
            switch first.kind {
            case .resultUnavailable:
                let unavailable = try JSONDecoder().decode(
                    ScarecrowNearbyResultUnavailable.self, from: first.payload)
                switch unavailable.reason {
                case .notFound: throw ScarecrowNearbyResultError.notFound
                case .notReady: throw ScarecrowNearbyResultError.notReady
                case .unsupported: throw ScarecrowNearbyResultError.unsupported
                case .retry: throw ScarecrowNearbyResultError.retry
                }
            case .error:
                let failure = try JSONDecoder().decode(
                    ScarecrowNearbyFailureEnvelope.self, from: first.payload)
                guard failure.sessionID == source.sessionID else {
                    throw ScarecrowNearbyResultError.invalidResult("result failure session changed")
                }
                throw failure.disposition == ScarecrowTransferFailureDisposition.contentInvalid
                    ? ScarecrowNearbyResultError.invalidResult(failure.message)
                    : ScarecrowNearbyResultError.retry
            case .resultSnapshot:
                let header = try JSONDecoder().decode(
                    ScarecrowNearbyResultHeader.self, from: first.payload)
                guard header.source == source else {
                    throw ScarecrowNearbyResultError.invalidResult("result source changed")
                }
                var assembler = ScarecrowNearbyResultAssembler(header: header)
                sequence += 1
                while !assembler.isComplete {
                    guard sequence < ScarecrowNearbyConstants.maximumTransferFrames else {
                        throw ScarecrowNearbyResultError.invalidResult("too many result frames")
                    }
                    let frame = try await receiveFrame(
                        on: connection.connection, expiresAt: connection.expiresAt, phase: "result receive")
                    guard frame.sequence == sequence, frame.kind == .resultChunk else {
                        throw ScarecrowNearbyResultError.invalidResult("unexpected result frame")
                    }
                    try assembler.append(frame.payload)
                    sequence += 1
                }
                let content = try assembler.finish()
                guard content.source == source else {
                    throw ScarecrowNearbyResultError.invalidResult("result source changed")
                }
                onProgress(.init(phase: .complete, message: "Results match this recording", fraction: 1))
                return ScarecrowNearbyResultSnapshot(header: header, content: content)
            default:
                throw ScarecrowNearbyResultError.unsupported
            }
        } catch let error as ScarecrowNearbyResultError {
            throw error
        } catch is CancellationError {
            throw CancellationError()
        } catch let error as ScarecrowNearbyError {
            if case .timeout = error { throw ScarecrowNearbyResultError.retry }
            throw ScarecrowNearbyResultError.unsupported
        } catch {
            throw ScarecrowNearbyResultError.unsupported
        }
    }

    private func openAuthenticatedConnection(
        sessionID: String,
        cancellation: ScarecrowNearbyCancellation,
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws -> ResultConnection {
        let endpoint = try await discovery.discoverTransferEndpoint(timeout: discoveryTimeout) { message in
            onProgress(.init(phase: .validating, message: message, fraction: 0.05))
        }
        let expiresAt = Date().addingTimeInterval(max(1, transferOverallTimeout))
        onProgress(.init(phase: .validating, message: "Connecting to the paired Mac", fraction: 0.1))
        let parameters = try ScarecrowNearbyTLSProfile.parameters(
            psk: pair.psk,
            opaqueIdentity: pair.pskIdentity,
            server: false)
        let connection = NWConnection(to: endpoint, using: parameters)
        cancellation.onCancel { connection.cancel() }
        do {
            try Task.checkCancellation()
            try await ready(connection, expiresAt: expiresAt)
            try ScarecrowNearbyTLSProfile.validate(
                metadata: connection.metadata(definition: NWProtocolTLS.definition) as? NWProtocolTLS.Metadata)
            let localNonce = try ScarecrowSecureRandom.data(count: 32)
            let hello = try ScarecrowNearbyHello.make(
                role: .phone,
                identity: identity,
                pairID: pair.pairID,
                sessionID: sessionID,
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
                expectedSessionID: sessionID,
                expectedPeerNonce: localNonce,
                consumedNonces: &consumed)
            guard peerHello.transcriptDigest == pair.pairingTranscriptDigest else {
                throw ScarecrowNearbyError.identityMismatch
            }
            ScarecrowNearbyContactStore.markSeen(pairID: pair.pairID)
            return ResultConnection(connection, expiresAt: expiresAt)
        } catch {
            connection.cancel()
            throw error
        }
    }

    private struct ResultConnection {
        let connection: NWConnection
        let expiresAt: Date

        init(_ connection: NWConnection, expiresAt: Date) {
            self.connection = connection
            self.expiresAt = expiresAt
        }

        func cancel() { connection.cancel() }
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

    /// Each send or receive chunk is idle-bounded and capped by the overall `expiresAt`.
    private func framePolicy(expiresAt: Date, phase: String) -> ScarecrowFramedPolicy {
        let idle = transferIdleTimeout
        return ScarecrowFramedPolicy(
            deadline: .init(
                delay: { ScarecrowNearbyClientDeadline.interval(expiresAt: expiresAt, idle: idle) },
                error: ScarecrowNearbyError.timeout(phase)),
            closedError: ScarecrowNearbyError.invalidFrame("connection closed"),
            emptyReadError: ScarecrowNearbyError.invalidFrame("empty receive"),
            sendFailedError: ScarecrowNearbyError.invalidFrame("send failed"))
    }

    private func sendFrame(
        _ frame: ScarecrowNearbyFrame,
        on connection: NWConnection,
        expiresAt: Date,
        phase: String
    ) async throws {
        try await ScarecrowFramedConnection(connection: connection, queue: queue)
            .send(frame, policy: framePolicy(expiresAt: expiresAt, phase: phase))
    }

    private func receiveFrame(
        on connection: NWConnection,
        expiresAt: Date,
        phase: String
    ) async throws -> ScarecrowNearbyFrame {
        try await ScarecrowFramedConnection(connection: connection, queue: queue)
            .receive(policy: framePolicy(expiresAt: expiresAt, phase: phase))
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
