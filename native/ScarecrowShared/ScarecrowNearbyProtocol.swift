import CryptoKit
import Foundation
import Network
import Security

public enum ScarecrowNearbyError: Error, Equatable, LocalizedError, Sendable {
    case invalidFrame(String)
    case frameTooLarge(Int)
    case invalidTLSProfile
    case keychain(OSStatus)
    case randomGeneration
    case pairingExpired
    case pairingDenied
    case pairingProtocolMismatch
    case pairingCommitmentMismatch
    case identityMismatch
    case signatureInvalid
    case replay
    case wrongRole
    case wrongPair
    case wrongSession
    case nonceMismatch
    case integrityMismatch
    case receiptInvalid(String)
    case timeout(String)
    case connectionLimit
    case terminalContentInvalid(String)

    public var errorDescription: String? {
        switch self {
        case .invalidFrame(let value): return "Invalid nearby frame: \(value)"
        case .frameTooLarge(let size): return "Nearby frame exceeds the \(size)-byte limit."
        case .invalidTLSProfile: return "The nearby connection did not negotiate the required TLS profile."
        case .keychain(let status): return "Keychain operation failed (\(status))."
        case .randomGeneration: return "Secure random generation failed."
        case .pairingExpired: return "The pairing window expired."
        case .pairingDenied: return "Pairing was denied."
        case .pairingProtocolMismatch: return "Nearby pairing protocol versions do not match. Update both devices and try again."
        case .pairingCommitmentMismatch: return "The phone pairing offer did not match its commitment."
        case .identityMismatch: return "The peer identity does not match the paired installation."
        case .signatureInvalid: return "The peer hello signature is invalid."
        case .replay: return "The peer hello was replayed."
        case .wrongRole: return "The peer used the wrong nearby role."
        case .wrongPair: return "The peer used the wrong pairing record."
        case .wrongSession: return "The peer used the wrong transfer session."
        case .nonceMismatch: return "The peer hello nonce binding is invalid."
        case .integrityMismatch: return "Nearby package integrity validation failed."
        case .receiptInvalid(let message): return "Nearby receipt validation failed: \(message)"
        case .timeout(let phase): return "Nearby \(phase) timed out."
        case .connectionLimit: return "The nearby receiver is busy."
        case .terminalContentInvalid(let message): return "The Mac rejected invalid package content: \(message)"
        }
    }

    public var failureDisposition: ScarecrowTransferFailureDisposition {
        switch self {
        case .terminalContentInvalid:
            // Only the paired Mac's `.error` frame classifies content as invalid.
            return .contentInvalid
        case .integrityMismatch, .receiptInvalid:
            return .localFault
        default:
            return .retryableIO
        }
    }
}

public enum ScarecrowTransferFailureDisposition: String, Codable, Equatable, Sendable {
    /// Terminal: the paired Mac rejected the package content.
    case contentInvalid = "content-invalid"
    /// Transport failure, for example the Mac is not nearby.
    case retryableIO = "retryable-io"
    /// A phone-side integrity or receipt check failed. The library copy stays
    /// authoritative, so a retry rebuilds staging and tries again. Never sent
    /// on the wire: the Mac only reports `contentInvalid`.
    case localFault = "local-fault"
}

public enum ScarecrowNearbyConstants {
    public static let protocolVersion = 1
    public static let pairingProtocolVersion = 3
    public static let maximumFrameBytes = 1_048_576
    /// `Data` is base64 encoded by JSONEncoder, so the binary payload must be
    /// smaller than the wire-frame limit. This leaves room for the frame
    /// envelope and the largest transfer sequence number.
    public static let maximumPayloadBytes = 786_000
    public static let maximumManifestBytes: Int64 = 64 * 1_024
    public static let maximumAudioBytes: Int64 = 8 * 1_024 * 1_024 * 1_024
    public static let maximumEventsBytes: Int64 = 64 * 1_024 * 1_024
    public static let maximumPackageBytes: Int64 = 8 * 1_024 * 1_024 * 1_024
    public static let maximumTransferFrames = 16_384
    public static let maximumActiveConnections = 2
    public static let handshakeTimeout: TimeInterval = 10
    public static let transferIdleTimeout: TimeInterval = 15
    public static let transferOverallTimeout: TimeInterval = 15 * 60
    public static let pairingWindow: TimeInterval = 120
    public static let pairingServiceType = "_scarecrow-pair._tcp"
    public static let transferServiceType = "_scarecrow-xfer._tcp"
    public static let tlsVersionRaw: UInt16 = 0x0303
    public static let tlsCipherRaw: UInt16 = 0xCCAC
}

/// Network parameters for the user-authorized, Bonjour pairing exchange.
///
/// Pairing must be able to use Apple's peer-to-peer path (AWDL) when the
/// devices are nearby but not reachable through the current Wi-Fi route.
/// Return a fresh instance for every browser, listener, or connection.
public enum ScarecrowNearbyParameters {
    public static func pairing() -> NWParameters {
        let parameters = NWParameters.tcp
        parameters.includePeerToPeer = true
        return parameters
    }

    public static func transfer() -> NWParameters {
        let parameters = NWParameters.tcp
        parameters.includePeerToPeer = true
        return parameters
    }
}

public enum ScarecrowCanonicalSessionID {
    /// Accepts only the lowercase, hyphenated UUID form generated internally.
    public static func validate(_ value: String) throws -> String {
        guard value.utf8.count == 36,
              let uuid = UUID(uuidString: value),
              uuid.uuidString.lowercased() == value else {
            throw ScarecrowNearbyError.invalidFrame("noncanonical session ID")
        }
        return value
    }
}

public final class ScarecrowNearbyConnectionLimiter: @unchecked Sendable {
    private let limit: Int
    private let lock = NSLock()
    private var active: Set<UUID> = []

