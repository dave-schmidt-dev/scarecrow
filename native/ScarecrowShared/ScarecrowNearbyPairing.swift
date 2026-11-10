import CryptoKit
import Foundation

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
