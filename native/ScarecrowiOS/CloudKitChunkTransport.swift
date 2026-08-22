import CloudKit
import CryptoKit
import Foundation

/// T9's schema, actually spoken to CloudKit.
///
/// Everything above `CloudKitDatabase` is exercised by tests; the one conformer
/// below it is not, and cannot be until the container exists.  The seam is
/// drawn where it is so that the parts T9 makes normative — the record names,
/// the fields, `savePolicy`, `isLongLived`, and *when* `onPersisted` may fire —
/// stay on the observable side.  A facade that took a bare `CKRecord` and built
/// the operation internally would move all five behind the untestable line and
/// leave T9.1 specified-and-unenforced, which is the failure this repo keeps
/// finding in other clothes.
public protocol CloudKitDatabase: Sendable {
    func modify(_ operation: CKModifyRecordsOperation) async throws
    func fetch(_ operation: CKFetchRecordsOperation) async throws -> [CKRecord.ID: CKRecord]
    func query(_ operation: CKQueryOperation) async throws -> [CKRecord]
    func ensureZone(_ zoneID: CKRecordZone.ID) async throws
}

/// The moment T0.1 is about, made impossible to misreport.
///
/// `longLivedOperationWasPersistedBlock` is the only point at which the phone
/// may write down that an upload exists.  Two things must not happen: it must
/// not fire twice (the ledger would record a second hand-off for one
/// operation), and it must not fire after the operation has finished — a late
/// call would have the phone record a hand-off for an operation that already
/// failed, which is precisely the "an upload may or may not exist" state T0.1
/// exists to keep out of the ledger.
///
/// The gate closes on *both* exits from the save, success and throw, because
/// "the operation finished" is the condition, not "the operation failed".
private final class PersistedOnce: @unchecked Sendable {
    private let lock = NSLock()
    private var open = true
    private let forward: @Sendable (String) -> Void

    init(_ forward: @escaping @Sendable (String) -> Void) { self.forward = forward }

    func fire(_ operationID: String) {
        lock.lock()
        guard open else { return lock.unlock() }
        open = false
        lock.unlock()
        forward(operationID)
    }

    func close() {
        lock.lock()
        open = false
        lock.unlock()
    }
}

public struct CloudKitChunkTransport: ChunkTransport {
    /// T9.  One custom zone in the private database — not for atomicity, which
    /// a seventeen-chunk session never gets anyway, but because a zone-level
    /// change token is how a Mac that has been away for a week discovers what
    /// accumulated.  The default zone offers none.
    public static let zoneName = "scarecrow"

    public enum RecordType {
        public static let manifest = "SessionManifest"
        public static let chunk = "SessionChunk"
        public static let ack = "SessionAck"
    }

    private let database: CloudKitDatabase
    private let deviceID: String
    private let scratch: URL
    private let zoneID: CKRecordZone.ID

    /// No default argument constructs a container.
    ///
    /// Measured on this toolchain rather than assumed: `CKContainer(identifier:)`
    /// with an id the entitlements do not carry does not return nil and does not
    /// throw — it **crashes** at `__allocating_init`.  A defaulted
    /// `database: CloudKitDatabase = CKDatabaseFacade()` would therefore put a
    /// crash in the construction path of every test that names this type, and
    /// the failure would read as "the test target is broken" rather than as a
    /// missing entitlement.  So the database is always injected, and the single
    /// place a real container is built is the facade's own initialiser.
    public init(database: CloudKitDatabase, deviceID: String, scratch: URL) {
        self.database = database
        self.deviceID = deviceID
        self.scratch = scratch
        self.zoneID = CKRecordZone.ID(
            zoneName: CloudKitChunkTransport.zoneName,
            ownerName: CKCurrentUserDefaultName
        )
    }

    // MARK: - Writing

    public func saveManifest(
        _ manifest: SessionManifest,
        json: Data,
        onPersisted: @escaping @Sendable (String) -> Void
    ) async throws {
        // T9: the manifest travels as an asset, not a string field.  `CKAsset`
        // wants a file, and the caller has bytes, so one is written here and
        // removed when CloudKit is done with it.
        let staged = scratch.appendingPathComponent(
            "\(UploadNaming.manifestRecordName(sessionID: manifest.sessionID)).json"
        )
        do {
            try FileManager.default.createDirectory(
                at: scratch, withIntermediateDirectories: true
            )
            try json.write(to: staged, options: .atomic)
        } catch {
            throw TransportRefusal.failed(
                "Could not stage this session's manifest: \(error.localizedDescription)"
            )
        }
        defer { try? FileManager.default.removeItem(at: staged) }

        let record = CKRecord(
            recordType: RecordType.manifest,
            recordID: recordID(UploadNaming.manifestRecordName(sessionID: manifest.sessionID))
        )
        record["session_id"] = manifest.sessionID as NSString
        record["manifest_digest"] = digest(of: json) as NSString
        record["manifest"] = CKAsset(fileURL: staged)
        record["chunk_count"] = manifest.chunkCount as NSNumber
        record["total_bytes"] = manifest.totalBytes as NSNumber
        record["terminal_record_type"] = manifest.terminalRecordType as NSString
        record["device_id"] = deviceID as NSString
        record["v"] = SessionManifest.version as NSNumber

        try await save(record, onPersisted: onPersisted)
    }