    public init(limit: Int = ScarecrowNearbyConstants.maximumActiveConnections) {
        self.limit = max(1, limit)
    }

    public func acquire() throws -> UUID {
        try lock.withLock {
            guard active.count < limit else { throw ScarecrowNearbyError.connectionLimit }
            let token = UUID()
            active.insert(token)
            return token
        }
    }

    public func release(_ token: UUID) { _ = lock.withLock { active.remove(token) } }
    public var activeCount: Int { lock.withLock { active.count } }
}

public struct ScarecrowNearbyTransferDeadline: Sendable {
    public let startedAt: Date
    public private(set) var lastActivityAt: Date
    public let handshakeInterval: TimeInterval
    public let idleInterval: TimeInterval
    public let overallInterval: TimeInterval

    public init(
        now: Date = Date(),
        handshakeInterval: TimeInterval = ScarecrowNearbyConstants.handshakeTimeout,
        idleInterval: TimeInterval = ScarecrowNearbyConstants.transferIdleTimeout,
        overallInterval: TimeInterval = ScarecrowNearbyConstants.transferOverallTimeout
    ) {
        startedAt = now
        lastActivityAt = now
        self.handshakeInterval = handshakeInterval
        self.idleInterval = idleInterval
        self.overallInterval = overallInterval
    }

    public mutating func noteActivity(at now: Date = Date()) { lastActivityAt = now }

    public func remaining(at now: Date = Date(), handshake: Bool) throws -> TimeInterval {
        let overall = overallInterval - now.timeIntervalSince(startedAt)
        let phase = handshake
            ? handshakeInterval - now.timeIntervalSince(startedAt)
            : idleInterval - now.timeIntervalSince(lastActivityAt)
        guard overall > 0 else { throw ScarecrowNearbyError.timeout("transfer") }
        guard phase > 0 else { throw ScarecrowNearbyError.timeout(handshake ? "handshake" : "idle transfer") }
        return min(overall, phase)
    }
}

public enum ScarecrowNearbyRole: String, Codable, Sendable {
    case phone
    case mac

    public var peer: Self { self == .phone ? .mac : .phone }
}

public struct ScarecrowNearbyTLSProfile {
    public static let cipher = tls_ciphersuite_t(rawValue: ScarecrowNearbyConstants.tlsCipherRaw)!

    public static func parameters(psk: Data, opaqueIdentity: Data, server: Bool) throws -> NWParameters {
        guard psk.count == 32, !opaqueIdentity.isEmpty else {
            throw ScarecrowNearbyError.invalidTLSProfile
        }
        let tls = NWProtocolTLS.Options()
        let options = tls.securityProtocolOptions
        sec_protocol_options_set_min_tls_protocol_version(options, .TLSv12)
        sec_protocol_options_set_max_tls_protocol_version(options, .TLSv12)
        sec_protocol_options_append_tls_ciphersuite(options, cipher)
        sec_protocol_options_set_tls_resumption_enabled(options, false)
        sec_protocol_options_set_tls_tickets_enabled(options, false)
        sec_protocol_options_set_tls_false_start_enabled(options, false)
        sec_protocol_options_set_tls_renegotiation_enabled(options, false)
        sec_protocol_options_add_pre_shared_key(
            options,
            dispatchData(psk) as __DispatchData,
            dispatchData(opaqueIdentity) as __DispatchData)
        if server {
            sec_protocol_options_set_tls_pre_shared_key_identity_hint(
                options,
                dispatchData(opaqueIdentity) as __DispatchData)
        } else {
            let selected = dispatchData(opaqueIdentity) as __DispatchData
            sec_protocol_options_set_pre_shared_key_selection_block(
                options,
                { _, _, complete in complete(selected) },
                DispatchQueue(label: "com.zerodelta.scarecrow.nearby.psk-selection"))
        }
        let parameters = NWParameters(tls: tls, tcp: NWProtocolTCP.Options())
        parameters.includePeerToPeer = true
        return parameters
    }

    public static func validate(metadata: NWProtocolTLS.Metadata?) throws {
        guard let metadata else { throw ScarecrowNearbyError.invalidTLSProfile }
        let protocolMetadata = metadata.securityProtocolMetadata
        let version = sec_protocol_metadata_get_negotiated_tls_protocol_version(protocolMetadata).rawValue
        let cipher = sec_protocol_metadata_get_negotiated_tls_ciphersuite(protocolMetadata).rawValue
        guard version == ScarecrowNearbyConstants.tlsVersionRaw,
              cipher == ScarecrowNearbyConstants.tlsCipherRaw else {
            throw ScarecrowNearbyError.invalidTLSProfile
        }
    }

    private static func dispatchData(_ data: Data) -> DispatchData {
        data.withUnsafeBytes { DispatchData(bytes: $0) }
    }
}

public enum ScarecrowNearbyFrameKind: String, Codable, Sendable {
    case pairingCommit = "pairing_commit"
    case pairingOffer = "pairing_offer"
    case pairingConfirm = "pairing_confirm"
    case pairingRecord = "pairing_record"
    case pairingDenied = "pairing_denied"
    case hello
    case manifest
    case events
    case audio
    case packageEnd = "package_end"
    case receipt
    case error
}

public struct ScarecrowNearbyFrame: Codable, Equatable, Sendable {
    public let version: Int
    public let kind: ScarecrowNearbyFrameKind
    public let sequence: Int
    public let payload: Data

    public init(
        version: Int = ScarecrowNearbyConstants.protocolVersion,
        kind: ScarecrowNearbyFrameKind,
        sequence: Int,
        payload: Data
    ) throws {
        guard version == ScarecrowNearbyConstants.protocolVersion, sequence >= 0 else {
            throw ScarecrowNearbyError.invalidFrame("unsupported version or sequence")
        }
        guard payload.count <= ScarecrowNearbyConstants.maximumPayloadBytes else {
            throw ScarecrowNearbyError.frameTooLarge(payload.count)
        }
        self.version = version
        self.kind = kind
        self.sequence = sequence
        self.payload = payload
    }
}

