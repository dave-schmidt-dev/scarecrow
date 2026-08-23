import CloudKit
import CryptoKit
import Foundation

public enum ScarecrowAudioFormat: String, Codable, CaseIterable, Sendable {
    case wavLPCM16000MonoInt16 = "wav-lpcm-16000-mono-int16-le"
}

public enum ScarecrowRecordType: String, Sendable {
    case sessionManifest = "SessionManifest"
    case sessionChunk = "SessionChunk"
}

public enum ScarecrowRecordNames {
    public static let manifestDigestPrefixLength = 16

    public static func manifest(sessionID: String) -> String {
        "manifest-\(sessionID)"
    }

    public static func chunk(sessionID: String, manifestDigest: String, index: Int64 = 0) -> String {
        "chunk-\(sessionID)-\(manifestDigest.prefix(manifestDigestPrefixLength))-\(index)"
    }
}

public enum ScarecrowCloudError: Error, Equatable, LocalizedError, Sendable {
    case accountUnavailable
    case permissionDenied
    case transport(String)
    case recordNotFound(String)
    case invalidRecord(String)
    case integrityMismatch(expected: String, actual: String)
    case timeout(operation: String, seconds: TimeInterval)

    public var errorDescription: String? {
        switch self {
        case .accountUnavailable: return "iCloud account is unavailable."
        case .permissionDenied: return "iCloud access was denied."
        case .transport(let message): return "CloudKit transport failed: \(message)"
        case .recordNotFound(let name): return "CloudKit record not found: \(name)"
        case .invalidRecord(let message): return "Invalid CloudKit record: \(message)"
        case .integrityMismatch(let expected, let actual):
            return "Integrity mismatch (expected \(expected), got \(actual))."
        case .timeout(let operation, let seconds):
            return "\(operation) timed out after \(seconds) seconds."
        }
    }
}

public struct ScarecrowProgress: Equatable, Sendable {
    public enum Phase: String, Equatable, Sendable {
        case validating
        case stagingManifest
        case savingChunk
        case savingManifest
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

private struct ManifestIdentity: Codable {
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

/// Canonical manifest asset for the one-chunk MVP.
///
/// The chunk record name contains a prefix of `manifestDigest`, while the final
/// JSON asset contains that record name. To avoid a hash fixed point,
/// `manifestDigest` is explicitly the SHA-256 of the canonical identity fields
/// (all fields except the derived `chunk_record_name`). The final asset then
/// inserts that deterministic name and is independently canonical JSON.
public struct SessionManifestDocument: Codable, Equatable, Sendable {
    public static let version: Int64 = 1
    public static let sampleRate: Int64 = 16_000
    public static let channelCount: Int64 = 1
    public static let pcmEncoding = ScarecrowAudioFormat.wavLPCM16000MonoInt16.rawValue

    public let v: Int64
    public let sessionID: String
    public let chunkRecordName: String
    public let chunkSHA256: String
    public let chunkBytes: Int64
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
        case sampleRate = "sample_rate"
        case channelCount = "channel_count"
        case pcmEncoding = "pcm_encoding"
        case createdAt = "created_at"
    }

    public static func make(
        sessionID: String,
        chunkSHA256: String,
        chunkBytes: Int64,
        createdAt: Date
    ) throws -> (document: SessionManifestDocument, manifestDigest: String) {
        guard !sessionID.isEmpty, !chunkSHA256.isEmpty, chunkBytes > 0 else {
            throw ScarecrowCloudError.invalidRecord("manifest identity is incomplete")
        }
        let identity = ManifestIdentity(
            version: version,
            sessionID: sessionID,
            chunkSHA256: chunkSHA256,
            chunkBytes: chunkBytes,
            sampleRate: sampleRate,
            channelCount: channelCount,
            pcmEncoding: pcmEncoding,
            createdAt: createdAt)
        let digest = sha256(try canonicalEncoder().encode(identity))
        return (
            SessionManifestDocument(
                v: version,
                sessionID: sessionID,
                chunkRecordName: ScarecrowRecordNames.chunk(
                    sessionID: sessionID, manifestDigest: digest),
                chunkSHA256: chunkSHA256,
                chunkBytes: chunkBytes,
                sampleRate: sampleRate,
                channelCount: channelCount,
                pcmEncoding: pcmEncoding,
                createdAt: createdAt),
            digest)
    }