    public func saveChunk(
        _ n: Int,
        at url: URL,
        sessionID: String,
        manifestDigest: String,
        onPersisted: @escaping @Sendable (String) -> Void
    ) async throws {
        // `CKAsset(fileURL:)` does not check that the file is there — measured,
        // not assumed: it keeps a URL to a path that does not exist and hands
        // back an asset.  Without this the absence would surface much later as
        // an opaque CloudKit error naming neither the chunk nor the file, so the
        // check is here where the answer is still legible.
        guard FileManager.default.fileExists(atPath: url.path) else {
            throw TransportRefusal.failed(
                "Chunk \(n) of this session is missing from staging and cannot be uploaded."
            )
        }

        let name = UploadNaming.chunkRecordName(
            sessionID: sessionID, manifestDigest: manifestDigest, n: n
        )
        let record = CKRecord(recordType: RecordType.chunk, recordID: recordID(name))
        record["session_id"] = sessionID as NSString
        record["n"] = n as NSNumber
        record["manifest_digest"] = manifestDigest as NSString
        record["bytes"] = CKAsset(fileURL: url)
        // T9 keeps `sha256` as a field so the receiver can *say* a chunk does
        // not belong, rather than only being structurally unable to mix seals.
        record["sha256"] = sha256OfFile(url) as NSString?

        try await save(record, onPersisted: onPersisted)
    }

    private func save(
        _ record: CKRecord,
        onPersisted: @escaping @Sendable (String) -> Void
    ) async throws {
        try await ensureZone()

        let operation = CKModifyRecordsOperation(recordsToSave: [record], recordIDsToDelete: nil)
        // T9.1, normative.  The default is `ifServerRecordUnchanged` (measured:
        // raw value 0, the same as the constant) and it compares change tags.  A
        // record built fresh from a derived id has no change tag — also measured,
        // `recordChangeTag` is nil — so under the default *every* resumed save of
        // an already-present record fails with `serverRecordChanged`, and the
        // resume path T0.1 and T2 both rest on does not work.
        // T9.1 carries a provenance condition since agent-mac's R7.1: `.allKeys`
        // is a blanket overwrite of every field, so it is legal only for a
        // record built entirely from values the writer holds directly.  Both
        // records reaching here qualify -- every field is computed from this
        // phone's own manifest or measured from the staged file, and none is
        // read back from anywhere and re-sent.  A future field sourced from a
        // record CloudKit returned would not qualify and does not belong here.
        operation.savePolicy = .allKeys
        // T0.1.  Defaults to false, so it has to be said.
        operation.configuration.isLongLived = true

        let gate = PersistedOnce(onPersisted)
        let operationID = operation.operationID
        operation.longLivedOperationWasPersistedBlock = { gate.fire(operationID) }

        do {
            try await database.modify(operation)
            gate.close()
        } catch {
            gate.close()
            // T9.2: `serverRecordChanged` is not a conflict under this schema.
            // The name carries the manifest digest and the chunk index, so a
            // record sitting under that name was produced from these bytes —
            // there is nothing to merge and nothing to lose.  The classifier
            // returns no refusal for that case, and no refusal is success.
            if let refusal = CloudKitClassification.refusal(for: error) { throw refusal }
        }
    }

    // MARK: - Asking

    public func chunkExists(
        _ n: Int,
        sessionID: String,
        manifestDigest: String
    ) async -> RecordLookup {
        let name = UploadNaming.chunkRecordName(
            sessionID: sessionID, manifestDigest: manifestDigest, n: n
        )
        do {
            let found = try await database.fetch(
                CKFetchRecordsOperation(recordIDs: [recordID(name)])
            )
            return found.isEmpty ? .absent : .present
        } catch {
            // Three CloudKit codes mean the record is not there and everything
            // else means we could not find out.  The distinction is the
            // classifier's, not this adapter's — inlining it here is how
            // "could not ask" starts being spelled like "not there".
            return CloudKitClassification.lookup(for: error)
        }
    }