public enum ScarecrowNearbyFrameCodec {
    public static func encode(_ frame: ScarecrowNearbyFrame) throws -> Data {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        let body = try encoder.encode(frame)
        guard body.count <= ScarecrowNearbyConstants.maximumFrameBytes else {
            throw ScarecrowNearbyError.frameTooLarge(body.count)
        }
        var length = UInt32(body.count).bigEndian
        var result = Data(bytes: &length, count: MemoryLayout<UInt32>.size)
        result.append(body)
        return result
    }

    public static func decode(_ data: Data) throws -> ScarecrowNearbyFrame {
        guard data.count >= 4 else { throw ScarecrowNearbyError.invalidFrame("missing length") }
        let length = data.prefix(4).reduce(UInt32(0)) { ($0 << 8) | UInt32($1) }
        guard length <= UInt32(ScarecrowNearbyConstants.maximumFrameBytes) else {
            throw ScarecrowNearbyError.frameTooLarge(Int(length))
        }
        guard data.count == Int(length) + 4 else {
            throw ScarecrowNearbyError.invalidFrame("length mismatch")
        }
        let frame = try JSONDecoder().decode(ScarecrowNearbyFrame.self, from: data.dropFirst(4))
        guard frame.version == ScarecrowNearbyConstants.protocolVersion,
              frame.sequence >= 0,
              frame.payload.count <= ScarecrowNearbyConstants.maximumPayloadBytes else {
            throw ScarecrowNearbyError.invalidFrame("invalid decoded fields")
        }
        return frame
    }
}

public struct ScarecrowNearbyPairRecord: Codable, Equatable, Sendable {
    public let pairID: String
    public let peerInstallID: String
    public let peerDisplayName: String?
    public let peerPublicIdentity: Data
    public let psk: Data
    public let pskIdentity: Data
    public let pairingTranscriptDigest: String
    public let pairedAt: Date

    public init(
        pairID: String,
        peerInstallID: String,
        peerDisplayName: String? = nil,
        peerPublicIdentity: Data,
        psk: Data,
        pskIdentity: Data,
        pairingTranscriptDigest: String = String(repeating: "0", count: 64),
        pairedAt: Date = Date()
    ) throws {
        guard !pairID.isEmpty,
              !peerInstallID.isEmpty,
              !peerPublicIdentity.isEmpty,
              psk.count == 32,
              pskIdentity.count >= 16,
              pairingTranscriptDigest.count == 64 else {
            throw ScarecrowNearbyError.invalidFrame("invalid pair record")
        }
        self.pairID = pairID
        self.peerInstallID = peerInstallID
        self.peerDisplayName = ScarecrowNearbyPairingOffer.normalizedDisplayName(peerDisplayName)
        self.peerPublicIdentity = peerPublicIdentity
        self.psk = psk
        self.pskIdentity = pskIdentity
        self.pairingTranscriptDigest = pairingTranscriptDigest
        self.pairedAt = pairedAt
    }

    public static func make(
        pairID: String = UUID().uuidString.lowercased(),
        peerInstallID: String,
        peerDisplayName: String? = nil,
        peerPublicIdentity: Data,
        pairingTranscriptDigest: String = String(repeating: "0", count: 64)
    ) throws -> Self {
        try .init(
            pairID: pairID,
            peerInstallID: peerInstallID,
            peerDisplayName: peerDisplayName,
            peerPublicIdentity: peerPublicIdentity,
            psk: ScarecrowSecureRandom.data(count: 32),
            pskIdentity: ScarecrowSecureRandom.data(count: 24),
            pairingTranscriptDigest: pairingTranscriptDigest
        )
    }
}

/// Small, non-secret contact receipt used to explain when the paired peer was
/// last reachable. The pair credentials remain in Keychain; this timestamp is
/// only a user-facing freshness hint and is safe to discard.
public enum ScarecrowNearbyContactStore {
    private static let keyPrefix = "ScarecrowNearby.lastDirectContact."

    public static func lastSeen(pairID: String, defaults: UserDefaults = .standard) -> Date? {
        defaults.object(forKey: keyPrefix + pairID) as? Date
    }

    public static func markSeen(pairID: String, at date: Date = Date(), defaults: UserDefaults = .standard) {
        defaults.set(date, forKey: keyPrefix + pairID)
    }

    public static func remove(pairID: String, defaults: UserDefaults = .standard) {
        defaults.removeObject(forKey: keyPrefix + pairID)
    }
}

public enum ScarecrowSecureRandom {
    public static func data(count: Int) throws -> Data {
        guard count > 0 else { return Data() }
        var bytes = [UInt8](repeating: 0, count: count)
        guard SecRandomCopyBytes(kSecRandomDefault, count, &bytes) == errSecSuccess else {
            throw ScarecrowNearbyError.randomGeneration
        }
        return Data(bytes)
    }
}

public struct ScarecrowInstallIdentity: Equatable, Sendable {
    public let installID: String
    public let privateKeyRaw: Data

    public init(installID: String, privateKeyRaw: Data) throws {
        _ = try P256.Signing.PrivateKey(rawRepresentation: privateKeyRaw)
        guard !installID.isEmpty else { throw ScarecrowNearbyError.identityMismatch }
        self.installID = installID
        self.privateKeyRaw = privateKeyRaw
    }

    public static func make() -> Self {
        let key = P256.Signing.PrivateKey()
        return try! .init(
            installID: UUID().uuidString.lowercased(),
            privateKeyRaw: key.rawRepresentation)
    }

    public var publicKeyRaw: Data {
        get throws { try P256.Signing.PrivateKey(rawRepresentation: privateKeyRaw).publicKey.rawRepresentation }
    }

