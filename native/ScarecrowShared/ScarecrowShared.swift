import CryptoKit
import Foundation

public enum ScarecrowRecordNames: Sendable {
    public static let manifestDigestPrefixLength = 16

    public static func manifest(sessionID: String) -> String {
        "manifest-\(sessionID)"
    }

    public static func chunk(
        sessionID: String,
        manifestDigest: String,
        index: Int64 = 0
    ) -> String {
        "chunk-\(sessionID)-\(manifestDigest.prefix(manifestDigestPrefixLength))-\(index)"
    }

    public static func events(
        sessionID: String,
        manifestDigest: String
    ) -> String {
        "events-\(sessionID)-\(manifestDigest.prefix(manifestDigestPrefixLength))"
    }
}

public enum ScarecrowCloudError: Error, Equatable, LocalizedError, Sendable {
    case transport(String)
    case recordNotFound(String)
    case invalidRecord(String)
    case integrityMismatch(expected: String, actual: String)
    case receiptMismatch(expected: String, actual: String)
    case digestConflict(expected: String, actual: String)
    case timeout(operation: String, seconds: TimeInterval)

    public var errorDescription: String? {
        switch self {
        case .transport(let message): return "Transport failed: \(message)"
        case .recordNotFound(let name): return "Record not found: \(name)"
        case .invalidRecord(let message): return "Invalid record: \(message)"
        case .integrityMismatch(let expected, let actual):
            return "Integrity mismatch (expected \(expected), got \(actual))."
        case .receiptMismatch(let expected, let actual):
            return "Receipt mismatch (expected \(expected), got \(actual))."
        case .digestConflict(let expected, let actual):
            return "Digest conflict (expected \(expected), got \(actual))."
        case .timeout(let operation, let seconds):
            return "\(operation) timed out after \(seconds) seconds."
        }
    }
}

public struct ScarecrowProgress: Equatable, Sendable {
    public enum Phase: String, Equatable, Sendable {
        case validating
        case stagingEvents
        case stagingManifest
        case savingChunk
        case savingEvents
        case savingManifest
        case importingPackage
        case acknowledging
        case complete
    }

    public let phase: Phase
    public let message: String
    public let fraction: Double

    public init(phase: Phase, message: String, fraction: Double) {
        self.phase = phase
        self.message = message
        self.fraction = min(max(fraction, 0), 1)
    }
}

private struct ManifestIdentityV1: Codable {
    let version: Int64
    let sessionID: String
    let chunkSHA256: String
    let chunkBytes: Int64
    let sampleRate: Int64
    let channelCount: Int64
    let pcmEncoding: String
    let createdAt: Date

    enum CodingKeys: String, CodingKey {
        case version = "v"
        case sessionID = "session_id"
        case chunkSHA256 = "chunk_sha256"
        case chunkBytes = "chunk_bytes"
        case sampleRate = "sample_rate"
        case channelCount = "channel_count"
        case pcmEncoding = "pcm_encoding"
        case createdAt = "created_at"
    }
}

private struct ManifestIdentityV2: Codable {
    let version: Int64
    let sessionID: String
    let chunkSHA256: String
    let chunkBytes: Int64
    let eventsSHA256: String?
    let eventsBytes: Int64?
    let sampleRate: Int64
    let channelCount: Int64
    let pcmEncoding: String
    let createdAt: Date

    enum CodingKeys: String, CodingKey {
        case version = "v"
        case sessionID = "session_id"
        case chunkSHA256 = "chunk_sha256"
        case chunkBytes = "chunk_bytes"
        case eventsSHA256 = "events_sha256"
        case eventsBytes = "events_bytes"
        case sampleRate = "sample_rate"
        case channelCount = "channel_count"
        case pcmEncoding = "pcm_encoding"
        case createdAt = "created_at"
    }
}

/// Canonical manifest asset for Scarecrow packages.
///
/// Supports v2 packages (audio + events JSONL) with full backward compatibility
/// for v1 packages (audio-only).
public struct SessionManifestDocument: Codable, Equatable, Sendable {
    public static let currentVersion: Int64 = 2
    public static let sampleRate: Int64 = 16_000
    public static let channelCount: Int64 = 1
    public static let pcmEncoding = ScarecrowAudioFormat.wavLPCM16000MonoInt16.rawValue

    public let v: Int64
    public let sessionID: String
    public let chunkRecordName: String
    public let chunkSHA256: String
    public let chunkBytes: Int64
    public let eventsRecordName: String?
    public let eventsSHA256: String?
    public let eventsBytes: Int64?
    public let sampleRate: Int64
    public let channelCount: Int64
    public let pcmEncoding: String
    public let createdAt: Date

    enum CodingKeys: String, CodingKey {
        case v
        case sessionID = "session_id"
        case chunkRecordName = "chunk_record_name"
        case chunkSHA256 = "chunk_sha256"
        case chunkBytes = "chunk_bytes"
        case eventsRecordName = "events_record_name"
        case eventsSHA256 = "events_sha256"
        case eventsBytes = "events_bytes"
        case sampleRate = "sample_rate"
        case channelCount = "channel_count"
        case pcmEncoding = "pcm_encoding"
        case createdAt = "created_at"
    }