    public func acknowledgment(sessionID: String) async -> AcknowledgmentLookup {
        let name = UploadNaming.ackRecordName(sessionID: sessionID)
        do {
            let found = try await database.fetch(
                CKFetchRecordsOperation(recordIDs: [recordID(name)])
            )
            guard let ack = found[recordID(name)] else { return .notYet }
            // An ack whose digest field is missing is still an ack: T5 asks
            // "has any seal of this session been ingested", and the digest says
            // *which* seal, which is diagnostic here rather than load-bearing.
            return .acknowledged(manifestDigest: ack["manifest_digest"] as? String ?? "")
        } catch {
            return CloudKitClassification.acknowledgment(for: error)
        }
    }

    // MARK: - Releasing

    /// T5.  The chunks and the manifest go; the ack stays.
    ///
    /// Found by query rather than by derived name, and the reason is the case
    /// this repo just spent a night on.  Deriving chunk names needs the manifest
    /// digest and the chunk count, both of which live in a ledger that may be
    /// unreadable or gone — which is *exactly* when a release is most needed,
    /// because an orphan record with no legible contents is still occupying
    /// somebody's iCloud.  A query keyed on `session_id` also picks up records
    /// from an earlier seal under a different digest, which a derived name
    /// cannot reach at all.
    ///
    /// This puts a deployment requirement on the schema: `session_id` must be a
    /// queryable field on `SessionChunk` and `SessionManifest`.  That is a
    /// CloudKit Dashboard index, not something code can assert, so it is written
    /// here as well as in the contract.
    public func deleteUploaded(sessionID: String) async throws {
        let predicate = NSPredicate(format: "session_id == %@", sessionID)
        var doomed: [CKRecord.ID] = []
        for type in [RecordType.chunk, RecordType.manifest] {
            let operation = CKQueryOperation(query: CKQuery(recordType: type, predicate: predicate))
            operation.zoneID = zoneID
            operation.desiredKeys = []
            do {
                doomed += try await database.query(operation).map(\.recordID)
            } catch {
                // A query we could not run leaves `doomed` short, and a short
                // `doomed` is not "fewer records to delete" -- it is a delete
                // that silently skips them, reported to the caller as a
                // release that worked.  If both types fail it is worse: the
                // empty-check below turns "we could not ask" into the positive
                // finding that iCloud holds nothing, which is precisely what
                // `release` treats as licence to drop the ledger.
                throw CloudKitClassification.refusal(forOperationThatSavesNothing: error)
            }
        }

        // Nothing under this session id.  A finished answer, not a failure:
        // `.notFound` is what lets the caller drop the record it was tracking.
        guard !doomed.isEmpty else { throw TransportRefusal.notFound }

        let operation = CKModifyRecordsOperation(recordsToSave: nil, recordIDsToDelete: doomed)
        do {
            try await database.modify(operation)
        } catch {
            throw CloudKitClassification.refusal(forOperationThatSavesNothing: error)
        }
    }

    // MARK: - Plumbing

    private func recordID(_ name: String) -> CKRecord.ID {
        CKRecord.ID(recordName: name, zoneID: zoneID)
    }

    private func ensureZone() async throws {
        do {
            try await database.ensureZone(zoneID)
        } catch {
            // No zone means every save after this one lands nowhere, so a
            // swallowed failure here would be a whole session's upload
            // reporting success into a container that has no zone to hold it.
            throw CloudKitClassification.refusal(forOperationThatSavesNothing: error)
        }
    }

    /// The same computation `SessionUploader` performs when it writes the
    /// ledger, deliberately spelled the same way.  Two digests of one manifest
    /// that disagree would put the chunk records under names the resume path
    /// cannot find, and the failure would look like every chunk being absent.
    private func digest(of data: Data) -> String {
        SessionArchive.hex(SHA256.hash(data: data))
    }

    /// Streamed, never `Data(contentsOf:)`.
    ///
    /// A chunk is 45 MiB by default and the phone is the constrained device; a
    /// whole-file read here would be a resident spike at exactly the moment the
    /// process is least likely to survive one.
    ///
    /// Recomputed from the staged file rather than copied out of the manifest,
    /// which is a deliberate choice and not an oversight: the manifest's entry
    /// is a claim about what the sealer produced, and this is a measurement of
    /// what is about to be uploaded.  T9 has the receiver use this field to say
    /// a chunk does not belong, so the field being derived from the same bytes
    /// the receiver will check is the whole of its value.  Restating the
    /// manifest's claim would make the check agree with itself.
    private func sha256OfFile(_ url: URL) -> String? {
        guard let handle = try? FileHandle(forReadingFrom: url) else { return nil }
        defer { try? handle.close() }
        var hasher = SHA256()
        while let block = try? handle.read(upToCount: 1 << 20), !block.isEmpty {
            hasher.update(data: block)
        }
        return SessionArchive.hex(hasher.finalize())
    }
}