    public func sign(_ data: Data) throws -> Data {
        try P256.Signing.PrivateKey(rawRepresentation: privateKeyRaw)
            .signature(for: data).derRepresentation
    }
}

public struct ScarecrowNearbyHello: Codable, Equatable, Sendable {
    public let version: Int
    public let role: ScarecrowNearbyRole
    public let installID: String
    public let publicIdentity: Data
    public let pairID: String
    public let sessionID: String
    public let nonce: Data
    public let peerNonce: Data
    public let transcriptDigest: String
    public let signature: Data

    private struct Unsigned: Codable {
        let version: Int
        let role: ScarecrowNearbyRole
        let installID: String
        let publicIdentity: Data
        let pairID: String
        let sessionID: String
        let nonce: Data
        let peerNonce: Data
        let transcriptDigest: String
    }

    public init(
        version: Int,
        role: ScarecrowNearbyRole,
        installID: String,
        publicIdentity: Data,
        pairID: String,
        sessionID: String,
        nonce: Data,
        peerNonce: Data,
        transcriptDigest: String,
        signature: Data
    ) {
        self.version = version
        self.role = role
        self.installID = installID
        self.publicIdentity = publicIdentity
        self.pairID = pairID
        self.sessionID = sessionID
        self.nonce = nonce
        self.peerNonce = peerNonce
        self.transcriptDigest = transcriptDigest
        self.signature = signature
    }

    public static func make(
        role: ScarecrowNearbyRole,
        identity: ScarecrowInstallIdentity,
        pairID: String,
        sessionID: String,
        nonce: Data,
        peerNonce: Data,
        transcriptDigest: String
    ) throws -> Self {
        _ = try ScarecrowCanonicalSessionID.validate(sessionID)
        guard nonce.count == 32, peerNonce.count == 32 else {
            throw ScarecrowNearbyError.nonceMismatch
        }
        let unsigned = Unsigned(
            version: ScarecrowNearbyConstants.protocolVersion,
            role: role,
            installID: identity.installID,
            publicIdentity: try identity.publicKeyRaw,
            pairID: pairID,
            sessionID: sessionID,
            nonce: nonce,
            peerNonce: peerNonce,
            transcriptDigest: transcriptDigest)
        let data = try canonical(unsigned)
        return .init(
            version: unsigned.version,
            role: role,
            installID: unsigned.installID,
            publicIdentity: unsigned.publicIdentity,
            pairID: pairID,
            sessionID: sessionID,
            nonce: nonce,
            peerNonce: peerNonce,
            transcriptDigest: transcriptDigest,
            signature: try identity.sign(data))
    }

    public func validate(
        pair: ScarecrowNearbyPairRecord,
        expectedRole: ScarecrowNearbyRole,
        expectedSessionID: String,
        expectedPeerNonce: Data,
        consumedNonces: inout Set<Data>
    ) throws {
        _ = try ScarecrowCanonicalSessionID.validate(sessionID)
        _ = try ScarecrowCanonicalSessionID.validate(expectedSessionID)
        guard version == ScarecrowNearbyConstants.protocolVersion else {
            throw ScarecrowNearbyError.invalidFrame("hello version")
        }
        guard role == expectedRole else { throw ScarecrowNearbyError.wrongRole }
        guard pairID == pair.pairID else { throw ScarecrowNearbyError.wrongPair }
        guard sessionID == expectedSessionID else { throw ScarecrowNearbyError.wrongSession }
        guard installID == pair.peerInstallID, publicIdentity == pair.peerPublicIdentity else {
            throw ScarecrowNearbyError.identityMismatch
        }
        guard peerNonce == expectedPeerNonce, nonce.count == 32, !consumedNonces.contains(nonce) else {
            if consumedNonces.contains(nonce) { throw ScarecrowNearbyError.replay }
            throw ScarecrowNearbyError.nonceMismatch
        }
        let unsigned = Unsigned(
            version: version,
            role: role,
            installID: installID,
            publicIdentity: publicIdentity,
            pairID: pairID,
            sessionID: sessionID,
            nonce: nonce,
            peerNonce: peerNonce,
            transcriptDigest: transcriptDigest)
        let signature = try P256.Signing.ECDSASignature(derRepresentation: signature)
        let key = try P256.Signing.PublicKey(rawRepresentation: publicIdentity)
        guard key.isValidSignature(signature, for: try Self.canonical(unsigned)) else {
            throw ScarecrowNearbyError.signatureInvalid
        }
        consumedNonces.insert(nonce)
    }

    private static func canonical<T: Encodable>(_ value: T) throws -> Data {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        return try encoder.encode(value)
    }
}

public struct ScarecrowNearbyPairingOffer: Codable, Equatable, Sendable {
    public let version: Int
    public let role: ScarecrowNearbyRole
    public let installID: String
    public let displayName: String?
    public let publicIdentity: Data
    public let ephemeralPublicKey: Data
    public let nonce: Data
    public let expiresAt: Date

    public init(
        role: ScarecrowNearbyRole,
        installID: String,
        displayName: String? = nil,
        publicIdentity: Data,
        ephemeralPublicKey: Data,
        nonce: Data,
        expiresAt: Date
    ) throws {
        guard nonce.count == 32, expiresAt > Date() else { throw ScarecrowNearbyError.pairingExpired }
        guard Self.versionOrIdentityIsValid(
            publicIdentity: publicIdentity,
            ephemeralPublicKey: ephemeralPublicKey) else {
            throw ScarecrowNearbyError.identityMismatch
        }
        self.version = ScarecrowNearbyConstants.pairingProtocolVersion
        self.role = role
        self.installID = installID
        self.displayName = Self.normalizedDisplayName(displayName)
        self.publicIdentity = publicIdentity
        self.ephemeralPublicKey = ephemeralPublicKey
        self.nonce = nonce
        self.expiresAt = expiresAt
    }