    public static func make(
        sessionID: String,
        chunkSHA256: String,
        chunkBytes: Int64,
        eventsSHA256: String? = nil,
        eventsBytes: Int64? = nil,
        createdAt: Date
    ) throws -> (document: SessionManifestDocument, manifestDigest: String) {
        guard !sessionID.isEmpty, !chunkSHA256.isEmpty, chunkBytes > 0 else {
            throw ScarecrowCloudError.invalidRecord("manifest identity is incomplete")
        }

        if let eventsSHA256 {
            guard let eventsBytes, eventsBytes > 0, !eventsSHA256.isEmpty else {
                throw ScarecrowCloudError.invalidRecord("events metadata is incomplete")
            }
            let identity = ManifestIdentityV2(
                version: 2,
                sessionID: sessionID,
                chunkSHA256: chunkSHA256,
                chunkBytes: chunkBytes,
                eventsSHA256: eventsSHA256,
                eventsBytes: eventsBytes,
                sampleRate: sampleRate,
                channelCount: channelCount,
                pcmEncoding: pcmEncoding,
                createdAt: createdAt
            )
            let digest = sha256(try canonicalEncoder().encode(identity))
            let doc = SessionManifestDocument(
                v: 2,
                sessionID: sessionID,
                chunkRecordName: ScarecrowRecordNames.chunk(sessionID: sessionID, manifestDigest: digest),
                chunkSHA256: chunkSHA256,
                chunkBytes: chunkBytes,
                eventsRecordName: ScarecrowRecordNames.events(sessionID: sessionID, manifestDigest: digest),
                eventsSHA256: eventsSHA256,
                eventsBytes: eventsBytes,
                sampleRate: sampleRate,
                channelCount: channelCount,
                pcmEncoding: pcmEncoding,
                createdAt: createdAt
            )
            return (doc, digest)
        } else {
            let identity = ManifestIdentityV1(
                version: 1,
                sessionID: sessionID,
                chunkSHA256: chunkSHA256,
                chunkBytes: chunkBytes,
                sampleRate: sampleRate,
                channelCount: channelCount,
                pcmEncoding: pcmEncoding,
                createdAt: createdAt
            )
            let digest = sha256(try canonicalEncoder().encode(identity))
            let doc = SessionManifestDocument(
                v: 1,
                sessionID: sessionID,
                chunkRecordName: ScarecrowRecordNames.chunk(sessionID: sessionID, manifestDigest: digest),
                chunkSHA256: chunkSHA256,
                chunkBytes: chunkBytes,
                eventsRecordName: nil,
                eventsSHA256: nil,
                eventsBytes: nil,
                sampleRate: sampleRate,
                channelCount: channelCount,
                pcmEncoding: pcmEncoding,
                createdAt: createdAt
            )
            return (doc, digest)
        }
    }

    public func canonicalData() throws -> Data {
        try Self.canonicalEncoder().encode(self)
    }

    public func validatedManifestDigest() throws -> String {
        guard (v == 1 || v == 2),
              sampleRate == Self.sampleRate,
              channelCount == Self.channelCount,
              pcmEncoding == Self.pcmEncoding,
              !sessionID.isEmpty,
              !chunkSHA256.isEmpty,
              chunkBytes > 0 else {
            throw ScarecrowCloudError.invalidRecord("manifest JSON violates the contract")
        }

        if v == 2 {
            guard let eventsSHA256, !eventsSHA256.isEmpty,
                  let eventsBytes, eventsBytes > 0,
                  let eventsRecordName else {
                throw ScarecrowCloudError.invalidRecord("v2 manifest requires events metadata")
            }
            let identity = ManifestIdentityV2(
                version: v,
                sessionID: sessionID,
                chunkSHA256: chunkSHA256,
                chunkBytes: chunkBytes,
                eventsSHA256: eventsSHA256,
                eventsBytes: eventsBytes,
                sampleRate: sampleRate,
                channelCount: channelCount,
                pcmEncoding: pcmEncoding,
                createdAt: createdAt
            )
            let digest = Self.sha256(try Self.canonicalEncoder().encode(identity))
            guard chunkRecordName == ScarecrowRecordNames.chunk(sessionID: sessionID, manifestDigest: digest),
                  eventsRecordName == ScarecrowRecordNames.events(sessionID: sessionID, manifestDigest: digest) else {
                throw ScarecrowCloudError.invalidRecord("manifest record names are not deterministic")
            }
            return digest
        } else {
            let identity = ManifestIdentityV1(
                version: v,
                sessionID: sessionID,
                chunkSHA256: chunkSHA256,
                chunkBytes: chunkBytes,
                sampleRate: sampleRate,
                channelCount: channelCount,
                pcmEncoding: pcmEncoding,
                createdAt: createdAt
            )
            let digest = Self.sha256(try Self.canonicalEncoder().encode(identity))
            guard chunkRecordName == ScarecrowRecordNames.chunk(sessionID: sessionID, manifestDigest: digest) else {
                throw ScarecrowCloudError.invalidRecord("manifest chunk record name is not deterministic")
            }
            return digest
        }
    }

    public static func decodeCanonical(_ data: Data) throws -> SessionManifestDocument {
        let document = try canonicalDecoder().decode(SessionManifestDocument.self, from: data)
        _ = try document.validatedManifestDigest()
        guard try document.canonicalData() == data else {
            throw ScarecrowCloudError.invalidRecord("manifest JSON is not canonical")
        }
        return document
    }

    private static func canonicalEncoder() -> JSONEncoder {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        encoder.dateEncodingStrategy = .iso8601
        return encoder
    }

    private static func canonicalDecoder() -> JSONDecoder {
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601
        return decoder
    }

    private static func sha256(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }
}

public struct ScarecrowUploadResult: Equatable, Sendable {
    public let sessionID: String
    public let manifestDigest: String
    public let chunkRecordName: String
    public let manifestRecordName: String
    public let eventsRecordName: String?

    public init(
        sessionID: String,
        manifestDigest: String,
        chunkRecordName: String,
        manifestRecordName: String,
        eventsRecordName: String? = nil
    ) {
        self.sessionID = sessionID
        self.manifestDigest = manifestDigest
        self.chunkRecordName = chunkRecordName
        self.manifestRecordName = manifestRecordName
        self.eventsRecordName = eventsRecordName
    }
}
