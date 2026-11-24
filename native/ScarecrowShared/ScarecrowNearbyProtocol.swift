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
    /// Optional saved-results operation. Peers that predate it reject the
    /// unknown kind, and the phone falls back to the existing upload frames.
    case resultQuery = "result_query"
    case resultSnapshot = "result_snapshot"
    case resultChunk = "result_chunk"
    case resultUnavailable = "result_unavailable"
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