    public static func normalizedDisplayName(_ value: String?) -> String? {
        let filtered = value?.unicodeScalars.filter { scalar in
            !isControlScalar(scalar.value) && !isBidiFormattingScalar(scalar.value)
        }
        guard let filtered,
              let normalized = String(String.UnicodeScalarView(filtered))
                .trimmingCharacters(in: .whitespacesAndNewlines) as String?,
              !normalized.isEmpty else { return nil }
        return String(normalized.prefix(80))
    }

    /// Produces the exact deterministic offer bytes committed by the phone and
    /// later revealed on the pairing connection.
    public static func canonicalBytes(_ offer: Self) throws -> Data {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        return try encoder.encode(offer)
    }

    public func validateVersion() throws {
        guard version == ScarecrowNearbyConstants.pairingProtocolVersion else {
            throw ScarecrowNearbyError.pairingProtocolMismatch
        }
    }

    private static func isControlScalar(_ value: UInt32) -> Bool {
        value <= 0x001F || (0x007F...0x009F).contains(value)
    }

    private static func isBidiFormattingScalar(_ value: UInt32) -> Bool {
        value == 0x061C || value == 0x200E || value == 0x200F
            || (0x202A...0x202E).contains(value)
            || (0x2066...0x2069).contains(value)
    }

    private static func versionOrIdentityIsValid(publicIdentity: Data, ephemeralPublicKey: Data) -> Bool {
        guard publicIdentity != ephemeralPublicKey,
              (try? P256.Signing.PublicKey(rawRepresentation: publicIdentity)) != nil,
              (try? P256.KeyAgreement.PublicKey(rawRepresentation: ephemeralPublicKey)) != nil else {
            return false
        }
        return true
    }
}

/// A versioned SHA-256 commitment to the exact phone offer bytes. The Mac must
/// validate this before consuming the revealed offer in the pairing transcript.
public struct ScarecrowNearbyPairingCommitment: Codable, Equatable, Sendable {
    public let version: Int
    public let digest: Data

    public init(offerBytes: Data) throws {
        guard !offerBytes.isEmpty else {
            throw ScarecrowNearbyError.invalidFrame("empty pairing offer commitment")
        }
        version = ScarecrowNearbyConstants.pairingProtocolVersion
        digest = Data(SHA256.hash(data: offerBytes))
    }

    public func validate() throws {
        guard version == ScarecrowNearbyConstants.pairingProtocolVersion else {
            throw ScarecrowNearbyError.pairingProtocolMismatch
        }
        guard digest.count == 32 else {
            throw ScarecrowNearbyError.pairingCommitmentMismatch
        }
    }

    public func verify(reveal: Data) throws {
        try validate()
        guard
              !reveal.isEmpty,
              digest == Data(SHA256.hash(data: reveal)) else {
            throw ScarecrowNearbyError.pairingCommitmentMismatch
        }
    }
}

public struct ScarecrowNearbyPairingTranscript: Equatable, Sendable {
    public let digest: String
    public let shortCode: String

    public static func make(local: ScarecrowNearbyPairingOffer, peer: ScarecrowNearbyPairingOffer) throws -> Self {
        guard local.version == ScarecrowNearbyConstants.pairingProtocolVersion,
              peer.version == ScarecrowNearbyConstants.pairingProtocolVersion else {
            throw ScarecrowNearbyError.pairingProtocolMismatch
        }
        guard local.expiresAt > Date(), peer.expiresAt > Date(), local.role != peer.role else {
            throw ScarecrowNearbyError.pairingExpired
        }
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        let first = try encoder.encode(local)
        let second = try encoder.encode(peer)
        let ordered = [first, second].sorted { $0.lexicographicallyPrecedes($1) }
        var transcript = Data("scarecrow-pair-v3".utf8)
        ordered.forEach { transcript.append($0) }
        let digestBytes = Data(SHA256.hash(data: transcript))
        let digest = digestBytes.map { String(format: "%02x", $0) }.joined()
        let value = digestBytes.prefix(4).reduce(UInt32(0)) { ($0 << 8) | UInt32($1) } % 100_000_000
        return .init(digest: digest, shortCode: String(format: "%08u", value))
    }
}

public struct ScarecrowNearbyPairingConfirmation: Codable, Equatable, Sendable {
    public let role: ScarecrowNearbyRole
    public let transcriptDigest: String
    public let authenticator: Data

    public init(role: ScarecrowNearbyRole, transcriptDigest: String, authenticator: Data) {
        self.role = role
        self.transcriptDigest = transcriptDigest
        self.authenticator = authenticator
    }
}

public struct ScarecrowNearbyPairingMaterial: Codable, Equatable, Sendable {
    public let pairID: String
    public let psk: Data
    public let pskIdentity: Data
    public let transcriptDigest: String

    public init(pairID: String, psk: Data, pskIdentity: Data, transcriptDigest: String) throws {
        guard !pairID.isEmpty, psk.count == 32, pskIdentity.count >= 16,
              transcriptDigest.count == 64 else {
            throw ScarecrowNearbyError.invalidFrame("invalid pairing material")
        }
        self.pairID = pairID
        self.psk = psk
        self.pskIdentity = pskIdentity
        self.transcriptDigest = transcriptDigest
    }

    public static func make(transcriptDigest: String) throws -> Self {
        try .init(
            pairID: UUID().uuidString.lowercased(),
            psk: ScarecrowSecureRandom.data(count: 32),
            pskIdentity: ScarecrowSecureRandom.data(count: 24),
            transcriptDigest: transcriptDigest)
    }