    public func canonicalData() throws -> Data {
        try Self.canonicalEncoder().encode(self)
    }

    public func validatedManifestDigest() throws -> String {
        guard v == Self.version,
              sampleRate == Self.sampleRate,
              channelCount == Self.channelCount,
              pcmEncoding == Self.pcmEncoding,
              !sessionID.isEmpty,
              !chunkSHA256.isEmpty,
              chunkBytes > 0 else {
            throw ScarecrowCloudError.invalidRecord("manifest JSON violates the MVP contract")
        }
        let identity = ManifestIdentity(
            version: v,
            sessionID: sessionID,
            chunkSHA256: chunkSHA256,
            chunkBytes: chunkBytes,
            sampleRate: sampleRate,
            channelCount: channelCount,
            pcmEncoding: pcmEncoding,
            createdAt: createdAt)
        let digest = Self.sha256(try Self.canonicalEncoder().encode(identity))
        guard chunkRecordName == ScarecrowRecordNames.chunk(
            sessionID: sessionID, manifestDigest: digest) else {
            throw ScarecrowCloudError.invalidRecord("manifest chunk record name is not deterministic")
        }
        return digest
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

public struct SessionManifestRecord {
    public static let recordType = ScarecrowRecordType.sessionManifest.rawValue

    public let sessionID: String
    public let manifestDigest: String
    public let manifest: CKAsset
    public let chunkCount: Int64
    public let totalBytes: Int64
    public let version: Int64

    public init(
        sessionID: String,
        manifestDigest: String,
        manifest: CKAsset,
        chunkCount: Int64 = 1,
        totalBytes: Int64,
        version: Int64 = 1
    ) throws {
        guard !sessionID.isEmpty, !manifestDigest.isEmpty, chunkCount == 1,
              totalBytes > 0, version == 1 else {
            throw ScarecrowCloudError.invalidRecord("SessionManifest fields violate the MVP schema")
        }
        self.sessionID = sessionID
        self.manifestDigest = manifestDigest
        self.manifest = manifest
        self.chunkCount = chunkCount
        self.totalBytes = totalBytes
        self.version = version
    }

    public func record() -> CKRecord {
        let record = CKRecord(
            recordType: Self.recordType,
            recordID: CKRecord.ID(recordName: ScarecrowRecordNames.manifest(sessionID: sessionID)))
        record["session_id"] = sessionID as NSString
        record["manifest_digest"] = manifestDigest as NSString
        record["manifest"] = manifest
        record["chunk_count"] = chunkCount as NSNumber
        record["total_bytes"] = totalBytes as NSNumber
        record["v"] = version as NSNumber
        return record
    }
}

public struct SessionChunkRecord {
    public static let recordType = ScarecrowRecordType.sessionChunk.rawValue

    public let sessionID: String
    public let index: Int64
    public let sha256: String
    public let manifestDigest: String
    public let bytes: CKAsset

    public init(
        sessionID: String,
        index: Int64 = 0,
        sha256: String,
        manifestDigest: String,
        bytes: CKAsset
    ) throws {
        guard !sessionID.isEmpty, index == 0, !sha256.isEmpty, !manifestDigest.isEmpty else {
            throw ScarecrowCloudError.invalidRecord("SessionChunk fields violate the MVP schema")
        }
        self.sessionID = sessionID
        self.index = index
        self.sha256 = sha256
        self.manifestDigest = manifestDigest
        self.bytes = bytes
    }

    public func record() -> CKRecord {
        let record = CKRecord(
            recordType: Self.recordType,
            recordID: CKRecord.ID(recordName: ScarecrowRecordNames.chunk(
                sessionID: sessionID, manifestDigest: manifestDigest, index: index)))
        record["session_id"] = sessionID as NSString
        record["n"] = index as NSNumber
        record["sha256"] = sha256 as NSString
        record["manifest_digest"] = manifestDigest as NSString
        record["bytes"] = bytes
        return record
    }
}

public protocol ScarecrowCloudDatabase {
    func save(_ record: CKRecord) async throws -> CKRecord
    func record(for recordID: CKRecord.ID) async throws -> CKRecord
}

public struct ScarecrowCloudKitDatabase: ScarecrowCloudDatabase {
    private let database: CKDatabase

    public init(database: CKDatabase) { self.database = database }

    public func save(_ record: CKRecord) async throws -> CKRecord {
        do { return try await database.save(record) }
        catch { throw Self.map(error) }
    }

    public func record(for recordID: CKRecord.ID) async throws -> CKRecord {
        do { return try await database.record(for: recordID) }
        catch { throw Self.map(error) }
    }

    private static func map(_ error: Error) -> ScarecrowCloudError {
        guard let ckError = error as? CKError else { return .transport(error.localizedDescription) }
        switch ckError.code {
        case .notAuthenticated: return .accountUnavailable
        case .permissionFailure: return .permissionDenied
        case .unknownItem: return .recordNotFound(ckError.localizedDescription)
        default: return .transport(ckError.localizedDescription)
        }
    }
}

public struct ScarecrowUploadResult: Equatable, Sendable {
    public let sessionID: String
    public let manifestDigest: String
    public let chunkRecordName: String
    public let manifestRecordName: String
}

/// Shared one-chunk orchestration. Retry, background work, and account UI stay
/// in the app lane; this type only validates/stages immutable bytes and saves
/// the exact frozen records in chunk-then-manifest order.
public struct ScarecrowSessionUploader {
    private let database: any ScarecrowCloudDatabase

    public init(database: any ScarecrowCloudDatabase) { self.database = database }

    public func upload(
        sessionID: String,
        createdAt: Date,
        audioURL: URL,
        manifestURL: URL,
        byteCount: Int64,
        audioSHA256: String,
        onProgress: @escaping (ScarecrowProgress) -> Void
    ) async throws -> ScarecrowUploadResult {
        onProgress(.init(phase: .validating, message: "Validating closed WAV bytes", fraction: 0.05))
        guard byteCount > 0, FileManager.default.fileExists(atPath: audioURL.path) else {
            throw ScarecrowCloudError.invalidRecord("audio is not a closed, non-empty file")
        }
        let audioData = try Data(contentsOf: audioURL, options: .mappedIfSafe)
        guard Int64(audioData.count) == byteCount else {
            throw ScarecrowCloudError.integrityMismatch(
                expected: "\(byteCount) bytes", actual: "\(audioData.count) bytes")
        }
        let actualSHA256 = Self.sha256(audioData)
        guard actualSHA256 == audioSHA256 else {
            throw ScarecrowCloudError.integrityMismatch(
                expected: audioSHA256, actual: actualSHA256)
        }

        let made = try SessionManifestDocument.make(
            sessionID: sessionID,
            chunkSHA256: audioSHA256,
            chunkBytes: byteCount,
            createdAt: createdAt)
        onProgress(.init(
            phase: .stagingManifest,
            message: "Writing canonical manifest asset",
            fraction: 0.2))
        try made.document.canonicalData().write(to: manifestURL, options: .atomic)
        let manifestAsset = CKAsset(fileURL: manifestURL)
        let chunkAsset = CKAsset(fileURL: audioURL)
        let chunk = try SessionChunkRecord(
            sessionID: sessionID,
            sha256: audioSHA256,
            manifestDigest: made.manifestDigest,
            bytes: chunkAsset).record()
        let manifest = try SessionManifestRecord(
            sessionID: sessionID,
            manifestDigest: made.manifestDigest,
            manifest: manifestAsset,
            totalBytes: byteCount).record()

        onProgress(.init(phase: .savingChunk, message: "Saving SessionChunk", fraction: 0.45))
        _ = try await database.save(chunk)
        onProgress(.init(phase: .savingManifest, message: "Saving SessionManifest", fraction: 0.75))
        _ = try await database.save(manifest)
        onProgress(.init(phase: .complete, message: "Session uploaded", fraction: 1))
        return .init(
            sessionID: sessionID,
            manifestDigest: made.manifestDigest,
            chunkRecordName: chunk.recordID.recordName,
            manifestRecordName: manifest.recordID.recordName)
    }

    private static func sha256(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }
}
