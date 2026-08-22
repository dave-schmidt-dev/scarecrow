import CloudKit
import CryptoKit
import XCTest

/// What can be tested without an iCloud container, which is more than it looks.
///
/// `CKRecord`, `CKRecord.ID`, `CKModifyRecordsOperation`, `CKQueryOperation` and
/// `CKAsset` all construct with no entitlement — measured on this toolchain, not
/// assumed.  Only `CKContainer` does not, and it does not fail politely: it
/// crashes at `__allocating_init`.  That single fact is what puts the seam at
/// `CloudKitDatabase` rather than one level lower, and it is why nothing in this
/// file names a container.
///
/// What is *not* tested here, stated plainly so a green run is not read as more
/// than it is: **no bytes have ever moved through real CloudKit.**  Everything
/// below drives a fake.
final class CloudKitChunkTransportTests: XCTestCase {
    private var scratch: URL!

    override func setUpWithError() throws {
        scratch = URL(fileURLWithPath: NSTemporaryDirectory())
            .appendingPathComponent("scarecrow-ck-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: scratch, withIntermediateDirectories: true)
    }

    override func tearDownWithError() throws {
        try? FileManager.default.removeItem(at: scratch)
    }

    // MARK: - The fake

    /// Captures the operation rather than the record, because the operation is
    /// where T9.1 and T0.1 live.  A fake that accepted a bare `CKRecord` could
    /// not observe either.
    private final class FakeDatabase: CloudKitDatabase, @unchecked Sendable {
        enum PersistedTiming { case never, duringModify, twiceDuringModify }

        var modifyError: Error?
        var fetchError: Error?
        var queryError: Error?
        var zoneError: Error?
        var fetched: [CKRecord.ID: CKRecord] = [:]
        var queryResults: [String: [CKRecord]] = [:]
        var persistedTiming: PersistedTiming = .never

        private(set) var modifies: [CKModifyRecordsOperation] = []
        private(set) var queriedTypes: [String] = []
        private(set) var zonesEnsured: [CKRecordZone.ID] = []
        private(set) var manifestAssetBytes: Data?
        /// Kept so a test can fire it *after* the save has returned, which is
        /// the only way to reach T0.1's forbidden case: from inside `modify`
        /// there is no "after", and a `defer` here would run before the adapter
        /// regains control and closes its gate.
        private(set) var persistedBlock: (() -> Void)?

        func modify(_ operation: CKModifyRecordsOperation) async throws {
            modifies.append(operation)
            persistedBlock = operation.longLivedOperationWasPersistedBlock
            // Read the asset while the file is still staged.  The adapter
            // removes it on the way out, and CloudKit reads it at a time of its
            // choosing, so "the bytes were there when we handed it over" is the
            // only thing a fake can honestly check.
            if let asset = operation.recordsToSave?.first?["manifest"] as? CKAsset,
               let url = asset.fileURL {
                manifestAssetBytes = try? Data(contentsOf: url)
            }
            switch persistedTiming {
            case .never: break
            case .duringModify: operation.longLivedOperationWasPersistedBlock?()
            case .twiceDuringModify:
                operation.longLivedOperationWasPersistedBlock?()
                operation.longLivedOperationWasPersistedBlock?()
            }
            if let modifyError { throw modifyError }
        }

        func fetch(_ operation: CKFetchRecordsOperation) async throws -> [CKRecord.ID: CKRecord] {
            if let fetchError { throw fetchError }
            let wanted = Set(operation.recordIDs ?? [])
            return fetched.filter { wanted.contains($0.key) }
        }

        func query(_ operation: CKQueryOperation) async throws -> [CKRecord] {
            if let queryError { throw queryError }
            let type = operation.query?.recordType ?? ""
            queriedTypes.append(type)
            return queryResults[type] ?? []
        }

        func ensureZone(_ zoneID: CKRecordZone.ID) async throws {
            zonesEnsured.append(zoneID)
            if let zoneError { throw zoneError }
        }
    }

    // MARK: - Helpers

    private func makeTransport(_ database: FakeDatabase) -> CloudKitChunkTransport {
        CloudKitChunkTransport(database: database, deviceID: "phone-1", scratch: scratch)
    }

    private func ckError(_ code: CKError.Code) -> NSError {
        NSError(domain: CKError.errorDomain, code: code.rawValue, userInfo: nil)
    }

    private func stagedChunk(_ bytes: Data = Data([0xDE, 0xAD, 0xBE, 0xEF])) throws -> URL {
        let url = scratch.appendingPathComponent("chunk-7.bin")
        try bytes.write(to: url)
        return url
    }

    private func manifest() -> SessionManifest {
        SessionManifest(
            sessionID: "2026-08-18_09-00-00",
            chunkBytes: 45 * 1024 * 1024,
            chunkCount: 2,
            chunks: [
                ArchiveChunkEntry(n: 0, sha256: "aa"),
                ArchiveChunkEntry(n: 1, sha256: "bb"),
            ],
            files: [
                ArchiveFileEntry(
                    name: "audio.wav", offset: 0, bytes: 1024, sha256: "cc", unreadable: nil
                )
            ],
            terminalRecordType: "session_end"
        )
    }

    private func zoned(_ name: String) -> CKRecord.ID {
        CKRecord.ID(
            recordName: name,
            zoneID: CKRecordZone.ID(
                zoneName: CloudKitChunkTransport.zoneName, ownerName: CKCurrentUserDefaultName
            )
        )
    }

    // MARK: - T9.1: the save policy is the contract, so a test must see it

    func test_a_chunk_is_saved_with_allKeys_and_not_the_default_policy() async throws {
        let database = FakeDatabase()
        let url = try stagedChunk()

        try await makeTransport(database).saveChunk(
            7, at: url, sessionID: "s", manifestDigest: "abcdef0123456789ff"
        ) { _ in }

        let operation = try XCTUnwrap(database.modifies.first)
        XCTAssertEqual(
            operation.savePolicy, .allKeys,
            """
            T9.1: a record built fresh from a derived id carries no change tag, so \
            under the default ifServerRecordUnchanged every resumed save of an \
            already-present record fails and the whole resume path stops working.
            """
        )
        XCTAssertNotEqual(operation.savePolicy, .ifServerRecordUnchanged)
    }

    func test_a_save_is_long_lived_because_the_default_is_not() async throws {
        let database = FakeDatabase()
        let url = try stagedChunk()

        try await makeTransport(database).saveChunk(
            7, at: url, sessionID: "s", manifestDigest: "abcdef0123456789ff"
        ) { _ in }

        XCTAssertTrue(
            try XCTUnwrap(database.modifies.first).configuration.isLongLived,
            "isLongLived defaults to false, so an upload that outlives the app has to say so"
        )
    }

    // MARK: - T9: the custom zone

    func test_the_custom_zone_is_created_before_anything_is_written_to_it() async throws {
        let database = FakeDatabase()
        let url = try stagedChunk()

        try await makeTransport(database).saveChunk(
            7, at: url, sessionID: "s", manifestDigest: "abcdef0123456789ff"
        ) { _ in }

        XCTAssertEqual(
            database.zonesEnsured.map(\.zoneName), ["scarecrow"],
            "a save into a zone that does not exist fails, and the phone cannot create it later"
        )
    }

    func test_a_zone_that_could_not_be_created_stops_the_save_rather_than_being_swallowed() async throws {
        let database = FakeDatabase()
        database.zoneError = ckError(.quotaExceeded)
        let url = try stagedChunk()

        do {
            try await makeTransport(database).saveChunk(
                7, at: url, sessionID: "s", manifestDigest: "abcdef0123456789ff"
            ) { _ in }
            XCTFail("expected the zone failure to reach the caller")
        } catch let refusal as TransportRefusal {
            XCTAssertEqual(refusal, .quotaExceeded)
        }
        XCTAssertEqual(
            database.modifies.count, 0,
            "the record was sent to a zone we already knew did not exist"
        )
    }

    // MARK: - T9: names and fields

    func test_a_chunk_record_carries_the_name_and_fields_the_contract_names() async throws {
        let database = FakeDatabase()
        let bytes = Data("the actual chunk".utf8)
        let url = try stagedChunk(bytes)

        try await makeTransport(database).saveChunk(
            7, at: url, sessionID: "2026-08-18_09-00-00", manifestDigest: "abcdef0123456789ff"
        ) { _ in }

        let record = try XCTUnwrap(database.modifies.first?.recordsToSave?.first)
        XCTAssertEqual(record.recordType, "SessionChunk")
        XCTAssertEqual(
            record.recordID.recordName, "chunk-2026-08-18_09-00-00-abcdef0123456789-7",
            "the digest is truncated to 16 characters in the name, per T9"
        )
        XCTAssertEqual(
            record.recordID.zoneID.zoneName, "scarecrow",
            "the default zone has no change token, which is the whole reason for a custom zone"
        )
        XCTAssertEqual(record["session_id"] as? String, "2026-08-18_09-00-00")
        XCTAssertEqual(record["n"] as? Int, 7)
        XCTAssertEqual(record["manifest_digest"] as? String, "abcdef0123456789ff")
        XCTAssertNotNil(record["bytes"] as? CKAsset, "the chunk travels as an asset")
        XCTAssertEqual(
            record["sha256"] as? String,
            SessionArchive.hex(SHA256.hash(data: bytes)),
            "the field must be the digest of the bytes being uploaded, not a restated claim"
        )
    }

    func test_a_manifest_record_carries_the_json_as_an_asset_and_is_then_cleaned_up() async throws {
        let database = FakeDatabase()
        let subject = manifest()
        let json = try subject.jsonData()

        try await makeTransport(database).saveManifest(subject, json: json) { _ in }

        let record = try XCTUnwrap(database.modifies.first?.recordsToSave?.first)
        XCTAssertEqual(record.recordType, "SessionManifest")
        XCTAssertEqual(record.recordID.recordName, "manifest-2026-08-18_09-00-00")
        XCTAssertEqual(
            record["manifest_digest"] as? String,
            SessionArchive.hex(SHA256.hash(data: json)),
            "a digest computed differently here would name chunks the resume path cannot find"
        )
        XCTAssertEqual(record["chunk_count"] as? Int, 2)
        XCTAssertEqual(record["total_bytes"] as? Int, 1024)
        XCTAssertEqual(record["terminal_record_type"] as? String, "session_end")
        XCTAssertEqual(record["device_id"] as? String, "phone-1")
        XCTAssertEqual(
            database.manifestAssetBytes, json,
            "the asset must hold the manifest bytes at the moment it is handed over"
        )
        XCTAssertEqual(
            try FileManager.default.contentsOfDirectory(atPath: scratch.path)
                .filter { $0.hasSuffix(".json") },
            [],
            "the staged manifest is left behind on every upload"
        )
    }

    // MARK: - T0.1: when the phone may write down that an upload exists

    func test_the_operation_id_reaches_the_ledger_only_when_cloudkit_persisted_it() async throws {
        let database = FakeDatabase()
        database.persistedTiming = .duringModify
        let url = try stagedChunk()
        let seen = Captured()

        try await makeTransport(database).saveChunk(
            7, at: url, sessionID: "s", manifestDigest: "abcdef0123456789ff"
        ) { seen.record($0) }

        XCTAssertEqual(seen.count, 1)
        XCTAssertEqual(
            seen.first, database.modifies.first?.operationID,
            "the ledger must record the id of the operation that was actually persisted"
        )
    }

    func test_an_upload_cloudkit_never_persisted_is_never_written_down() async throws {
        let database = FakeDatabase()
        database.persistedTiming = .never
        let url = try stagedChunk()
        let seen = Captured()

        try await makeTransport(database).saveChunk(
            7, at: url, sessionID: "s", manifestDigest: "abcdef0123456789ff"
        ) { seen.record($0) }

        XCTAssertEqual(
            seen.count, 0,
            """
            T0.1: before the persisted block, the true statement is "an upload may \
            or may not exist", and that is not a thing the ledger may say.
            """
        )
    }

    func test_a_persisted_callback_after_the_operation_finished_is_refused() async throws {
        let database = FakeDatabase()
        database.modifyError = ckError(.networkUnavailable)
        let url = try stagedChunk()
        let seen = Captured()

        do {
            try await makeTransport(database).saveChunk(
                7, at: url, sessionID: "s", manifestDigest: "abcdef0123456789ff"
            ) { seen.record($0) }
            XCTFail("a network failure should have thrown")
        } catch {
            // expected
        }

        // The operation has finished and failed. CloudKit calling back now is
        // the case T0.1 forbids, and a fake is the only place it can be staged.
        database.persistedBlock?()

        XCTAssertEqual(
            seen.count, 0,
            """
            A late callback would have the phone record a hand-off for an operation \
            that had already failed -- the exact state T0.1 keeps out of the ledger.
            """
        )
    }

    /// And the same after a save that *succeeded*, so the gate is not mistaken
    /// for error handling. The condition is "the operation finished", and a
    /// guard that only closed on failure would pass the test above and still be
    /// wrong every time an upload worked.
    func test_a_persisted_callback_after_a_successful_save_is_also_refused() async throws {
        let database = FakeDatabase()
        database.persistedTiming = .never
        let url = try stagedChunk()
        let seen = Captured()

        try await makeTransport(database).saveChunk(
            7, at: url, sessionID: "s", manifestDigest: "abcdef0123456789ff"
        ) { seen.record($0) }

        database.persistedBlock?()

        XCTAssertEqual(seen.count, 0)
    }

    func test_a_persisted_callback_fired_twice_is_written_down_once() async throws {
        let database = FakeDatabase()
        database.persistedTiming = .twiceDuringModify
        let url = try stagedChunk()
        let seen = Captured()

        try await makeTransport(database).saveChunk(
            7, at: url, sessionID: "s", manifestDigest: "abcdef0123456789ff"
        ) { seen.record($0) }

        XCTAssertEqual(seen.count, 1, "one operation is one hand-off")
    }

    // MARK: - T9.2 and the classifier, actually in the path

    func test_a_record_already_there_is_success_and_not_a_conflict() async throws {
        let database = FakeDatabase()
        database.modifyError = ckError(.serverRecordChanged)
        let url = try stagedChunk()

        // T9.2: the name carries the digest and the index, so a record under
        // that name was produced from these bytes.  Nothing to merge.
        try await makeTransport(database).saveChunk(
            7, at: url, sessionID: "s", manifestDigest: "abcdef0123456789ff"
        ) { _ in }
    }

    func test_a_full_account_reaches_the_caller_as_quota_and_not_as_a_generic_failure() async throws {
        let database = FakeDatabase()
        database.modifyError = ckError(.quotaExceeded)
        let url = try stagedChunk()

        do {
            try await makeTransport(database).saveChunk(
                7, at: url, sessionID: "s", manifestDigest: "abcdef0123456789ff"
            ) { _ in }
            XCTFail("a full account should have thrown")
        } catch let refusal as TransportRefusal {
            XCTAssertEqual(
                refusal, .quotaExceeded,
                "T7: no backoff clears this one, so it must not arrive as a retryable failure"
            )
        }
    }

    func test_a_missing_chunk_file_is_refused_before_anything_is_sent() async throws {
        let database = FakeDatabase()
        let absent = scratch.appendingPathComponent("never-materialised.bin")

        do {
            try await makeTransport(database).saveChunk(
                7, at: absent, sessionID: "s", manifestDigest: "abcdef0123456789ff"
            ) { _ in }
            XCTFail("a missing chunk should have been refused")
        } catch let refusal as TransportRefusal {
            guard case let .failed(why) = refusal else {
                return XCTFail("expected a failure naming the chunk, got \(refusal)")
            }
            XCTAssertTrue(why.contains("7"), "the reason should name which chunk: \(why)")
        }
        XCTAssertEqual(
            database.modifies.count, 0,
            "CKAsset does not check the file exists, so an unchecked absence becomes an upload"
        )
    }

    // MARK: - Asking

    func test_a_chunk_that_is_there_and_one_that_is_not_read_differently() async throws {
        let database = FakeDatabase()
        let name = "chunk-s-abcdef0123456789-7"
        database.fetched = [zoned(name): CKRecord(recordType: "SessionChunk", recordID: zoned(name))]

        let present = await makeTransport(database).chunkExists(
            7, sessionID: "s", manifestDigest: "abcdef0123456789ff"
        )
        XCTAssertEqual(present, .present)

        let absent = await makeTransport(database).chunkExists(
            8, sessionID: "s", manifestDigest: "abcdef0123456789ff"
        )
        XCTAssertEqual(absent, .absent)
    }

    func test_a_lookup_that_could_not_reach_icloud_is_not_an_absent_chunk() async throws {
        let database = FakeDatabase()
        database.fetchError = ckError(.networkUnavailable)

        let lookup = await makeTransport(database).chunkExists(
            7, sessionID: "s", manifestDigest: "abcdef0123456789ff"
        )

        guard case .unavailable = lookup else {
            return XCTFail("a network failure read as evidence about the chunk: \(lookup)")
        }
    }

    func test_an_acknowledgment_carries_the_seal_the_mac_holds() async throws {
        let database = FakeDatabase()
        let ack = CKRecord(recordType: "SessionAck", recordID: zoned("ack-s"))
        ack["manifest_digest"] = "abcdef0123456789ff" as NSString
        database.fetched = [zoned("ack-s"): ack]

        let lookup = await makeTransport(database).acknowledgment(sessionID: "s")

        XCTAssertEqual(lookup, .acknowledged(manifestDigest: "abcdef0123456789ff"))
    }

    func test_a_missing_acknowledgment_is_not_yet_and_an_unreachable_one_is_not() async throws {
        let database = FakeDatabase()
        let missing = await makeTransport(database).acknowledgment(sessionID: "s")
        XCTAssertEqual(missing, .notYet)

        database.fetchError = ckError(.networkUnavailable)
        let unreachable = await makeTransport(database).acknowledgment(sessionID: "s")
        guard case .unavailable = unreachable else {
            return XCTFail("T5: an unreachable Mac must not read as an unacknowledged one")
        }
    }

    // MARK: - T5: releasing

    func test_releasing_removes_the_chunks_and_the_manifest_and_leaves_the_ack() async throws {
        let database = FakeDatabase()
        database.queryResults = [
            "SessionChunk": [
                CKRecord(recordType: "SessionChunk", recordID: zoned("chunk-s-abcdef0123456789-0")),
                CKRecord(recordType: "SessionChunk", recordID: zoned("chunk-s-abcdef0123456789-1")),
            ],
            "SessionManifest": [
                CKRecord(recordType: "SessionManifest", recordID: zoned("manifest-s"))
            ],
        ]

        try await makeTransport(database).deleteUploaded(sessionID: "s")

        let deleted = try XCTUnwrap(database.modifies.first?.recordIDsToDelete).map(\.recordName)
        XCTAssertEqual(Set(deleted), [
            "chunk-s-abcdef0123456789-0", "chunk-s-abcdef0123456789-1", "manifest-s",
        ])
        XCTAssertFalse(
            database.queriedTypes.contains("SessionAck"),
            """
            T5: the ack stays. It is a few hundred bytes against 45 MiB chunks and \
            the only durable record that the session was delivered.
            """
        )
    }

    func test_releasing_a_session_icloud_does_not_hold_is_finished_rather_than_failed() async throws {
        let database = FakeDatabase()

        do {
            try await makeTransport(database).deleteUploaded(sessionID: "s")
            XCTFail("expected notFound")
        } catch let refusal as TransportRefusal {
            XCTAssertEqual(
                refusal, .notFound,
                """
                A delete that found nothing has achieved what it was for. Folding it \
                into .failed is what left ReleaseOutcome.nothingToRelease unreachable.
                """
            )
        }
    }

    func test_a_release_that_could_not_reach_icloud_is_not_a_session_that_is_gone() async throws {
        let database = FakeDatabase()
        database.queryError = ckError(.networkUnavailable)

        do {
            try await makeTransport(database).deleteUploaded(sessionID: "s")
            XCTFail("expected a refusal")
        } catch let refusal as TransportRefusal {
            guard case .unavailable = refusal else {
                return XCTFail(
                    "an unreachable iCloud read as an empty one, which drops the orphan record: \(refusal)"
                )
            }
        }
    }

    // MARK: - The nil that only a save may read

    // `CloudKitClassification.refusal(for:)` returns nil for `serverRecordChanged`
    // because a save that lost to an existing record still got its bytes up
    // there.  Nothing below is a save.  Here the same nil means the error was
    // dropped and the operation returned as though it had worked -- and each of
    // these three then reads, one layer up, as a session iCloud no longer holds.
    //
    // Every pre-existing test on these paths used `.networkUnavailable` or
    // `.quotaExceeded`, which classify non-nil and throw either way, so all of
    // them passed over this.

    func test_a_delete_that_lost_a_version_race_is_not_a_release_that_worked() async throws {
        let database = FakeDatabase()
        database.queryResults = [
            "SessionChunk": [
                CKRecord(recordType: "SessionChunk", recordID: zoned("chunk-s-abcdef0123456789-0"))
            ],
        ]
        database.modifyError = ckError(.serverRecordChanged)

        do {
            try await makeTransport(database).deleteUploaded(sessionID: "s")
            XCTFail(
                """
                deleteUploaded returned normally, so release() falls through to .released, \
                removes the ledger, and releaseOrphans deletes the orphan file -- while the \
                chunks are still in the user's iCloud with nothing on the phone recording it.
                """
            )
        } catch let refusal as TransportRefusal {
            guard case .unavailable = refusal else {
                return XCTFail("a delete of unknown outcome must stay retryable, got: \(refusal)")
            }
        }
    }

    func test_a_partly_failed_delete_is_not_a_release_that_worked() async throws {
        // The realistic shape: one operation, several ids, a partial error whose
        // substantive items are all `serverRecordChanged`.  That resolves to
        // `.alreadyPresent` under the severity order in `unwrapPartial`, so it
        // reaches the caller by the same route as the single-error case above.
        let database = FakeDatabase()
        database.queryResults = [
            "SessionChunk": [
                CKRecord(recordType: "SessionChunk", recordID: zoned("chunk-s-abcdef0123456789-0")),
                CKRecord(recordType: "SessionChunk", recordID: zoned("chunk-s-abcdef0123456789-1")),
            ],
        ]
        database.modifyError = NSError(
            domain: CKError.errorDomain,
            code: CKError.Code.partialFailure.rawValue,
            userInfo: [CKPartialErrorsByItemIDKey: [
                zoned("chunk-s-abcdef0123456789-0"): ckError(.serverRecordChanged),
                zoned("chunk-s-abcdef0123456789-1"): ckError(.serverRecordChanged),
            ]]
        )

        do {
            try await makeTransport(database).deleteUploaded(sessionID: "s")
            XCTFail("a partial delete failure was reported to the caller as a completed release")
        } catch let refusal as TransportRefusal {
            guard case .unavailable = refusal else {
                return XCTFail("expected a retryable refusal, got: \(refusal)")
            }
        }
    }

    func test_a_query_that_lost_a_version_race_is_not_an_empty_iCloud() async throws {
        // Worse than the delete case: a swallowed query leaves `doomed` empty,
        // and the empty-check turns "we could not ask" into the positive finding
        // `.notFound` -- which `release` catches specifically to drop the ledger.
        let database = FakeDatabase()
        database.queryError = ckError(.serverRecordChanged)

        do {
            try await makeTransport(database).deleteUploaded(sessionID: "s")
            XCTFail("expected a refusal")
        } catch let refusal as TransportRefusal {
            XCTAssertNotEqual(
                refusal, .notFound,
                "a query we could not run reported that iCloud holds nothing"
            )
            guard case .unavailable = refusal else {
                return XCTFail("expected a retryable refusal, got: \(refusal)")
            }
        }
    }

    func test_a_zone_creation_that_lost_a_version_race_still_stops_the_save() async throws {
        let database = FakeDatabase()
        database.zoneError = ckError(.serverRecordChanged)
        let url = try stagedChunk()

        do {
            try await makeTransport(database).saveChunk(
                7, at: url, sessionID: "s", manifestDigest: "abcdef0123456789ff"
            ) { _ in }
            XCTFail("the zone failure was swallowed and the save proceeded")
        } catch let refusal as TransportRefusal {
            guard case .unavailable = refusal else {
                return XCTFail("expected a retryable refusal, got: \(refusal)")
            }
        }
        XCTAssertEqual(
            database.modifies.count, 0,
            "a record was sent to a zone whose creation we never confirmed"
        )
    }
}

/// A `@Sendable` closure cannot capture a local `var`, and an `inout` counter
/// would not survive the escape.  This is the smallest thing that can.
private final class Captured: @unchecked Sendable {
    private let lock = NSLock()
    private var ids: [String] = []

    func record(_ id: String) {
        lock.lock()
        ids.append(id)
        lock.unlock()
    }

    var count: Int {
        lock.lock()
        defer { lock.unlock() }
        return ids.count
    }

    var first: String? {
        lock.lock()
        defer { lock.unlock() }
        return ids.first
    }
}