    public func pairRecord(for peer: ScarecrowNearbyPairingOffer, pairedAt: Date = Date()) throws
        -> ScarecrowNearbyPairRecord {
        try .init(
            pairID: pairID,
            peerInstallID: peer.installID,
            peerDisplayName: peer.displayName,
            peerPublicIdentity: peer.publicIdentity,
            psk: psk,
            pskIdentity: pskIdentity,
            pairingTranscriptDigest: transcriptDigest,
            pairedAt: pairedAt)
    }
}

public struct ScarecrowNearbyPairingSession: Sendable {
    public let offer: ScarecrowNearbyPairingOffer
    private let ephemeralPrivateKey: P256.KeyAgreement.PrivateKey

    public init(
        role: ScarecrowNearbyRole,
        identity: ScarecrowInstallIdentity,
        displayName: String? = nil,
        now: Date = Date(),
        duration: TimeInterval = ScarecrowNearbyConstants.pairingWindow
    ) throws {
        let key = P256.KeyAgreement.PrivateKey()
        self.ephemeralPrivateKey = key
        self.offer = try .init(
            role: role,
            installID: identity.installID,
            displayName: displayName,
            publicIdentity: identity.publicKeyRaw,
            ephemeralPublicKey: key.publicKey.rawRepresentation,
            nonce: ScarecrowSecureRandom.data(count: 32),
            expiresAt: now.addingTimeInterval(duration))
    }

    public func transcript(with peer: ScarecrowNearbyPairingOffer) throws -> ScarecrowNearbyPairingTranscript {
        try ScarecrowNearbyPairingTranscript.make(local: offer, peer: peer)
    }

    public func confirmation(
        for peer: ScarecrowNearbyPairingOffer,
        role: ScarecrowNearbyRole
    ) throws -> ScarecrowNearbyPairingConfirmation {
        guard role == offer.role else { throw ScarecrowNearbyError.wrongRole }
        let transcript = try transcript(with: peer)
        let key = try sessionKey(peer: peer, transcript: transcript, purpose: "confirm")
        return .init(
            role: role,
            transcriptDigest: transcript.digest,
            authenticator: Data(HMAC<SHA256>.authenticationCode(
                for: confirmationPayload(role: role, digest: transcript.digest),
                using: key)))
    }

    public func validateConfirmation(
        _ confirmation: ScarecrowNearbyPairingConfirmation,
        from peer: ScarecrowNearbyPairingOffer
    ) throws {
        guard confirmation.role == peer.role else { throw ScarecrowNearbyError.wrongRole }
        let transcript = try transcript(with: peer)
        guard confirmation.transcriptDigest == transcript.digest else {
            throw ScarecrowNearbyError.identityMismatch
        }
        let key = try sessionKey(peer: peer, transcript: transcript, purpose: "confirm")
        guard HMAC<SHA256>.isValidAuthenticationCode(
            confirmation.authenticator,
            authenticating: confirmationPayload(role: confirmation.role, digest: transcript.digest),
            using: key) else {
            throw ScarecrowNearbyError.pairingDenied
        }
    }

    public func sealMaterial(
        _ material: ScarecrowNearbyPairingMaterial,
        for peer: ScarecrowNearbyPairingOffer
    ) throws -> Data {
        let transcript = try transcript(with: peer)
        guard material.transcriptDigest == transcript.digest else {
            throw ScarecrowNearbyError.identityMismatch
        }
        return try ChaChaPoly.seal(
            try JSONEncoder().encode(material),
            using: sessionKey(peer: peer, transcript: transcript, purpose: "wrap")).combined
    }

    public func openMaterial(
        _ sealedMaterial: Data,
        from peer: ScarecrowNearbyPairingOffer
    ) throws -> ScarecrowNearbyPairingMaterial {
        let transcript = try transcript(with: peer)
        let data = try ChaChaPoly.open(
            try ChaChaPoly.SealedBox(combined: sealedMaterial),
            using: sessionKey(peer: peer, transcript: transcript, purpose: "wrap"))
        let material = try JSONDecoder().decode(ScarecrowNearbyPairingMaterial.self, from: data)
        guard material.transcriptDigest == transcript.digest else {
            throw ScarecrowNearbyError.identityMismatch
        }
        return material
    }

    public func seal(
        pair: ScarecrowNearbyPairRecord,
        for peer: ScarecrowNearbyPairingOffer,
        confirmedShortCode: String
    ) throws -> Data {
        let transcript = try transcript(with: peer)
        guard transcript.shortCode == confirmedShortCode else { throw ScarecrowNearbyError.pairingDenied }
        let key = try sessionKey(peer: peer, transcript: transcript, purpose: "legacy-wrap")
        return try ChaChaPoly.seal(try JSONEncoder().encode(pair), using: key).combined
    }

    public func open(
        sealedPair: Data,
        from peer: ScarecrowNearbyPairingOffer,
        confirmedShortCode: String
    ) throws -> ScarecrowNearbyPairRecord {
        let transcript = try transcript(with: peer)
        guard transcript.shortCode == confirmedShortCode else { throw ScarecrowNearbyError.pairingDenied }
        let key = try sessionKey(peer: peer, transcript: transcript, purpose: "legacy-wrap")
        let data = try ChaChaPoly.open(try ChaChaPoly.SealedBox(combined: sealedPair), using: key)
        let pair = try JSONDecoder().decode(ScarecrowNearbyPairRecord.self, from: data)
        guard pair.peerInstallID == peer.installID,
              pair.peerPublicIdentity == peer.publicIdentity,
              pair.pairingTranscriptDigest == transcript.digest else {
            throw ScarecrowNearbyError.identityMismatch
        }
        return pair
    }

