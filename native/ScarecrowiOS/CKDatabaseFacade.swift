import CloudKit
import Foundation

/// The part that is not tested, kept as small as it can be made.
///
/// Most of what this type does is turn CloudKit's completion blocks into
/// `async` and hand the operation to a real database, and the seam's rule is
/// that anything with a judgement in it belongs above this line, where a test
/// can see it.
///
/// This comment used to claim the rule was met — "it contains no decision: no
/// classification, no naming, no policy, no retry."  Three of them are in
/// `query`, and a sentence accounting for an absence is the last thing that
/// makes anyone check whether the absence is real:
///
/// * The cursor is followed to exhaustion.  A caller that stopped at page one
///   would delete some of a session's chunks and leave the rest, which reads
///   afterwards as a release that worked.
/// * `zoneID` and `desiredKeys` are carried onto each follow-up operation and
///   nothing else is.  Complete for the only caller — `deleteUploaded` sets
///   exactly those two — but a caller that set `resultsLimit` would silently
///   lose it from page two on.
/// * Records accumulate through a dictionary keyed by id, so a duplicate within
///   a page collapses and page order is not preserved.  Harmless while nothing
///   here sets `sortDescriptors`, and nothing does.
///
/// They stay below the line because moving them above it would cost more than
/// it buys.  `CKQueryOperation.Cursor` has no public initialiser, so no test can
/// script a second page; a seam generic over the cursor type would be exercised
/// only at a type production never uses, and a mutation in the real
/// instantiation would survive every test written against it.  Open in TASKS.md
/// rather than half-solved here.
///
/// **Nothing here has ever run against a real container.**  It is written from
/// the SDK headers and cannot be exercised until the iCloud entitlement exists,
/// which is a Developer Program action rather than a code change.  Treat every
/// line as unverified.
public struct CKDatabaseFacade: CloudKitDatabase {
    private let database: CKDatabase

    /// The only place in this module that a `CKContainer` is constructed.
    ///
    /// Measured, not assumed: `CKContainer(identifier:)` with an id the
    /// entitlements do not carry **crashes** at `__allocating_init` — it does
    /// not return nil and does not throw.  So this initialiser is the whole of
    /// the blast radius for a missing entitlement, and it must never be reached
    /// from a default argument, a stored property initialiser, or anything else
    /// that runs before the app has decided to use iCloud.
    public init(containerIdentifier: String) {
        self.database = CKContainer(identifier: containerIdentifier).privateCloudDatabase
    }

    /// Injectable so a caller that already holds a database — an app that got
    /// one from `CKContainer.default()`, a future shared-database path — does
    /// not have to go back through an identifier.
    public init(database: CKDatabase) {
        self.database = database
    }

    public func modify(_ operation: CKModifyRecordsOperation) async throws {
        try await withCheckedThrowingContinuation { continuation in
            operation.modifyRecordsResultBlock = { continuation.resume(with: $0) }
            database.add(operation)
        }
    }

    public func fetch(
        _ operation: CKFetchRecordsOperation
    ) async throws -> [CKRecord.ID: CKRecord] {
        try await withCheckedThrowingContinuation { continuation in
            // Collected per record rather than read out of the completion
            // block's aggregate, because a fetch of several ids can succeed for
            // some and fail for others, and the per-record result is where that
            // distinction survives.  A record that failed is simply not in the
            // dictionary; the caller's question is "is it there", and an error
            // that reached only one id is not an answer about the others.
            let found = Collected()
            operation.perRecordResultBlock = { id, result in
                if case let .success(record) = result { found.add(id, record) }
            }
            operation.fetchRecordsResultBlock = { result in
                switch result {
                case .success: continuation.resume(returning: found.snapshot)
                case let .failure(error): continuation.resume(throwing: error)
                }
            }
            database.add(operation)
        }
    }

    public func query(_ operation: CKQueryOperation) async throws -> [CKRecord] {
        // A query is paginated, and a caller that stops at the first page would
        // delete some of a session's chunks and leave the rest — which reads
        // afterwards as a release that worked.  So the cursor is followed to
        // exhaustion here rather than left to the caller to remember.
        var records: [CKRecord] = []
        var next: CKQueryOperation? = operation
        while let current = next {
            let (page, cursor) = try await runPage(current)
            records += page
            next = cursor.map { cursorOperation in
                let following = CKQueryOperation(cursor: cursorOperation)
                following.zoneID = current.zoneID
                following.desiredKeys = current.desiredKeys
                return following
            }
        }
        return records
    }

    private func runPage(
        _ operation: CKQueryOperation
    ) async throws -> ([CKRecord], CKQueryOperation.Cursor?) {
        try await withCheckedThrowingContinuation { continuation in
            let found = Collected()
            operation.recordMatchedBlock = { id, result in
                if case let .success(record) = result { found.add(id, record) }
            }
            operation.queryResultBlock = { result in
                switch result {
                case let .success(cursor):
                    continuation.resume(returning: (Array(found.snapshot.values), cursor))
                case let .failure(error):
                    continuation.resume(throwing: error)
                }
            }
            database.add(operation)
        }
    }

    public func ensureZone(_ zoneID: CKRecordZone.ID) async throws {
        let operation = CKModifyRecordZonesOperation(
            recordZonesToSave: [CKRecordZone(zoneID: zoneID)], recordZoneIDsToDelete: nil
        )
        try await withCheckedThrowingContinuation { continuation in
            operation.modifyRecordZonesResultBlock = { continuation.resume(with: $0) }
            database.add(operation)
        }
    }
}

/// CloudKit's per-record blocks arrive on its own queue, so the accumulator
/// they write into is shared mutable state and needs saying so.
private final class Collected: @unchecked Sendable {
    private let lock = NSLock()
    private var records: [CKRecord.ID: CKRecord] = [:]

    func add(_ id: CKRecord.ID, _ record: CKRecord) {
        lock.lock()
        records[id] = record
        lock.unlock()
    }

    var snapshot: [CKRecord.ID: CKRecord] {
        lock.lock()
        defer { lock.unlock() }
        return records
    }
}
