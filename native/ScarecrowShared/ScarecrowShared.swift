import CloudKit
import CryptoKit
import Foundation

public enum ScarecrowZoneConfig: Sendable {
    public static let zoneName = "ScarecrowZone"
    public static let defaultZoneID = CKRecordZone.ID(
        zoneName: zoneName,
        ownerName: CKCurrentUserDefaultName
    )
}

public enum ScarecrowRecordType: String, Sendable {
    case sessionManifest = "SessionManifest"
    case sessionChunk = "SessionChunk"
    case sessionEvents = "SessionEvents"
    case sessionAck = "SessionAck"
}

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

    public static func ack(sessionID: String) -> String {
        "ack-\(sessionID)"
    }
}

public enum ScarecrowCloudError: Error, Equatable, LocalizedError, Sendable {
    case accountUnavailable
    case permissionDenied
    case transport(String)
    case recordNotFound(String)
    case invalidRecord(String)
    case integrityMismatch(expected: String, actual: String)
    case receiptMismatch(expected: String, actual: String)
    case digestConflict(expected: String, actual: String)
    case zoneNotFound(String)
    case changeTokenExpired
    case partialFailure([String: String])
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
        case .receiptMismatch(let expected, let actual):
            return "Receipt mismatch (expected \(expected), got \(actual))."
        case .digestConflict(let expected, let actual):
            return "Digest conflict (expected \(expected), got \(actual))."
        case .zoneNotFound(let name): return "CloudKit record zone not found: \(name)"
        case .changeTokenExpired: return "CloudKit change token has expired."
        case .partialFailure(let errors):
            return "CloudKit partial failure: \(errors.count) items failed."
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
        case fetchingChanges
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

public struct ScarecrowServerChangeToken: Equatable, Hashable, Codable, Sendable {
    public let data: Data

    public init(data: Data) {
        self.data = data
    }

    public init(tokenString: String) {
        self.data = Data(tokenString.utf8)
    }

    public var stringValue: String {
        String(decoding: data, as: UTF8.self)
    }

    public init?(cloudKitToken: CKServerChangeToken) {
        do {
            self.data = try NSKeyedArchiver.archivedData(
                withRootObject: cloudKitToken,
                requiringSecureCoding: true
            )
        } catch {
            return nil
        }
    }

    public func toCloudKitToken() -> CKServerChangeToken? {
        try? NSKeyedUnarchiver.unarchivedObject(
            ofClass: CKServerChangeToken.self,
            from: data
        )
    }
}

public struct ScarecrowZoneChangesResult: Sendable {
    public let changedRecords: [CKRecord]
    public let deletedRecordIDs: [CKRecord.ID]
    public let serverChangeToken: ScarecrowServerChangeToken?
    public let moreComing: Bool