    private func sessionKey(
        peer: ScarecrowNearbyPairingOffer,
        transcript: ScarecrowNearbyPairingTranscript,
        purpose: String
    ) throws -> SymmetricKey {
        guard peer.expiresAt > Date(), peer.role != offer.role else {
            throw ScarecrowNearbyError.pairingExpired
        }
        let peerKey = try P256.KeyAgreement.PublicKey(rawRepresentation: peer.ephemeralPublicKey)
        let shared = try ephemeralPrivateKey.sharedSecretFromKeyAgreement(with: peerKey)
        return shared.hkdfDerivedSymmetricKey(
            using: SHA256.self,
            salt: Data(transcript.digest.utf8),
            sharedInfo: Data("scarecrow-pair-\(purpose)-v1".utf8),
            outputByteCount: 32)
    }

    private func confirmationPayload(role: ScarecrowNearbyRole, digest: String) -> Data {
        Data("scarecrow-pair-confirm-v1|\(role.rawValue)|\(digest)".utf8)
    }
}

public final class ScarecrowNearbyKeychain: @unchecked Sendable {
    private let service: String
    private let defaults: UserDefaults
    private let generationKey: String
    private let lifecycleLock = NSRecursiveLock()
    private var volatileItems: [String: Data]?

    private init(service: String, defaults: UserDefaults, volatileItems: [String: Data]?) {
        self.service = service
        self.defaults = defaults
        self.generationKey = "\(service).install-generation"
        self.volatileItems = volatileItems
    }

    public convenience init(service: String, defaults: UserDefaults = .standard) {
        self.init(service: service, defaults: defaults, volatileItems: nil)
    }

    @_spi(Testing) public convenience init(
        service: String,
        defaults: UserDefaults,
        useVolatileStore: Bool
    ) {
        self.init(
            service: service,
            defaults: defaults,
            volatileItems: useVolatileStore ? [:] : nil)
    }

    public func loadOrCreateIdentity() throws -> ScarecrowInstallIdentity {
        lifecycleLock.lock(); defer { lifecycleLock.unlock() }
        let generation = currentGeneration()
        if let data = try read(account: "identity.\(generation)"),
           let stored = try? JSONDecoder().decode(StoredIdentity.self, from: data) {
            return try .init(installID: stored.installID, privateKeyRaw: stored.privateKeyRaw)
        }
        try deleteAccounts(prefix: "identity.")
        try deleteAccounts(prefix: "pair.")
        let identity = ScarecrowInstallIdentity.make()
        try write(
            try JSONEncoder().encode(StoredIdentity(
                installID: identity.installID,
                privateKeyRaw: identity.privateKeyRaw)),
            account: "identity.\(generation)")
        return identity
    }

    public func savePair(_ pair: ScarecrowNearbyPairRecord) throws {
        lifecycleLock.lock(); defer { lifecycleLock.unlock() }
        try deleteAccounts(prefix: "pair.\(currentGeneration()).")
        try write(try JSONEncoder().encode(pair), account: "pair.\(currentGeneration()).\(pair.pairID)")
    }

    public func loadPairs() throws -> [ScarecrowNearbyPairRecord] {
        lifecycleLock.lock(); defer { lifecycleLock.unlock() }
        let pairs: [ScarecrowNearbyPairRecord] = try accounts(
            prefix: "pair.\(currentGeneration()).").compactMap { account -> ScarecrowNearbyPairRecord? in
            guard let data = try read(account: account) else { return nil }
            return try JSONDecoder().decode(ScarecrowNearbyPairRecord.self, from: data)
        }
        return pairs
    }

    public func selectedPair() throws -> ScarecrowNearbyPairRecord? {
        try ScarecrowNearbyPairSelection.select(loadPairs())
    }

    public func removePair(_ pairID: String) throws {
        lifecycleLock.lock(); defer { lifecycleLock.unlock() }
        try delete(account: "pair.\(currentGeneration()).\(pairID)")
    }

    private struct StoredIdentity: Codable {
        let installID: String
        let privateKeyRaw: Data
    }

    private func currentGeneration() -> String {
        if let value = defaults.string(forKey: generationKey) { return value }
        let value = UUID().uuidString.lowercased()
        defaults.set(value, forKey: generationKey)
        return value
    }

    private func baseQuery(account: String? = nil) -> [CFString: Any] {
        var query: [CFString: Any] = [
            kSecClass: kSecClassGenericPassword,
            kSecAttrService: service,
            kSecAttrSynchronizable: kCFBooleanFalse as Any,
        ]
        if let account { query[kSecAttrAccount] = account }
        return query
    }

    private func write(_ data: Data, account: String) throws {
        if volatileItems != nil {
            volatileItems?[account] = data
            return
        }
        try delete(account: account, allowMissing: true)
        var query = baseQuery(account: account)
        query[kSecValueData] = data
        query[kSecAttrAccessible] = kSecAttrAccessibleWhenUnlockedThisDeviceOnly
        let status = SecItemAdd(query as CFDictionary, nil)
        guard status == errSecSuccess else { throw ScarecrowNearbyError.keychain(status) }
    }

    private func read(account: String) throws -> Data? {
        if let volatileItems { return volatileItems[account] }
        var query = baseQuery(account: account)
        query[kSecReturnData] = kCFBooleanTrue
        query[kSecMatchLimit] = kSecMatchLimitOne
        var result: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &result)
        if status == errSecItemNotFound { return nil }
        guard status == errSecSuccess, let data = result as? Data else {
            throw ScarecrowNearbyError.keychain(status)
        }
        return data
    }

    private func accounts(prefix: String) throws -> [String] {
        if let volatileItems { return volatileItems.keys.filter { $0.hasPrefix(prefix) } }
        var query = baseQuery()
        query[kSecReturnAttributes] = kCFBooleanTrue
        query[kSecMatchLimit] = kSecMatchLimitAll
        var result: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &result)
        if status == errSecItemNotFound { return [] }
        guard status == errSecSuccess else { throw ScarecrowNearbyError.keychain(status) }
        return (result as? [[CFString: Any]] ?? []).compactMap { $0[kSecAttrAccount] as? String }
            .filter { $0.hasPrefix(prefix) }
    }

    private func deleteAccounts(prefix: String) throws {
        for account in try accounts(prefix: prefix) { try delete(account: account) }
    }

    private func delete(account: String, allowMissing: Bool = false) throws {
        if volatileItems != nil {
            let removed = volatileItems?.removeValue(forKey: account)
            guard removed != nil || allowMissing else { throw ScarecrowNearbyError.keychain(errSecItemNotFound) }
            return
        }
        let status = SecItemDelete(baseQuery(account: account) as CFDictionary)
        guard status == errSecSuccess || (allowMissing && status == errSecItemNotFound) else {
            throw ScarecrowNearbyError.keychain(status)
        }
    }
}

