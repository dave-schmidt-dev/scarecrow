import CryptoKit
import XCTest

/// Sealing is the step that decides what a Mac will believe about a recording it
/// never saw being made, so these tests are mostly about the manifest being an
/// honest description of bytes rather than a plausible one.
///
/// The chunk boundaries are exercised at 16 bytes rather than 45 MiB.  That is
/// the whole reason `chunkBytes` is a parameter: a boundary test at the real
/// size would need a gigabyte of fixture to cross two of them.
final class SessionArchiveTests: XCTestCase {
    private var root: URL!
    private var staging: URL!

    override func setUpWithError() throws {
        let unique = UUID().uuidString
        root = URL(fileURLWithPath: NSTemporaryDirectory())
            .appendingPathComponent("scarecrow-ios-archive-\(unique)")
        staging = URL(fileURLWithPath: NSTemporaryDirectory())
            .appendingPathComponent("scarecrow-ios-staging-\(unique)")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: staging, withIntermediateDirectories: true)
    }

    override func tearDownWithError() throws {
        try? FileManager.default.removeItem(at: root)
        try? FileManager.default.removeItem(at: staging)
    }

    // MARK: - Fixtures

    /// A closed session.  `files` is written as given; the transcript is added
    /// automatically because a session without one is never eligible.
    @discardableResult
    private func makeClosedSession(
        _ name: String = "2026-08-21_15-04-05",
        terminalType: String? = "session_metrics",
        marker: Bool = false,
        files: [String: Data] = [:]
    ) throws -> URL {
        let directory = root.appendingPathComponent(name)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        for (fileName, data) in files {
            try data.write(to: directory.appendingPathComponent(fileName))
        }
        var lines = ["{\"type\":\"session_start\",\"schema_version\":1}"]
        if let terminalType {
            lines.append("{\"type\":\"\(terminalType)\",\"schema_version\":1,\"terminal\":true}")
        }
        try Data(lines.joined(separator: "\n").utf8)
            .write(to: directory.appendingPathComponent("transcript.jsonl"))
        if marker {
            try Data("{\"phase\":\"recording\"}".utf8)
                .write(to: directory.appendingPathComponent(".active"))
        }
        return directory
    }

    private func sha256(_ data: Data) -> String {
        SessionArchive.hex(SHA256.hash(data: data))
    }

    /// The concatenation the manifest describes, rebuilt from the manifest's own
    /// declared order and read straight off disk.  Deliberately not rebuilt from
    /// the test's idea of the order: what is being checked is that the offsets
    /// the manifest publishes address the bytes it claims they do.
    private func concatenation(of manifest: SessionManifest, in directory: URL) throws -> Data {
        var bytes = Data()
        for file in manifest.files {
            XCTAssertEqual(file.offset, bytes.count, "offsets must be contiguous from zero")
            bytes += try Data(contentsOf: directory.appendingPathComponent(file.name))
        }
        return bytes
    }

    // MARK: - Eligibility

    func testAHeldSessionIsNotSealedEvenWhenItsTranscriptEndedTerminally() throws {
        // The interesting shape, not the easy one: the transcript says the
        // session finished and the marker says a writer still owns it.  R5
        // clause 3 makes the marker decisive, and a predicate that reached the
        // terminal record first would send a directory somebody is writing to.
        let directory = try makeClosedSession(marker: true)
        XCTAssertEqual(SessionArchive.eligibility(of: directory, protectedDataAvailable: { true }), .failure(.stillHeld))
        XCTAssertThrowsError(try SessionArchive.seal(session: directory, protectedDataAvailable: { true })) { error in
            XCTAssertEqual(error as? ArchiveRefusal, .stillHeld)
        }
    }

    func testASessionWithNoTerminalRecordIsNotSealed() throws {
        let directory = try makeClosedSession(terminalType: nil)
        XCTAssertEqual(SessionArchive.eligibility(of: directory, protectedDataAvailable: { true }), .failure(.noTerminalRecord))
    }

    func testASessionWithNoTranscriptIsNotSealed() throws {
        let directory = root.appendingPathComponent("2026-08-21_16-00-00")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        XCTAssertEqual(SessionArchive.eligibility(of: directory, protectedDataAvailable: { true }), .failure(.noTranscript))
    }

    func testAnAbandonedSessionIsEligibleAndSaysSo() throws {
        // The sweep's whole purpose: a session nothing closed still transfers,
        // as evidence.  If this ever refused, every session rescued by the
        // launch sweep would be stranded on the phone.
        let directory = try makeClosedSession(terminalType: "session_abandoned")
        XCTAssertEqual(SessionArchive.eligibility(of: directory, protectedDataAvailable: { true }), .success("session_abandoned"))
        let manifest = try SessionArchive.seal(session: directory, protectedDataAvailable: { true })
        XCTAssertEqual(manifest.terminalRecordType, "session_abandoned")
    }

    func testAnUnrecognisedTerminalTypeIsStillEligibleAndIsCarriedVerbatim() throws {
        // Pins the decision rather than the behaviour that happens to fall out:
        // eligibility asks whether the session ended, not how.  Refusing here
        // would strand a session written by a newer build, and the receiver is
        // the one that adjudicates the type anyway — so the type is carried
        // out unaltered for a caller to deal with.
        let directory = try makeClosedSession(terminalType: "session_truncated_by_a_later_build")
        XCTAssertEqual(
            SessionArchive.eligibility(of: directory, protectedDataAvailable: { true }),
            .success("session_truncated_by_a_later_build")
        )
        let manifest = try SessionArchive.seal(session: directory, protectedDataAvailable: { true })
        XCTAssertEqual(manifest.terminalRecordType, "session_truncated_by_a_later_build")
    }

    func testASubdirectoryIsRefusedRatherThanSkipped() throws {
        // A directory cannot be represented in a flat manifest, and T3 makes the
        // receiver reject anything the manifest did not list.  Skipping it would
        // mean a transfer that verifies while quietly leaving data behind.
        let directory = try makeClosedSession(files: ["audio.wav": Data(repeating: 7, count: 8)])
        try FileManager.default.createDirectory(
            at: directory.appendingPathComponent("segments"),
            withIntermediateDirectories: true
        )
        XCTAssertThrowsError(try SessionArchive.seal(session: directory, protectedDataAvailable: { true })) { error in
            XCTAssertEqual(error as? ArchiveRefusal, .unexpectedDirectory("segments"))
        }
    }

    // MARK: - Manifest

    func testTheManifestDeclaresEveryFileWithContiguousOffsetsAndItsOwnDigest() throws {
        let audio = Data(repeating: 0xAB, count: 30)
        let incomplete = Data()
        let directory = try makeClosedSession(files: [
            "audio.wav": audio,
            "audio.wav.incomplete": incomplete,
        ])
        let transcript = try Data(contentsOf: directory.appendingPathComponent("transcript.jsonl"))

        let manifest = try SessionArchive.seal(session: directory, protectedDataAvailable: { true })

        // Sorted by name, which is the sender's free choice precisely because
        // T3 gives every file an explicit offset.  Pinned so a change to the
        // order is a decision someone makes, not one that drifts in.
        XCTAssertEqual(
            manifest.files.map(\.name),
            ["audio.wav", "audio.wav.incomplete", "transcript.jsonl"]
        )
        XCTAssertEqual(manifest.files.map(\.offset), [0, 30, 30])
        XCTAssertEqual(manifest.files.map(\.bytes), [30, 0, transcript.count])
        XCTAssertEqual(manifest.files[0].sha256, sha256(audio))
        // A zero-byte `*.incomplete` marker is listed, with the digest of the
        // empty string.  It is the entry an implementation trying to be tidy
        // drops, and dropping it destroys the only record that a WAV was
        // truncated.
        XCTAssertEqual(manifest.files[1].sha256, sha256(Data()))
        XCTAssertEqual(manifest.files[2].sha256, sha256(transcript))
        XCTAssertEqual(manifest.totalBytes, 30 + transcript.count)
    }

    func testHiddenFilesAreListedRatherThanSkipped() throws {
        let directory = try makeClosedSession(files: [".provenance": Data(repeating: 1, count: 4)])
        let manifest = try SessionArchive.seal(session: directory, protectedDataAvailable: { true })
        XCTAssertTrue(manifest.files.contains { $0.name == ".provenance" })
    }

    func testTheManifestJSONCarriesExactlyTheKeysTheContractDeclares() throws {
        let directory = try makeClosedSession(files: ["audio.wav": Data(repeating: 3, count: 20)])
        let manifest = try SessionArchive.seal(session: directory, chunkBytes: 16, protectedDataAvailable: { true })
        let object = try XCTUnwrap(
            JSONSerialization.jsonObject(with: try manifest.jsonData()) as? [String: Any]
        )

        XCTAssertEqual(Set(object.keys), ["v", "session_id", "chunk_bytes", "chunk_count", "chunks", "files"])
        XCTAssertEqual(object["v"] as? Int, 1)
        XCTAssertEqual(object["session_id"] as? String, "2026-08-21_15-04-05")
        XCTAssertEqual(object["chunk_bytes"] as? Int, 16)
        XCTAssertEqual(object["chunk_count"] as? Int, manifest.chunks.count)

        let chunks = try XCTUnwrap(object["chunks"] as? [[String: Any]])
        XCTAssertEqual(chunks.map { Set($0.keys) }, chunks.map { _ in ["n", "sha256"] })
        XCTAssertEqual(chunks.compactMap { $0["n"] as? Int }, Array(0 ..< manifest.chunks.count))

        let files = try XCTUnwrap(object["files"] as? [[String: Any]])
        XCTAssertEqual(files.map { Set($0.keys) }, files.map { _ in ["name", "offset", "bytes", "sha256"] })

        // `totalBytes` is derived and must stay out of the wire shape: a field
        // the contract did not declare is a field a receiver might trust.
        XCTAssertFalse(object.keys.contains("total_bytes"))
    }

    func testTheDefaultChunkSizeIsTheOneDavidSpecified() throws {
        // 45 MiB.  Asserted as a bare constant because it is a decision, not a
        // derived value — moving it becomes a test failure with the reason
        // attached rather than a silent change of transfer shape.
        XCTAssertEqual(SessionManifest.defaultChunkBytes, 47_185_920)
    }

    // MARK: - Chunking

    func testChunkDigestsCoverTheConcatenationInOrderWithOnlyTheLastOneShort() throws {
        // 30 + transcript bytes, split at 16: several boundaries, at least one
        // interior to a file and at least one file interior to a chunk.
        let directory = try makeClosedSession(files: ["audio.wav": Data(repeating: 0xCD, count: 30)])
        let manifest = try SessionArchive.seal(session: directory, chunkBytes: 16, protectedDataAvailable: { true })
        let bytes = try concatenation(of: manifest, in: directory)

        XCTAssertEqual(manifest.chunkCount, (bytes.count + 15) / 16)
        XCTAssertEqual(manifest.chunks.count, manifest.chunkCount)
        for chunk in manifest.chunks {
            let start = chunk.n * 16
            let end = min(start + 16, bytes.count)
            XCTAssertEqual(
                chunk.sha256,
                sha256(bytes.subdata(in: start ..< end)),
                "chunk \(chunk.n) does not digest the bytes at its own offset"
            )
        }
    }

    func testASessionThatDividesExactlyGainsNoEmptyTrailingChunk() throws {
        let directory = try makeClosedSession(files: ["audio.wav": Data(repeating: 9, count: 8)])
        let total = try concatenation(
            of: try SessionArchive.seal(session: directory, chunkBytes: 1, protectedDataAvailable: { true }),
            in: directory
        ).count

        // Chunk at exactly the total, so the walk closes a chunk on its last
        // byte and then finds nothing left.  An implementation that flushes a
        // tail unconditionally produces a second chunk here, whose digest is
        // the digest of nothing — and the receiver would wait forever for it.
        let manifest = try SessionArchive.seal(session: directory, chunkBytes: total, protectedDataAvailable: { true })
        XCTAssertEqual(manifest.chunkCount, 1)
        XCTAssertEqual(manifest.chunks.map(\.n), [0])
    }

    func testAChunkLargerThanTheSessionProducesOneChunk() throws {
        let directory = try makeClosedSession(files: ["audio.wav": Data(repeating: 2, count: 5)])
        let manifest = try SessionArchive.seal(session: directory, protectedDataAvailable: { true })
        XCTAssertEqual(manifest.chunkCount, 1)
        XCTAssertEqual(
            manifest.chunks[0].sha256,
            sha256(try concatenation(of: manifest, in: directory))
        )
    }

    // MARK: - Materialising

    func testEveryMaterialisedChunkHoldsExactlyItsSliceAndTheyReassemble() throws {
        let directory = try makeClosedSession(files: [
            "audio.wav": Data((0 ..< 40).map { UInt8($0) }),
            "audio.wav.incomplete": Data(),
        ])
        let manifest = try SessionArchive.seal(session: directory, chunkBytes: 16, protectedDataAvailable: { true })
        let expected = try concatenation(of: manifest, in: directory)

        var reassembled = Data()
        for n in 0 ..< manifest.chunkCount {
            let url = try SessionArchive.materialiseChunk(n, of: manifest, from: directory, into: staging)
            let chunk = try Data(contentsOf: url)
            let start = n * 16
            XCTAssertEqual(chunk, expected.subdata(in: start ..< min(start + 16, expected.count)))
            reassembled += chunk
        }
        XCTAssertEqual(reassembled, expected)

        // And the receiver's check: each file's declared range of the
        // reassembly digests to its declared whole-file digest.  This is the
        // claim the chunk digests cannot make — that the offsets were right.
        for file in manifest.files {
            let slice = reassembled.subdata(in: file.offset ..< file.offset + file.bytes)
            XCTAssertEqual(sha256(slice), file.sha256, "\(file.name) does not reassemble to its digest")
        }
    }

    func testAChunkFileIsNeverLeftBehindAsAPartial() throws {
        let directory = try makeClosedSession(files: ["audio.wav": Data(repeating: 4, count: 40)])
        let manifest = try SessionArchive.seal(session: directory, chunkBytes: 16, protectedDataAvailable: { true })
        try SessionArchive.materialiseChunk(0, of: manifest, from: directory, into: staging)

        let contents = try FileManager.default.contentsOfDirectory(
            atPath: staging.appendingPathComponent(manifest.sessionID).path
        )
        XCTAssertEqual(contents, ["chunk.0"])
    }

    func testAChunkIndexOutsideTheManifestIsRefused() throws {
        let directory = try makeClosedSession(files: ["audio.wav": Data(repeating: 5, count: 8)])
        let manifest = try SessionArchive.seal(session: directory, chunkBytes: 16, protectedDataAvailable: { true })
        for n in [-1, manifest.chunkCount] {
            XCTAssertThrowsError(
                try SessionArchive.materialiseChunk(n, of: manifest, from: directory, into: staging)
            ) { error in
                XCTAssertEqual(error as? ArchiveRefusal, .chunkOutOfRange(n))
            }
        }
    }

    func testAFileEditedAfterSealingIsCaughtRatherThanUploaded() throws {
        // Same length, different bytes: the size checks all pass and only the
        // digest notices.  This is the storage-fault case, and catching it on
        // the device costs a re-read while catching it on the Mac costs a
        // 45 MiB upload and a re-fetch.
        let directory = try makeClosedSession(files: ["audio.wav": Data(repeating: 6, count: 40)])
        let manifest = try SessionArchive.seal(session: directory, chunkBytes: 16, protectedDataAvailable: { true })
        try Data(repeating: 7, count: 40).write(to: directory.appendingPathComponent("audio.wav"))

        XCTAssertThrowsError(
            try SessionArchive.materialiseChunk(0, of: manifest, from: directory, into: staging)
        ) { error in
            XCTAssertEqual(error as? ArchiveRefusal, .chunkDigestMismatch(0))
        }
        // And nothing was left where an uploader would find it.
        XCTAssertFalse(
            FileManager.default.fileExists(
                atPath: staging.appendingPathComponent(manifest.sessionID)
                    .appendingPathComponent("chunk.0").path
            )
        )
    }

    func testAFileTruncatedAfterSealingIsReportedAsUnstableNotAsAShortChunk() throws {
        let directory = try makeClosedSession(files: ["audio.wav": Data(repeating: 8, count: 40)])
        let manifest = try SessionArchive.seal(session: directory, chunkBytes: 16, protectedDataAvailable: { true })
        try Data(repeating: 8, count: 4).write(to: directory.appendingPathComponent("audio.wav"))

        XCTAssertThrowsError(
            try SessionArchive.materialiseChunk(0, of: manifest, from: directory, into: staging)
        ) { error in
            XCTAssertEqual(error as? ArchiveRefusal, .fileUnstable("audio.wav"))
        }
    }

    func testDiscardingAChunkRemovesIt() throws {
        let directory = try makeClosedSession(files: ["audio.wav": Data(repeating: 1, count: 40)])
        let manifest = try SessionArchive.seal(session: directory, chunkBytes: 16, protectedDataAvailable: { true })
        let url = try SessionArchive.materialiseChunk(0, of: manifest, from: directory, into: staging)
        SessionArchive.discardChunk(0, of: manifest, in: staging)
        XCTAssertFalse(FileManager.default.fileExists(atPath: url.path))
    }

    func testDiscardingTheLastChunkTakesTheSessionsDirectoryWithIt() throws {
        // Three chunks, so "still holds something" and "holds nothing" are both
        // exercised by one run.  A staging directory that outlives every upload
        // leaks no bytes, but a phone carrying a hundred of them looks — to a
        // sweep, to a support log, to the next author — like a hundred
        // transfers still in flight.
        let directory = try makeClosedSession(files: ["audio.wav": Data(repeating: 9, count: 40)])
        let manifest = try SessionArchive.seal(session: directory, chunkBytes: 16, protectedDataAvailable: { true })
        // Not a fixed number: the fixture's transcript contributes bytes too,
        // and the property under test only needs more than one chunk.
        XCTAssertGreaterThan(manifest.chunkCount, 1)
        for n in 0 ..< manifest.chunkCount {
            try SessionArchive.materialiseChunk(n, of: manifest, from: directory, into: staging)
        }
        let sessionStaging = staging.appendingPathComponent(manifest.sessionID)

        SessionArchive.discardChunk(0, of: manifest, in: staging)
        XCTAssertTrue(
            FileManager.default.fileExists(atPath: sessionStaging.path),
            "a directory that still holds chunks must not be pruned"
        )
        for n in 1 ..< manifest.chunkCount {
            SessionArchive.discardChunk(n, of: manifest, in: staging)
        }
        XCTAssertFalse(FileManager.default.fileExists(atPath: sessionStaging.path))
        XCTAssertTrue(
            FileManager.default.fileExists(atPath: staging.path),
            "pruning a session must not take the staging root with it"
        )
    }

    func testAStagedChunkCarriesNoExecuteBit() throws {
        let directory = try makeClosedSession(files: ["audio.wav": Data(repeating: 10, count: 8)])
        let manifest = try SessionArchive.seal(session: directory, chunkBytes: 16, protectedDataAvailable: { true })
        let url = try SessionArchive.materialiseChunk(0, of: manifest, from: directory, into: staging)

        let mode = try XCTUnwrap(
            FileManager.default.attributesOfItem(atPath: url.path)[.posixPermissions] as? NSNumber
        )
        XCTAssertEqual(mode.intValue, 0o600, "a chunk is data; the directory's 0o700 is not its mode")
    }

    // MARK: - Files the sender cannot read (T10)

    /// Unreadable by permission, which is the closest a simulator gets to a
    /// storage fault: the read fails and the file is demonstrably still there.
    private func makeUnreadable(_ url: URL) throws {
        try FileManager.default.setAttributes([.posixPermissions: 0], ofItemAtPath: url.path)
    }

    func testAnUnreadableFileIsDeclaredRatherThanDroppedOrFatal() throws {
        // R5 already decided this direction for truncated WAVs: losing the fact
        // that a file was damaged is worse than the damage.  Refusing the whole
        // session would cost the user the hours of audio that are intact.
        let directory = try makeClosedSession(files: [
            "audio.wav": Data(repeating: 1, count: 40),
            "notes.txt": Data(repeating: 2, count: 8),
        ])
        try makeUnreadable(directory.appendingPathComponent("notes.txt"))

        let manifest = try SessionArchive.seal(
            session: directory, chunkBytes: 16, protectedDataAvailable: { true }
        )

        let notes = try XCTUnwrap(manifest.files.first { $0.name == "notes.txt" })
        XCTAssertEqual(notes.unreadable, "io")
        XCTAssertEqual(notes.bytes, 0)
        XCTAssertNil(notes.sha256, "an unreadable entry must not carry a digest of nothing")
        let audio = try XCTUnwrap(manifest.files.first { $0.name == "audio.wav" })
        XCTAssertEqual(audio.bytes, 40)
        XCTAssertNotNil(audio.sha256)
        let transcript = try Data(contentsOf: directory.appendingPathComponent("transcript.jsonl"))
        XCTAssertEqual(
            manifest.totalBytes, 40 + transcript.count,
            "the damaged file contributes no bytes"
        )
    }

    func testAFileTheDirectoryNamesButDoesNotHaveIsDeclaredAbsent() throws {
        // A dangling link: listed, and gone.  "absent" and "io" are different
        // facts about a session and the receiver stores whichever it is told.
        let directory = try makeClosedSession(files: ["audio.wav": Data(repeating: 1, count: 16)])
        try FileManager.default.createSymbolicLink(
            atPath: directory.appendingPathComponent("gone.wav").path,
            withDestinationPath: directory.appendingPathComponent("never-existed.wav").path
        )

        let manifest = try SessionArchive.seal(
            session: directory, chunkBytes: 16, protectedDataAvailable: { true }
        )

        XCTAssertEqual(manifest.files.first { $0.name == "gone.wav" }?.unreadable, "absent")
    }

    func testALockedDeviceIsNotReportedAsDamage() throws {
        // The errno is identical either way, so the condition is asked about
        // first.  A sender that got this wrong would eventually declare a phone
        // left locked overnight a damaged one.
        let directory = try makeClosedSession(files: ["audio.wav": Data(repeating: 1, count: 16)])
        try makeUnreadable(directory.appendingPathComponent("audio.wav"))

        XCTAssertThrowsError(
            try SessionArchive.seal(
                session: directory, chunkBytes: 16, protectedDataAvailable: { false }
            )
        ) { error in
            XCTAssertEqual(error as? ArchiveRefusal, .deviceLocked("audio.wav"))
        }
    }

    func testTheChunkStreamSkipsAnUnreadableFileAndStillReassembles() throws {
        let directory = try makeClosedSession(files: [
            "audio.wav": Data(repeating: 1, count: 40),
            "notes.txt": Data(repeating: 2, count: 8),
        ])
        try makeUnreadable(directory.appendingPathComponent("notes.txt"))
        let manifest = try SessionArchive.seal(
            session: directory, chunkBytes: 16, protectedDataAvailable: { true }
        )

        var assembled = Data()
        for n in 0 ..< manifest.chunkCount {
            let url = try SessionArchive.materialiseChunk(n, of: manifest, from: directory, into: staging)
            assembled += try Data(contentsOf: url)
        }

        XCTAssertEqual(assembled.count, manifest.totalBytes)
        for file in manifest.files where file.unreadable == nil {
            let slice = assembled[file.offset ..< file.offset + file.bytes]
            XCTAssertEqual(sha256(Data(slice)), file.sha256, "\(file.name) did not land where it said")
        }
    }

    func testTheManifestJSONDeclaresAnUnreadableEntryWithNoDigest() throws {
        let directory = try makeClosedSession(files: [
            "audio.wav": Data(repeating: 1, count: 16),
            "notes.txt": Data(repeating: 2, count: 8),
        ])
        try makeUnreadable(directory.appendingPathComponent("notes.txt"))
        let manifest = try SessionArchive.seal(
            session: directory, chunkBytes: 16, protectedDataAvailable: { true }
        )

        let object = try XCTUnwrap(
            try JSONSerialization.jsonObject(with: manifest.jsonData()) as? [String: Any]
        )
        let files = try XCTUnwrap(object["files"] as? [[String: Any]])
        let notes = try XCTUnwrap(files.first { $0["name"] as? String == "notes.txt" })
        XCTAssertEqual(Set(notes.keys), ["name", "offset", "bytes", "unreadable"])
        XCTAssertEqual(notes["unreadable"] as? String, "io")
        XCTAssertEqual(notes["bytes"] as? Int, 0)
        let audio = try XCTUnwrap(files.first { $0["name"] as? String == "audio.wav" })
        XCTAssertEqual(Set(audio.keys), ["name", "offset", "bytes", "sha256"])
    }

    func testEveryUnreadableReasonIsSafeToPutInAPath() throws {
        // The receiver writes `<name>.unreadable.<reason>`, so this value ends
        // up in a filename on another machine.  Constrained here rather than
        // trusted there, and pinned as a test so a future reason cannot quietly
        // become a path separator.
        for reason in UnreadableReason.allCases {
            let value = reason.rawValue
            XCTAssertFalse(value.isEmpty)
            XCTAssertLessThanOrEqual(value.count, 32)
            XCTAssertNotEqual(value, "invalid", "the receiver reserves this for a value it rejected")
            XCTAssertNil(
                value.rangeOfCharacter(from: CharacterSet(charactersIn: "abcdefghijklmnopqrstuvwxyz0123456789_").inverted),
                "\(value) is not [a-z0-9_]"
            )
        }
    }

    // MARK: - The real staging root

    func testTheStagingRootIsPinnedAndSitsOutsideTheRecordings() throws {
        // The one decision in this file no other test reaches: they all pass
        // their own temporary staging directory, so the real root's posture is
        // asserted only here.  A staged chunk is verbatim recording bytes in a
        // second location, and a second location with a weaker class undoes the
        // class decision entirely.
        //
        // Not cleaned up afterwards: on a device this directory can hold chunks
        // of a transfer in flight, and a test that deletes it would be a test
        // that destroys evidence.  An empty directory is the cheaper outcome.
        let stagingRoot = try SessionArchive.stagingRoot()
        let recordings = try RecordingsLocation.root()

        XCTAssertEqual(RecordingsLocation.fileProtection, .completeUntilFirstUserAuthentication)
        XCTAssertFalse(
            stagingRoot.path.hasPrefix(recordings.path + "/"),
            "staging inside the recordings root would make chunks look like a session to a sweep"
        )
        XCTAssertEqual(
            try stagingRoot.resourceValues(forKeys: [.isExcludedFromBackupKey]).isExcludedFromBackup,
            true,
            "setResourceValues is called with try?, so only this assertion proves it took"
        )

        let stagingClass = try FileManager.default.attributesOfItem(atPath: stagingRoot.path)[.protectionKey]
        try XCTSkipIf(
            stagingClass == nil,
            "this platform does not report a protection class; the assertion would pass vacuously"
        )
        XCTAssertEqual(stagingClass as? FileProtectionType, RecordingsLocation.fileProtection)
    }

    // MARK: - Progress and cancellation

    func testSealingReportsProgressThatEndsAtTheTotal() throws {
        // INV-1.  Hashing a real session is minutes of work with no output; a
        // sealer that only reported when it finished would be indistinguishable
        // from one that hung.
        let directory = try makeClosedSession(files: ["audio.wav": Data(repeating: 0, count: 40)])
        var seen: [ArchiveProgress] = []
        let manifest = try SessionArchive.seal(
            session: directory,
            chunkBytes: 16,
            protectedDataAvailable: { true },
            onProgress: { seen.append($0) }
        )

        XCTAssertFalse(seen.isEmpty)
        let hashed = seen.compactMap { progress -> Int? in
            guard case let .sealing(bytes, _) = progress else { return nil }
            return bytes
        }
        XCTAssertEqual(hashed, hashed.sorted(), "progress must not go backwards")
        XCTAssertEqual(hashed.last, manifest.totalBytes)
    }

    func testACancelledSealThrowsRatherThanReturningAPartialManifest() throws {
        // The failure this forbids is the quiet one: a manifest built from the
        // files read before the cancellation would be internally consistent,
        // declare a shorter session than exists, and verify perfectly on the
        // Mac while missing the audio.
        let directory = try makeClosedSession(files: ["audio.wav": Data(repeating: 0, count: 40)])
        XCTAssertThrowsError(
            try SessionArchive.seal(session: directory, chunkBytes: 16, protectedDataAvailable: { true }, isCancelled: { true })
        ) { error in
            XCTAssertEqual(error as? ArchiveRefusal, .cancelled)
        }
    }

    func testACancelledMaterialisationLeavesNothingForAnUploaderToFind() throws {
        let directory = try makeClosedSession(files: ["audio.wav": Data(repeating: 0, count: 40)])
        let manifest = try SessionArchive.seal(session: directory, chunkBytes: 16, protectedDataAvailable: { true })
        XCTAssertThrowsError(
            try SessionArchive.materialiseChunk(
                0, of: manifest, from: directory, into: staging, isCancelled: { true }
            )
        ) { error in
            XCTAssertEqual(error as? ArchiveRefusal, .cancelled)
        }
        let directoryPath = staging.appendingPathComponent(manifest.sessionID).path
        let contents = (try? FileManager.default.contentsOfDirectory(atPath: directoryPath)) ?? []
        XCTAssertEqual(contents, [])
    }

    // MARK: - Determinism

    func testSealingTwiceProducesAByteIdenticalManifest() throws {
        // What makes a resumed upload safe: the manifest already on the server
        // and the one a later run computes have to be the same object, or
        // "chunk 3 is already uploaded" means nothing.
        let directory = try makeClosedSession(files: [
            "audio.wav": Data((0 ..< 40).map { UInt8($0) }),
            "audio.wav.incomplete": Data(),
        ])
        let first = try SessionArchive.seal(session: directory, chunkBytes: 16, protectedDataAvailable: { true })
        let second = try SessionArchive.seal(session: directory, chunkBytes: 16, protectedDataAvailable: { true })
        XCTAssertEqual(first, second)
        XCTAssertEqual(try first.jsonData(), try second.jsonData())
    }

    func testALockedPhoneIsNotAnIneligibleSession() throws {
        // The hole one call earlier than the classifier. Before this,
        // `eligibility` answered `transcriptUnreadable` for every session on a
        // phone that had not been unlocked since boot — which is exactly when
        // an always-on recorder relaunches in the background — and the queue
        // skipped them all and reported an empty backlog.
        let directory = try makeClosedSession(files: ["audio.wav": Data(repeating: 1, count: 16)])
        try makeUnreadable(directory.appendingPathComponent("transcript.jsonl"))

        XCTAssertEqual(
            SessionArchive.eligibility(of: directory, protectedDataAvailable: { false }),
            .failure(.deviceLocked("transcript.jsonl"))
        )
        XCTAssertEqual(
            SessionArchive.eligibility(of: directory, protectedDataAvailable: { true }),
            .failure(.transcriptUnreadable("transcript_read_failed")),
            "the same failure on an unlocked phone is still damage"
        )
    }

    func testAFileThatFailsMidSealIsDeclaredAndTheSealStartsOver() throws {
        // The only path that reaches the restart. Every other unreadable-file
        // test makes the file unreadable *before* the seal, so it is caught in
        // the declaring pass and neither the hashing loop's classifier nor the
        // catch that retries ever runs.
        let directory = try makeClosedSession(files: [
            "audio.wav": Data(repeating: 1, count: 64),
            "notes.txt": Data(repeating: 2, count: 32),
        ])
        var pulled = false
        var declaredTotals: [Int] = []

        let manifest = try SessionArchive.seal(
            session: directory,
            chunkBytes: 16,
            protectedDataAvailable: { true },
            onProgress: { progress in
                guard case let .sealing(_, totalBytes) = progress else { return }
                // The running byte count is the obvious restart signal and it
                // is the wrong one: pass two re-hashes the same first file, so
                // its opening value *ties* pass one's rather than dropping
                // below it, and "restarted" is spelled the same as "never
                // did".  The declared total is the honest signal — it can only
                // change by the seal deciding a different set of files
                // contributes bytes, which is what a restart is.
                if declaredTotals.last != totalBytes { declaredTotals.append(totalBytes) }
                // One shot, from inside the first callback: the seal is past
                // the stat pass and hashing `audio.wav`, with `notes.txt`
                // still ahead of it. Sorted by name, so the order is fixed.
                guard !pulled else { return }
                pulled = true
                try? self.makeUnreadable(directory.appendingPathComponent("notes.txt"))
            }
        )

        XCTAssertEqual(
            declaredTotals.count, 2,
            "the seal must restart exactly once and then terminate"
        )
        XCTAssertEqual(
            declaredTotals[0] - declaredTotals[1], 32,
            "the second pass must declare notes.txt as contributing nothing"
        )

        let notes = try XCTUnwrap(manifest.files.first { $0.name == "notes.txt" })
        XCTAssertEqual(notes.unreadable, "io")
        XCTAssertEqual(notes.bytes, 0)
        XCTAssertNil(notes.sha256)

        // The bytes already in the chunk stream when it failed are not
        // unpicked; they are re-hashed from scratch and still verify.
        var assembled = Data()
        for n in 0 ..< manifest.chunkCount {
            let url = try SessionArchive.materialiseChunk(n, of: manifest, from: directory, into: staging)
            assembled += try Data(contentsOf: url)
        }
        XCTAssertEqual(assembled.count, manifest.totalBytes)
        let audio = try XCTUnwrap(manifest.files.first { $0.name == "audio.wav" })
        XCTAssertEqual(sha256(Data(assembled[audio.offset ..< audio.offset + audio.bytes])), audio.sha256)
    }

    func testTheSealerStillRefusesSomething() throws {
        // Not a test of any one refusal — each of those has its own. This one
        // exists so that a sealer which accepted everything cannot pass the
        // file. Almost every test here asserts a property *of a manifest*, and
        // a sealer that had stopped refusing would still produce manifests for
        // all of them: nothing would go red on the day they stopped measuring
        // anything. Asserting that the fixture set still contains inputs the
        // sealer must reject is the assertion that stops discriminating last.
        let refusable: [(what: String, session: URL)] = [
            ("a session still held by a marker", try makeClosedSession("2026-08-21_15-04-05", marker: true)),
            ("a session with no terminal record", try makeClosedSession("2026-08-21_15-04-06", terminalType: nil)),
        ]
        for case (let what, let session) in refusable {
            XCTAssertThrowsError(
                try SessionArchive.seal(session: session, protectedDataAvailable: { true }),
                "the sealer accepted \(what); every seal test in this file has stopped discriminating"
            )
        }
    }

}