    public init(
        changedRecords: [CKRecord],
        deletedRecordIDs: [CKRecord.ID] = [],
        serverChangeToken: ScarecrowServerChangeToken?,
        moreComing: Bool = false
    ) {
        self.changedRecords = changedRecords
        self.deletedRecordIDs = deletedRecordIDs
        self.serverChangeToken = serverChangeToken
        self.moreComing = moreComing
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

public struct SessionManifestRecord: Sendable {
    public static let recordType = ScarecrowRecordType.sessionManifest.rawValue

    public let sessionID: String
    public let manifestDigest: String
    public let manifest: CKAsset
    public let chunkCount: Int64
    public let totalBytes: Int64
    public let version: Int64
    public let eventsAsset: CKAsset?
    public let eventsBytes: Int64?
    public let eventsSHA256: String?
    public let zoneID: CKRecordZone.ID

    public init(
        sessionID: String,
        manifestDigest: String,
        manifest: CKAsset,
        chunkCount: Int64 = 1,
        totalBytes: Int64,
        version: Int64 = 1,
        eventsAsset: CKAsset? = nil,
        eventsBytes: Int64? = nil,
        eventsSHA256: String? = nil,
        zoneID: CKRecordZone.ID = ScarecrowZoneConfig.defaultZoneID
    ) throws {
        guard !sessionID.isEmpty, !manifestDigest.isEmpty, chunkCount == 1,
              totalBytes > 0, (version == 1 || version == 2) else {
            throw ScarecrowCloudError.invalidRecord("SessionManifest fields violate the schema")
        }
        self.sessionID = sessionID
        self.manifestDigest = manifestDigest
        self.manifest = manifest
        self.chunkCount = chunkCount
        self.totalBytes = totalBytes
        self.version = version
        self.eventsAsset = eventsAsset
        self.eventsBytes = eventsBytes
        self.eventsSHA256 = eventsSHA256
        self.zoneID = zoneID
    }

    public func record() -> CKRecord {
        let recordID = CKRecord.ID(
            recordName: ScarecrowRecordNames.manifest(sessionID: sessionID),
            zoneID: zoneID
        )
        let record = CKRecord(recordType: Self.recordType, recordID: recordID)
        record["session_id"] = sessionID as NSString
        record["manifest_digest"] = manifestDigest as NSString
        record["manifest"] = manifest
        record["chunk_count"] = chunkCount as NSNumber
        record["total_bytes"] = totalBytes as NSNumber
        record["v"] = version as NSNumber
        if let eventsAsset { record["events_asset"] = eventsAsset }
        if let eventsBytes { record["events_bytes"] = eventsBytes as NSNumber }
        if let eventsSHA256 { record["events_sha256"] = eventsSHA256 as NSString }
        return record
    }
}

public struct SessionChunkRecord: Sendable {
    public static let recordType = ScarecrowRecordType.sessionChunk.rawValue

    public let sessionID: String
    public let index: Int64
    public let sha256: String
    public let manifestDigest: String
    public let bytes: CKAsset
    public let zoneID: CKRecordZone.ID

    public init(
        sessionID: String,
        index: Int64 = 0,
        sha256: String,
        manifestDigest: String,
        bytes: CKAsset,
        zoneID: CKRecordZone.ID = ScarecrowZoneConfig.defaultZoneID
    ) throws {
        guard !sessionID.isEmpty, index == 0, !sha256.isEmpty, !manifestDigest.isEmpty else {
            throw ScarecrowCloudError.invalidRecord("SessionChunk fields violate the schema")
        }
        self.sessionID = sessionID
        self.index = index
        self.sha256 = sha256
        self.manifestDigest = manifestDigest
        self.bytes = bytes
        self.zoneID = zoneID
    }

    public func record() -> CKRecord {
        let recordID = CKRecord.ID(
            recordName: ScarecrowRecordNames.chunk(
                sessionID: sessionID,
                manifestDigest: manifestDigest,
                index: index
            ),
            zoneID: zoneID
        )
        let record = CKRecord(recordType: Self.recordType, recordID: recordID)
        record["session_id"] = sessionID as NSString
        record["n"] = index as NSNumber
        record["sha256"] = sha256 as NSString
        record["manifest_digest"] = manifestDigest as NSString
        record["bytes"] = bytes
        return record
    }
}

public struct SessionEventsRecord: Sendable {
    public static let recordType = ScarecrowRecordType.sessionEvents.rawValue

    public let sessionID: String
    public let sha256: String
    public let manifestDigest: String
    public let events: CKAsset
    public let totalBytes: Int64
    public let zoneID: CKRecordZone.ID

    public init(
        sessionID: String,
        sha256: String,
        manifestDigest: String,
        events: CKAsset,
        totalBytes: Int64,
        zoneID: CKRecordZone.ID = ScarecrowZoneConfig.defaultZoneID
    ) throws {
        guard !sessionID.isEmpty, !sha256.isEmpty, !manifestDigest.isEmpty, totalBytes > 0 else {
            throw ScarecrowCloudError.invalidRecord("SessionEvents fields violate the schema")
        }
        self.sessionID = sessionID
        self.sha256 = sha256
        self.manifestDigest = manifestDigest
        self.events = events
        self.totalBytes = totalBytes
        self.zoneID = zoneID
    }

    public func record() -> CKRecord {
        let recordID = CKRecord.ID(
            recordName: ScarecrowRecordNames.events(
                sessionID: sessionID,
                manifestDigest: manifestDigest
            ),
            zoneID: zoneID
        )
        let record = CKRecord(recordType: Self.recordType, recordID: recordID)
        record["session_id"] = sessionID as NSString
        record["sha256"] = sha256 as NSString
        record["manifest_digest"] = manifestDigest as NSString
        record["events"] = events
        record["total_bytes"] = totalBytes as NSNumber
        return record
    }
}

public struct SessionAckRecord: Sendable {
    public static let recordType = ScarecrowRecordType.sessionAck.rawValue

    public let sessionID: String
    public let receiptDigest: String
    public let receipt: CKAsset
    public let acknowledgedAt: Date
    public let status: String
    public let zoneID: CKRecordZone.ID

    public init(
        sessionID: String,
        receiptDigest: String,
        receipt: CKAsset,
        acknowledgedAt: Date = Date(),
        status: String = "imported",
        zoneID: CKRecordZone.ID = ScarecrowZoneConfig.defaultZoneID
    ) throws {
        guard !sessionID.isEmpty, !receiptDigest.isEmpty else {
            throw ScarecrowCloudError.invalidRecord("SessionAck fields violate the schema")
        }
        self.sessionID = sessionID
        self.receiptDigest = receiptDigest
        self.receipt = receipt
        self.acknowledgedAt = acknowledgedAt
        self.status = status
        self.zoneID = zoneID
    }

    public func record() -> CKRecord {
        let recordID = CKRecord.ID(
            recordName: ScarecrowRecordNames.ack(sessionID: sessionID),
            zoneID: zoneID
        )
        let record = CKRecord(recordType: Self.recordType, recordID: recordID)
        record["session_id"] = sessionID as NSString
        record["receipt_digest"] = receiptDigest as NSString
        record["receipt"] = receipt
        record["acknowledged_at"] = acknowledgedAt as NSDate
        record["status"] = status as NSString
        return record
    }
}

public protocol ScarecrowCloudDatabase: Sendable {
    func save(_ record: CKRecord) async throws -> CKRecord
    func record(for recordID: CKRecord.ID) async throws -> CKRecord
}

public protocol ScarecrowCloudTransport: ScarecrowCloudDatabase {
    func createCustomZoneIfNeeded(zoneID: CKRecordZone.ID) async throws
    func save(records: [CKRecord], recordIDsToDelete: [CKRecord.ID]) async throws -> [CKRecord]
    func fetchZoneChanges(
        zoneID: CKRecordZone.ID,
        since token: ScarecrowServerChangeToken?
    ) async throws -> ScarecrowZoneChangesResult
}

public struct ScarecrowCloudKitDatabase: ScarecrowCloudDatabase, ScarecrowCloudTransport {
    private let database: CKDatabase

    public init(database: CKDatabase) {
        self.database = database
    }

    public func save(_ record: CKRecord) async throws -> CKRecord {
        do {
            return try await database.save(record)
        } catch {
            throw Self.map(error)
        }
    }

    public func record(for recordID: CKRecord.ID) async throws -> CKRecord {
        do {
            return try await database.record(for: recordID)
        } catch {
            throw Self.map(error)
        }
    }

    public func createCustomZoneIfNeeded(zoneID: CKRecordZone.ID) async throws {
        let zone = CKRecordZone(zoneID: zoneID)
        do {
            _ = try await database.save(zone)
        } catch {
            let mapped = Self.map(error)
            if case .transport = mapped {
                // If zone already exists, it is idempotent
                return
            }
            throw mapped
        }
    }

    public func save(
        records: [CKRecord],
        recordIDsToDelete: [CKRecord.ID]
    ) async throws -> [CKRecord] {
        guard !records.isEmpty || !recordIDsToDelete.isEmpty else { return [] }
        do {
            let (savedResults, _) = try await database.modifyRecords(
                saving: records,
                deleting: recordIDsToDelete,
                savePolicy: .allKeys
            )
            var result: [CKRecord] = []
            var partialErrors: [String: String] = [:]
            for (id, recordResult) in savedResults {
                switch recordResult {
                case .success(let record):
                    result.append(record)
                case .failure(let err):
                    partialErrors[id.recordName] = err.localizedDescription
                }
            }
            if !partialErrors.isEmpty && result.isEmpty {
                throw ScarecrowCloudError.partialFailure(partialErrors)
            }
            return result
        } catch {
            throw Self.map(error)
        }
    }

    public func fetchZoneChanges(
        zoneID: CKRecordZone.ID,
        since token: ScarecrowServerChangeToken?
    ) async throws -> ScarecrowZoneChangesResult {
        let ckToken = token?.toCloudKitToken()
        do {
            var changed: [CKRecord] = []
            var deleted: [CKRecord.ID] = []
            var nextToken: CKServerChangeToken?
            var moreComing = false

            let zoneChanges = try await database.recordZoneChanges(
                inZoneWith: zoneID,
                since: ckToken
            )
            for (_, modResult) in zoneChanges.modificationResultsByID {
                switch modResult {
                case .success(let mod):
                    changed.append(mod.record)
                case .failure(let err):
                    throw Self.map(err)
                }
            }
            for del in zoneChanges.deletions {
                deleted.append(del.recordID)
            }
            nextToken = zoneChanges.changeToken
            moreComing = zoneChanges.moreComing

            let wrappedToken = nextToken.flatMap { ScarecrowServerChangeToken(cloudKitToken: $0) }
            return ScarecrowZoneChangesResult(
                changedRecords: changed,
                deletedRecordIDs: deleted,
                serverChangeToken: wrappedToken,
                moreComing: moreComing
            )
        } catch {
            throw Self.map(error)
        }
    }

    private static func map(_ error: Error) -> ScarecrowCloudError {
        guard let ckError = error as? CKError else {
            return .transport(error.localizedDescription)
        }
        switch ckError.code {
        case .notAuthenticated: return .accountUnavailable
        case .permissionFailure: return .permissionDenied
        case .unknownItem: return .recordNotFound(ckError.localizedDescription)
        case .zoneNotFound: return .zoneNotFound(ckError.localizedDescription)
        case .changeTokenExpired: return .changeTokenExpired
        case .partialFailure:
            var details: [String: String] = [:]
            if let partials = ckError.partialErrorsByItemID {
                for (key, subErr) in partials {
                    let keyStr = (key as? CKRecord.ID)?.recordName ?? "\(key)"
                    details[keyStr] = subErr.localizedDescription
                }
            }
            return .partialFailure(details)
        default: return .transport(ckError.localizedDescription)
        }
    }
}

public protocol ScarecrowCursorStore: Sendable {
    func loadToken(for zoneID: CKRecordZone.ID) async throws -> ScarecrowServerChangeToken?
    func saveToken(_ token: ScarecrowServerChangeToken?, for zoneID: CKRecordZone.ID) async throws
    func resetToken(for zoneID: CKRecordZone.ID) async throws
}

public actor ScarecrowInMemoryCursorStore: ScarecrowCursorStore {
    private var tokens: [CKRecordZone.ID: ScarecrowServerChangeToken] = [:]

    public init(initialTokens: [CKRecordZone.ID: ScarecrowServerChangeToken] = [:]) {
        self.tokens = initialTokens
    }

    public func loadToken(for zoneID: CKRecordZone.ID) async throws -> ScarecrowServerChangeToken? {
        tokens[zoneID]
    }

    public func saveToken(_ token: ScarecrowServerChangeToken?, for zoneID: CKRecordZone.ID) async throws {
        if let token {
            tokens[zoneID] = token
        } else {
            tokens.removeValue(forKey: zoneID)
        }
    }

    public func resetToken(for zoneID: CKRecordZone.ID) async throws {
        tokens.removeValue(forKey: zoneID)
    }
}

public struct ScarecrowFileCursorStore: ScarecrowCursorStore, Sendable {
    public let directoryURL: URL

    public init(directoryURL: URL) {
        self.directoryURL = directoryURL
    }

    private func tokenFileURL(for zoneID: CKRecordZone.ID) -> URL {
        directoryURL.appendingPathComponent("scarecrow_cursor_\(zoneID.zoneName).json")
    }

    public func loadToken(for zoneID: CKRecordZone.ID) async throws -> ScarecrowServerChangeToken? {
        let fileURL = tokenFileURL(for: zoneID)
        guard FileManager.default.fileExists(atPath: fileURL.path) else { return nil }
        let data = try Data(contentsOf: fileURL)
        return try JSONDecoder().decode(ScarecrowServerChangeToken.self, from: data)
    }

    public func saveToken(_ token: ScarecrowServerChangeToken?, for zoneID: CKRecordZone.ID) async throws {
        let fileURL = tokenFileURL(for: zoneID)
        guard let token else {
            try? FileManager.default.removeItem(at: fileURL)
            return
        }
        try FileManager.default.createDirectory(at: directoryURL, withIntermediateDirectories: true)
        let data = try JSONEncoder().encode(token)
        try data.write(to: fileURL, options: .atomic)
    }

    public func resetToken(for zoneID: CKRecordZone.ID) async throws {
        let fileURL = tokenFileURL(for: zoneID)
        try? FileManager.default.removeItem(at: fileURL)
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

/// Shared package orchestration with INV-10 guarantees.
///
/// Validates/stages immutable audio and events assets, writes canonical manifest,
/// and saves records in deterministic order (chunks & events before manifest).
public struct ScarecrowSessionUploader: Sendable {
    private let database: any ScarecrowCloudDatabase

    public init(database: any ScarecrowCloudDatabase) {
        self.database = database
    }

    public func upload(
        sessionID: String,
        createdAt: Date,
        audioURL: URL,
        manifestURL: URL,
        byteCount: Int64,
        audioSHA256: String,
        eventsURL: URL? = nil,
        eventsSHA256: String? = nil,
        eventsByteCount: Int64? = nil,
        zoneID: CKRecordZone.ID = ScarecrowZoneConfig.defaultZoneID,
        onProgress: @escaping (ScarecrowProgress) -> Void
    ) async throws -> ScarecrowUploadResult {
        onProgress(.init(phase: .validating, message: "Validating closed WAV bytes", fraction: 0.05))
        guard byteCount > 0, FileManager.default.fileExists(atPath: audioURL.path) else {
            throw ScarecrowCloudError.invalidRecord("audio is not a closed, non-empty file")
        }
        let audioData = try Data(contentsOf: audioURL, options: .mappedIfSafe)
        guard Int64(audioData.count) == byteCount else {
            throw ScarecrowCloudError.integrityMismatch(
                expected: "\(byteCount) bytes", actual: "\(audioData.count) bytes"
            )
        }
        let actualAudioSHA256 = Self.sha256(audioData)
        guard actualAudioSHA256 == audioSHA256 else {
            throw ScarecrowCloudError.integrityMismatch(
                expected: audioSHA256, actual: actualAudioSHA256
            )
        }

        if let eventsURL {
            onProgress(.init(phase: .stagingEvents, message: "Validating closed events asset", fraction: 0.15))
            guard FileManager.default.fileExists(atPath: eventsURL.path) else {
                throw ScarecrowCloudError.invalidRecord("events file does not exist")
            }
            let eventsData = try Data(contentsOf: eventsURL, options: .mappedIfSafe)
            if let expectedCount = eventsByteCount {
                guard Int64(eventsData.count) == expectedCount else {
                    throw ScarecrowCloudError.integrityMismatch(
                        expected: "\(expectedCount) bytes",
                        actual: "\(eventsData.count) bytes"
                    )
                }
            }
            if let expectedSHA = eventsSHA256 {
                let actualEventsSHA = Self.sha256(eventsData)
                guard actualEventsSHA == expectedSHA else {
                    throw ScarecrowCloudError.integrityMismatch(
                        expected: expectedSHA,
                        actual: actualEventsSHA
                    )
                }
            }
        }

        let made = try SessionManifestDocument.make(
            sessionID: sessionID,
            chunkSHA256: audioSHA256,
            chunkBytes: byteCount,
            eventsSHA256: eventsSHA256,
            eventsBytes: eventsByteCount,
            createdAt: createdAt
        )
        onProgress(.init(
            phase: .stagingManifest,
            message: "Writing canonical manifest asset",
            fraction: 0.25
        ))
        try made.document.canonicalData().write(to: manifestURL, options: .atomic)

        if let transport = database as? ScarecrowCloudTransport {
            try await transport.createCustomZoneIfNeeded(zoneID: zoneID)
        }

        let chunkAsset = CKAsset(fileURL: audioURL)
        let chunkRecord = try SessionChunkRecord(
            sessionID: sessionID,
            sha256: audioSHA256,
            manifestDigest: made.manifestDigest,
            bytes: chunkAsset,
            zoneID: zoneID
        ).record()

        var eventsRecord: CKRecord? = nil
        if let eventsURL, let eventsBytes = eventsByteCount, let eventsSHA = eventsSHA256 {
            let eventsAsset = CKAsset(fileURL: eventsURL)
            eventsRecord = try SessionEventsRecord(
                sessionID: sessionID,
                sha256: eventsSHA,
                manifestDigest: made.manifestDigest,
                events: eventsAsset,
                totalBytes: eventsBytes,
                zoneID: zoneID
            ).record()
        }

        let manifestAsset = CKAsset(fileURL: manifestURL)
        let manifestRecord = try SessionManifestRecord(
            sessionID: sessionID,
            manifestDigest: made.manifestDigest,
            manifest: manifestAsset,
            totalBytes: byteCount,
            version: made.document.v,
            eventsAsset: eventsRecord.map { _ in CKAsset(fileURL: eventsURL!) },
            eventsBytes: eventsByteCount,
            eventsSHA256: eventsSHA256,
            zoneID: zoneID
        ).record()

        // INV-10: Save chunk and events records FIRST
        onProgress(.init(phase: .savingChunk, message: "Saving SessionChunk", fraction: 0.45))
        _ = try await database.save(chunkRecord)

        if let eventsRecord {
            onProgress(.init(phase: .savingEvents, message: "Saving SessionEvents", fraction: 0.60))
            _ = try await database.save(eventsRecord)
        }

        // Save manifest SECOND
        onProgress(.init(phase: .savingManifest, message: "Saving SessionManifest", fraction: 0.80))
        _ = try await database.save(manifestRecord)

        onProgress(.init(phase: .complete, message: "Session uploaded", fraction: 1))
        return .init(
            sessionID: sessionID,
            manifestDigest: made.manifestDigest,
            chunkRecordName: chunkRecord.recordID.recordName,
            manifestRecordName: manifestRecord.recordID.recordName,
            eventsRecordName: eventsRecord?.recordID.recordName
        )
    }

    public func upload(
        sessionID: String,
        createdAt: Date,
        audioURL: URL,
        manifestURL: URL,
        byteCount: Int64,
        audioSHA256: String,
        onProgress: @escaping (ScarecrowProgress) -> Void
    ) async throws -> ScarecrowUploadResult {
        try await upload(
            sessionID: sessionID,
            createdAt: createdAt,
            audioURL: audioURL,
            manifestURL: manifestURL,
            byteCount: byteCount,
            audioSHA256: audioSHA256,
            eventsURL: nil,
            eventsSHA256: nil,
            eventsByteCount: nil,
            zoneID: ScarecrowZoneConfig.defaultZoneID,
            onProgress: onProgress
        )
    }

    private static func sha256(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }
}

public struct ScarecrowImportedPackage: Equatable, Sendable {
    public let sessionID: String
    public let manifestDigest: String
    public let audioURL: URL
    public let eventsURL: URL?
    public let receipt: PhoneImportReceipt
    public let receiptURL: URL
    public let manifestRecordName: String
    public let chunkRecordName: String
    public let eventsRecordName: String?
    public let ackRecordName: String

    public init(
        sessionID: String,
        manifestDigest: String,
        audioURL: URL,
        eventsURL: URL?,
        receipt: PhoneImportReceipt,
        receiptURL: URL,
        manifestRecordName: String,
        chunkRecordName: String,
        eventsRecordName: String?,
        ackRecordName: String
    ) {
        self.sessionID = sessionID
        self.manifestDigest = manifestDigest
        self.audioURL = audioURL
        self.eventsURL = eventsURL
        self.receipt = receipt
        self.receiptURL = receiptURL
        self.manifestRecordName = manifestRecordName
        self.chunkRecordName = chunkRecordName
        self.eventsRecordName = eventsRecordName
        self.ackRecordName = ackRecordName
    }
}

/// Shared package receiver and importer.
///
/// Fetches zone changes, tracks durable cursors, handles expired tokens,
/// validates package assets against canonical manifests, emits deterministic
/// `phone_import.json` receipts, and writes CloudKit acknowledgements.
public struct ScarecrowPackageImporter: Sendable {
    private let transport: any ScarecrowCloudTransport
    private let cursorStore: any ScarecrowCursorStore

    public init(
        transport: any ScarecrowCloudTransport,
        cursorStore: any ScarecrowCursorStore
    ) {
        self.transport = transport
        self.cursorStore = cursorStore
    }

    public func importPendingPackages(
        destinationDirectory: URL,
        zoneID: CKRecordZone.ID = ScarecrowZoneConfig.defaultZoneID,
        onProgress: @escaping (ScarecrowProgress) -> Void
    ) async throws -> [ScarecrowImportedPackage] {
        onProgress(.init(phase: .fetchingChanges, message: "Fetching zone changes", fraction: 0.1))

        var currentToken = try await cursorStore.loadToken(for: zoneID)
        var allRecords: [CKRecord] = []
        var finalToken: ScarecrowServerChangeToken?
        var moreComing = true

        while moreComing {
            let result: ScarecrowZoneChangesResult
            do {
                result = try await transport.fetchZoneChanges(zoneID: zoneID, since: currentToken)
            } catch ScarecrowCloudError.changeTokenExpired {
                try await cursorStore.resetToken(for: zoneID)
                currentToken = nil
                result = try await transport.fetchZoneChanges(zoneID: zoneID, since: nil)
            }
            allRecords.append(contentsOf: result.changedRecords)
            currentToken = result.serverChangeToken
            finalToken = result.serverChangeToken
            moreComing = result.moreComing
        }

        // Group records by session_id
        var manifestsBySession: [String: CKRecord] = [:]
        var chunksBySession: [String: CKRecord] = [:]
        var eventsBySession: [String: CKRecord] = [:]

        for record in allRecords {
            guard let sessionID = record["session_id"] as? String else { continue }
            switch record.recordType {
            case ScarecrowRecordType.sessionManifest.rawValue:
                manifestsBySession[sessionID] = record
            case ScarecrowRecordType.sessionChunk.rawValue:
                chunksBySession[sessionID] = record
            case ScarecrowRecordType.sessionEvents.rawValue:
                eventsBySession[sessionID] = record
            default:
                break
            }
        }

        var importedPackages: [ScarecrowImportedPackage] = []
        let totalSessions = manifestsBySession.count
        var sessionIndex = 0

        for (sessionID, manifestRecord) in manifestsBySession {
            sessionIndex += 1
            let progressFraction = 0.2 + (0.7 * Double(sessionIndex) / Double(max(1, totalSessions)))
            onProgress(.init(
                phase: .importingPackage,
                message: "Importing package \(sessionID)",
                fraction: progressFraction
            ))

            let sessionDir = destinationDirectory.appendingPathComponent(sessionID, isDirectory: true)
            try FileManager.default.createDirectory(at: sessionDir, withIntermediateDirectories: true)

            guard let manifestAsset = manifestRecord["manifest"] as? CKAsset,
                  let manifestFileURL = manifestAsset.fileURL,
                  let claimedDigest = manifestRecord["manifest_digest"] as? String else {
                throw ScarecrowCloudError.invalidRecord("manifest record is incomplete")
            }

            let manifestData = try Data(contentsOf: manifestFileURL)
            let manifestDoc = try SessionManifestDocument.decodeCanonical(manifestData)
            let computedDigest = try manifestDoc.validatedManifestDigest()
            guard computedDigest == claimedDigest else {
                throw ScarecrowCloudError.digestConflict(
                    expected: claimedDigest,
                    actual: computedDigest
                )
            }

            // Fetch and validate Chunk
            guard let chunkRecord = chunksBySession[sessionID] else {
                throw ScarecrowCloudError.recordNotFound("SessionChunk for \(sessionID)")
            }
            guard let chunkAsset = chunkRecord["bytes"] as? CKAsset,
                  let chunkFileURL = chunkAsset.fileURL,
                  let chunkSHA = chunkRecord["sha256"] as? String else {
                throw ScarecrowCloudError.invalidRecord("chunk record is incomplete")
            }
            let audioData = try Data(contentsOf: chunkFileURL)
            let actualAudioSHA = SHA256.hash(data: audioData).map { String(format: "%02x", $0) }.joined()
            guard actualAudioSHA == chunkSHA, actualAudioSHA == manifestDoc.chunkSHA256 else {
                throw ScarecrowCloudError.digestConflict(
                    expected: manifestDoc.chunkSHA256,
                    actual: actualAudioSHA
                )
            }
            guard Int64(audioData.count) == manifestDoc.chunkBytes else {
                throw ScarecrowCloudError.integrityMismatch(
                    expected: "\(manifestDoc.chunkBytes) bytes",
                    actual: "\(audioData.count) bytes"
                )
            }

            let localAudioURL = sessionDir.appendingPathComponent("audio.wav")
            try audioData.write(to: localAudioURL, options: .atomic)

            // Validate Events (if present)
            var localEventsURL: URL? = nil
            var eventsAssetDoc: ScarecrowEventsAsset? = nil
            if let expectedEventsSHA = manifestDoc.eventsSHA256,
               let expectedEventsBytes = manifestDoc.eventsBytes {
                guard let eventsRecord = eventsBySession[sessionID] else {
                    throw ScarecrowCloudError.recordNotFound("SessionEvents for \(sessionID)")
                }
                guard let eventsAsset = eventsRecord["events"] as? CKAsset,
                      let eventsFileURL = eventsAsset.fileURL else {
                    throw ScarecrowCloudError.invalidRecord("events record is incomplete")
                }
                let eventsData = try Data(contentsOf: eventsFileURL)
                let actualEventsSHA = SHA256.hash(data: eventsData).map { String(format: "%02x", $0) }.joined()
                guard actualEventsSHA == expectedEventsSHA else {
                    throw ScarecrowCloudError.digestConflict(
                        expected: expectedEventsSHA,
                        actual: actualEventsSHA
                    )
                }
                guard Int64(eventsData.count) == expectedEventsBytes else {
                    throw ScarecrowCloudError.integrityMismatch(
                        expected: "\(expectedEventsBytes) bytes",
                        actual: "\(eventsData.count) bytes"
                    )
                }
                let targetEventsURL = sessionDir.appendingPathComponent("events.jsonl")
                try eventsData.write(to: targetEventsURL, options: .atomic)
                localEventsURL = targetEventsURL
                eventsAssetDoc = try ScarecrowEventsAsset.decodeCanonicalJSONL(eventsData)
            }

            let counts = eventsAssetDoc?.eventCounts() ?? [:]
            let receipt = PhoneImportReceipt(
                version: PhoneImportReceipt.currentVersion,
                sessionID: sessionID,
                manifestDigest: computedDigest,
                audioSHA256: actualAudioSHA,
                eventsSHA256: manifestDoc.eventsSHA256,
                audioByteCount: manifestDoc.chunkBytes,
                eventsByteCount: manifestDoc.eventsBytes,
                importedAt: Date(),
                eventCounts: counts,
                status: "imported"
            )

            let receiptURL = sessionDir.appendingPathComponent("phone_import.json")
            try receipt.canonicalData().write(to: receiptURL, options: .atomic)

            // Acknowledge package write
            onProgress(.init(
                phase: .acknowledging,
                message: "Acknowledging package \(sessionID)",
                fraction: min(0.95, progressFraction + 0.05)
            ))
            let receiptDigest = try receipt.receiptDigest()
            let ackRecord = try SessionAckRecord(
                sessionID: sessionID,
                receiptDigest: receiptDigest,
                receipt: CKAsset(fileURL: receiptURL),
                acknowledgedAt: receipt.importedAt,
                status: "imported",
                zoneID: zoneID
            ).record()
            _ = try await transport.save(ackRecord)

            importedPackages.append(ScarecrowImportedPackage(
                sessionID: sessionID,
                manifestDigest: computedDigest,
                audioURL: localAudioURL,
                eventsURL: localEventsURL,
                receipt: receipt,
                receiptURL: receiptURL,
                manifestRecordName: manifestRecord.recordID.recordName,
                chunkRecordName: chunkRecord.recordID.recordName,
                eventsRecordName: eventsBySession[sessionID]?.recordID.recordName,
                ackRecordName: ackRecord.recordID.recordName
            ))
        }

        if let finalToken {
            try await cursorStore.saveToken(finalToken, for: zoneID)
        }

        onProgress(.init(phase: .complete, message: "Import complete", fraction: 1.0))
        return importedPackages
    }
}