enum ScarecrowNearbyPairSelection {
    static func select(_ pairs: [ScarecrowNearbyPairRecord]) throws -> ScarecrowNearbyPairRecord? {
        guard pairs.count <= 1 else {
            throw ScarecrowNearbyError.invalidFrame("multiple active pairs")
        }
        return pairs.first
    }
}

public struct ScarecrowNearbyPackageHeader: Codable, Equatable, Sendable {
    public let sessionID: String
    public let createdAt: Date
    public let manifestDigest: String
    public let audioSHA256: String
    public let audioBytes: Int64
    public let eventsSHA256: String?
    public let eventsBytes: Int64?

    public init(record: ScarecrowOutboxRecord) throws {
        guard let manifestDigest = record.manifestDigest,
              record.audioByteCount > 0,
              record.audioByteCount <= ScarecrowNearbyConstants.maximumAudioBytes else {
            throw ScarecrowNearbyError.integrityMismatch
        }
        self.sessionID = record.sessionID
        self.createdAt = record.createdAt
        self.manifestDigest = manifestDigest
        self.audioSHA256 = record.audioSHA256
        self.audioBytes = record.audioByteCount
        self.eventsSHA256 = record.eventsSHA256
        self.eventsBytes = record.eventsByteCount
        try validate()
    }

    public func validate() throws {
        _ = try ScarecrowCanonicalSessionID.validate(sessionID)
        guard Self.isSHA256(manifestDigest), Self.isSHA256(audioSHA256),
              audioBytes > 0, audioBytes <= ScarecrowNearbyConstants.maximumAudioBytes else {
            throw ScarecrowNearbyError.integrityMismatch
        }
        switch (eventsSHA256, eventsBytes) {
        case (nil, nil): break
        case let (.some(digest), .some(bytes)):
            guard Self.isSHA256(digest), bytes > 0,
                  bytes <= ScarecrowNearbyConstants.maximumEventsBytes,
                  audioBytes <= ScarecrowNearbyConstants.maximumPackageBytes - bytes else {
                throw ScarecrowNearbyError.integrityMismatch
            }
        default:
            throw ScarecrowNearbyError.integrityMismatch
        }
    }

    private static func isSHA256(_ value: String) -> Bool {
        value.utf8.count == 64 && value.utf8.allSatisfy {
            ($0 >= 48 && $0 <= 57) || ($0 >= 97 && $0 <= 102)
        }
    }
}

public struct ScarecrowNearbyReceiptEnvelope: Codable, Equatable, Sendable {
    public let sessionID: String
    public let receiptDigest: String
    public let receipt: Data

    public init(sessionID: String, receiptDigest: String, receipt: Data) {
        self.sessionID = sessionID
        self.receiptDigest = receiptDigest
        self.receipt = receipt
    }
}

public struct ScarecrowNearbyFailureEnvelope: Codable, Equatable, Sendable {
    public let sessionID: String
    public let disposition: ScarecrowTransferFailureDisposition
    public let message: String

    public init(
        sessionID: String,
        disposition: ScarecrowTransferFailureDisposition,
        message: String
    ) {
        self.sessionID = sessionID
        self.disposition = disposition
        self.message = message
    }
}

public struct ScarecrowNearbyTransferEnd: Codable, Equatable, Sendable {
    public let sessionID: String
    public let frameCount: Int
    public let audioBytes: Int64
    public let eventsBytes: Int64?

    public init(sessionID: String, frameCount: Int, audioBytes: Int64, eventsBytes: Int64?) {
        self.sessionID = sessionID
        self.frameCount = frameCount
        self.audioBytes = audioBytes
        self.eventsBytes = eventsBytes
    }

    public func validate(against header: ScarecrowNearbyPackageHeader, nextSequence: Int) throws {
        _ = try ScarecrowCanonicalSessionID.validate(sessionID)
        guard sessionID == header.sessionID,
              frameCount == nextSequence,
              frameCount > 2,
              frameCount <= ScarecrowNearbyConstants.maximumTransferFrames,
              audioBytes == header.audioBytes,
              eventsBytes == header.eventsBytes else {
            throw ScarecrowNearbyError.integrityMismatch
        }
    }
}

public extension PhoneImportReceipt {
    static func validateExact(
        data: Data,
        claimedDigest: String,
        record: ScarecrowOutboxRecord,
        expectedSessionID: String? = nil
    ) throws -> PhoneImportReceipt {
        let receipt = try decodeCanonical(data)
        let actualDigest = try receipt.receiptDigest()
        guard actualDigest == claimedDigest else {
            throw ScarecrowNearbyError.receiptInvalid("digest mismatch")
        }
        guard let manifestDigest = record.manifestDigest else {
            throw ScarecrowNearbyError.receiptInvalid("missing journaled manifest digest")
        }
        try receipt.validate(
            expectedSessionID: expectedSessionID ?? record.sessionID,
            expectedManifestDigest: manifestDigest,
            expectedAudioSHA256: record.audioSHA256,
            expectedAudioByteCount: record.audioByteCount,
            expectedEventsSHA256: record.eventsSHA256,
            expectedEventsByteCount: record.eventsByteCount)
        return receipt
    }
}
