import CryptoKit
import Foundation

/// Sealing a closed session into the chunk stream T1–T3 describe.
///
/// **Two passes, and the split is forced by the contract rather than chosen.**
/// T3 requires the manifest to be uploaded *before any chunk*, and the manifest
/// declares a SHA-256 for every chunk.  So every chunk digest must exist before
/// chunk 0 is sent, which rules out a fused hash-and-upload walk.  The division
/// that falls out is the one you would want anyway:
///
/// - **Pass 1 — `seal`.** Streams the virtual concatenation, computing the
///   per-file and per-chunk digests, and materialises nothing.  Peak extra
///   storage: zero.
/// - **Pass 2 — `materialiseChunk`.** Writes one chunk, which the caller
///   uploads and then deletes before asking for the next.  Peak extra storage:
///   one chunk.
///
/// Materialising all of them up front would double a session's footprint on a
/// device where T5 forbids deleting a recording to reclaim space — the phone
/// would run out of room with no permitted way to make any.
public enum SessionArchive {}

// MARK: - Manifest

public struct ArchiveFileEntry: Equatable, Sendable {
    public let name: String
    /// Offset into the virtual concatenation, not into any file on disk.
    public let offset: Int
    public let bytes: Int
    /// Absent exactly when the file could not be read (T10).  Optional rather
    /// than an empty string, so nothing can compare a digest against a
    /// placeholder and conclude the bytes matched.
    public let sha256: String?
    /// `io` or `absent`.  A file the sender cannot read is declared with its
    /// condition rather than dropped: refusing the whole session over one
    /// damaged file costs the user the hours of audio that are intact, and R5
    /// already decided the analogous question the same way for truncated WAVs.
    public let unreadable: String?

    init(name: String, offset: Int, bytes: Int, sha256: String? = nil, unreadable: String? = nil) {
        self.name = name
        self.offset = offset
        self.bytes = bytes
        self.sha256 = sha256
        self.unreadable = unreadable
    }
}

/// The values `unreadable` may take.
///
/// An enum rather than a string literal at the throw site because the receiver
/// puts this value in a *path* — `<name>.unreadable.<reason>` — so it is
/// constrained rather than trusted: `[a-z0-9_]{1,32}`, and never `invalid`,
/// which the receiver reserves for a value it had to reject.  A new case is
/// fine and is preserved verbatim on the far side; a new case that breaks the
/// shape is a test failure here rather than a path there.
public enum UnreadableReason: String, CaseIterable, Sendable {
    /// The read failed and the file is still there.
    case io
    /// The file the session names is not there.
    case absent
}

public struct ArchiveChunkEntry: Equatable, Sendable {
    public let n: Int
    public let sha256: String
}

/// T3's manifest, held as a value so the digests and the JSON cannot disagree.
public struct SessionManifest: Equatable, Sendable {
    public static let version = 1

    /// 45 MiB.  **This is the size David specified, not a derived platform
    /// limit**, which is why it is a parameter rather than a constant folded
    /// into the walk — and why the walk must never contain a "do we fit" check
    /// against a ceiling that is undocumented for the API we call.
    ///
    /// Lowering it is safe.  Raising it is a research task: the only asset
    /// ceiling Apple has written down anywhere is the archived Web Services
    /// reference's 50 MB, which does not bind the native framework but which
    /// 45 MiB (47.19 MB) sits just under and 64 MiB (67 MB) would exceed.
    public static let defaultChunkBytes = 45 * 1024 * 1024

    public let sessionID: String
    public let chunkBytes: Int
    public let chunkCount: Int
    public let chunks: [ArchiveChunkEntry]
    public let files: [ArchiveFileEntry]

    /// The terminal record type found on the session this manifest describes.
    ///
    /// Carried, and deliberately *not* reduced to a Bool: "eligible to
    /// transfer" and "finished recording" are different claims, and a caller
    /// that wants to make the second one has to read this and decide.  A
    /// `session_abandoned` session is fully eligible and is a truncated
    /// recording; collapsing the two here would put the conflation one level
    /// below every caller instead of in front of them.
    ///
    /// Not a manifest field: the receiver reads the transcript itself, and the
    /// sender restating a claim the receiver can verify directly would be a
    /// second source of truth for the same fact.
    public let terminalRecordType: String

    /// Size of the virtual concatenation.  Derived, never serialised — T3
    /// declares the file set and the chunk count, and adding a field the
    /// contract did not declare invites a receiver to trust it.
    public var totalBytes: Int { files.reduce(0) { $0 + $1.bytes } }

    /// Exactly T3's shape.  Sorted keys so two seals of the same session
    /// produce byte-identical manifests.
    public func jsonData() throws -> Data {
        let object: [String: Any] = [
            "v": SessionManifest.version,
            "session_id": sessionID,
            "chunk_bytes": chunkBytes,
            "chunk_count": chunkCount,
            "chunks": chunks.map { ["n": $0.n, "sha256": $0.sha256] },
            "files": files.map { file -> [String: Any] in
                var entry: [String: Any] = ["name": file.name, "offset": file.offset, "bytes": file.bytes]
                // Exactly one of the two, never both and never neither: T10
                // says an unreadable entry has no `sha256`, and a readable one
                // without a digest would be a file the receiver cannot check.
                if let reason = file.unreadable { entry["unreadable"] = reason } else { entry["sha256"] = file.sha256 }
                return entry
            },
        ]
        return try JSONSerialization.data(
            withJSONObject: object,
            options: [.sortedKeys, .withoutEscapingSlashes]
        )
    }
}

// MARK: - Refusals

/// Why a session was not sealed.
///
/// Every case names what was observed, because a refusal that travels to the UI
/// as "could not seal" is indistinguishable from a bug in the sealer, and the
/// two want opposite responses from the user.
public enum ArchiveRefusal: Error, Equatable, Sendable {
    /// An `.active` marker is present: a writer on some device owns this
    /// session.  R5 clause 3.
    case stillHeld
    case noTranscript
    case transcriptUnreadable(String)
    /// No `terminal: true` record.  R5 clause 2 — the session never ended, so
    /// there is nothing here that is entitled to leave.
    case noTerminalRecord
    case directoryUnreadable(String)
    /// A subdirectory was found.  The manifest's file set is flat and T3 makes
    /// it exhaustive on the receiving side, so a directory can only be dropped
    /// silently or refused loudly.
    case unexpectedDirectory(String)
    /// R5 clause 4 failed: the file's byte count moved between two reads.
    case fileUnstable(String)
    /// R5 clause 4 could not be *performed* — the sync between the two reads
    /// did not happen, so two equal counts prove nothing.  Distinct from
    /// `fileUnstable` on purpose: "the check failed" and "the check could not
    /// run" are the same outcome only to a caller that stops reading.
    case stabilityUncheckable(String)
    case readFailed(String)
    case writeFailed(String)
    /// T10.  The device is locked and the file is protected, so the read
    /// failure says nothing about the file.  Kept apart from every permanent
    /// cause because a sender that counted these would eventually declare a
    /// locked phone a damaged one.
    case deviceLocked(String)
    /// Internal to sealing: one file could not be read, so the pass restarts
    /// with that file declared unreadable in the manifest.  Never returned to a
    /// caller, which is why it is spelled with the reason it will carry.
    case unreadableFile(String, String)
    /// Every file in the session is unreadable, so there is nothing to send.
    /// T10's one genuinely stuck case: not retried, not deleted, not counted
    /// against the cap, and surfaced for the user to decide.
    case sessionUnreadable
    /// A materialised chunk did not match the digest the manifest declared for
    /// it — a storage fault between sealing and staging, caught here rather
    /// than by the receiver over the network.
    case chunkDigestMismatch(Int)
    case chunkOutOfRange(Int)
    case cancelled
}

// MARK: - Progress

/// INV-1: hashing a multi-gigabyte session is a long compute, so it reports.
/// A blocking call with no feedback path is an incomplete implementation here
/// the same as anywhere else in the capture path.
public enum ArchiveProgress: Equatable, Sendable {
    case sealing(bytesHashed: Int, totalBytes: Int)
    case materialising(chunk: Int, of: Int)
}

// MARK: - Eligibility

extension SessionArchive {
    /// Whether this session may leave the device, and the terminal record type
    /// if so.
    ///
    /// **This is its own predicate, and it is not the sweep's.** The sweep's
    /// guard exists to decide whether to *write*, so it errs toward not
    /// writing; this one decides whether to *send*.  They share a reader —
    /// `SessionRecovery.terminalRecord(in:)`, so there is one piece of code
    /// that knows how to find a terminal record in a transcript — and nothing
    /// else, because sharing the verdict is how two opposite biases end up
    /// spelled the same.
    ///
    /// An unrecognised terminal type is **accepted**.  The type says how the
    /// session ended, not whether it ended, and only the second question is
    /// this predicate's.  Refusing on an unknown type would strand a session
    /// written by a newer build on the phone permanently, which is the same
    /// stranding R5.1 was added to prevent, in exchange for nothing: the
    /// receiver reads the transcript itself and is the one that adjudicates
    /// what the session is.
    ///
    /// The two sweep dispositions that leave a session held — `recordFailed`
    /// and `transcriptUnreadable` — are excluded from here without being
    /// mentioned, and that coupling is worth naming because it is invisible:
    /// they are excluded *only* because the sweep deliberately leaves the
    /// `.active` marker standing for them, which trips `stillHeld` below.  If
    /// the sweep ever removed the marker in those cases, this predicate would
    /// start accepting sessions whose transcripts nothing could read.
    /// - Parameter protectedDataAvailable: consulted only after a read has
    ///   already failed.  Without it this predicate answers
    ///   `transcriptUnreadable` for every session on a phone that has not been
    ///   unlocked since boot — which is precisely when an always-on recorder
    ///   relaunches in the background — and the queue skips them all and
    ///   reports an empty backlog.  A locked phone read as a damaged one, in
    ///   the one place that reports it as nothing at all.
    ///
    ///   The predicate reaches the transcript *read* and deliberately not the
    ///   two existence checks above it.  Guarding those would refuse every
    ///   failed-start directory on an ordinary locked phone — the predicate is
    ///   false for most of a phone's life under this protection class — and one
    ///   such directory would stop the whole drain indefinitely.  The exposure
    ///   accepted in exchange: if `fileExists` is unreliable before first
    ///   unlock, a real session reads as `noTranscript` and is skipped.  That
    ///   is recoverable — the next drain after unlock sees it correctly and
    ///   nothing was changed in the meantime.  The sweep makes the opposite
    ///   call on the same check for the opposite reason: there, a wrong answer
    ///   removes the `.active` marker, and that is not recoverable.
    public static func eligibility(
        of session: URL,
        protectedDataAvailable: () -> Bool
    ) -> Result<String, ArchiveRefusal> {
        let manager = FileManager.default
        let marker = session.appendingPathComponent(".active")
        if manager.fileExists(atPath: marker.path) { return .failure(.stillHeld) }

        let transcript = session.appendingPathComponent("transcript.jsonl")
        guard manager.fileExists(atPath: transcript.path) else { return .failure(.noTranscript) }

        switch SessionRecovery.terminalRecord(in: session, protectedDataAvailable: protectedDataAvailable) {
        case let .present(type): return .success(type)
        case .absent: return .failure(.noTerminalRecord)
        case let .unreadable(reason): return .failure(.transcriptUnreadable(reason))
        case .deviceLocked: return .failure(.deviceLocked("transcript.jsonl"))
        }
    }
}

// MARK: - Pass 1: seal

extension SessionArchive {
    /// How much is read from disk at a time.  Independent of `chunkBytes`: the
    /// chunk size is a contract term, this is a syscall-granularity choice, and
    /// tying them together would make a small chunk size in a test also change
    /// the read path being tested.
    static let readBlockBytes = 1 << 20

    /// Pass 1.  Produces the manifest without writing anything.
    ///
    /// `onProgress` is called from the calling thread — this method does no
    /// dispatching of its own and must not be run on the main actor (INV-3).
    /// - Parameter protectedDataAvailable: T10's classifier.  No default: a
    ///   default of "unlocked" would make every read failure on a locked phone
    ///   look like damage, which is the one reading this parameter exists to
    ///   prevent.
    public static func seal(
        session: URL,
        chunkBytes: Int = SessionManifest.defaultChunkBytes,
        protectedDataAvailable: () -> Bool,
        onProgress: (ArchiveProgress) -> Void = { _ in },
        isCancelled: () -> Bool = { false }
    ) throws -> SessionManifest {
        precondition(chunkBytes > 0, "a chunk size of zero would divide the session into infinitely many chunks")

        let terminalType: String
        switch eligibility(of: session, protectedDataAvailable: protectedDataAvailable) {
        case let .success(type): terminalType = type
        case let .failure(refusal): throw refusal
        }

        let names = try fileNames(in: session)
        // A file that fails mid-read has already put bytes into the chunk
        // stream, so the pass restarts with it declared unreadable rather than
        // trying to unpick them.  Bounded: each restart adds one name to a set
        // that cannot exceed the file count, and the common case restarts zero
        // times.
        var unreadable: [String: String] = [:]
        while true {
            do {
                return try sealPass(
                    session: session, names: names, chunkBytes: chunkBytes,
                    terminalType: terminalType, unreadable: unreadable,
                    protectedDataAvailable: protectedDataAvailable,
                    onProgress: onProgress, isCancelled: isCancelled
                )
            } catch let ArchiveRefusal.unreadableFile(name, reason) {
                unreadable[name] = reason
            }
        }
    }

    private static func sealPass(
        session: URL,
        names: [String],
        chunkBytes: Int,
        terminalType: String,
        unreadable: [String: String],
        protectedDataAvailable: () -> Bool,
        onProgress: (ArchiveProgress) -> Void,
        isCancelled: () -> Bool
    ) throws -> SessionManifest {
        // Sorted by name.  The order is the *sender's* to choose because T3
        // gives every file an explicit `offset` and the receiver reassembles
        // from those, not by re-deriving a sequence.  Sorted rather than
        // directory order so that two seals of one session agree, which is what
        // makes a resumed upload's manifest match the one already sent.
        var offset = 0
        var declared: [(name: String, bytes: Int, unreadable: String?)] = []
        for name in names {
            let url = session.appendingPathComponent(name)
            if let reason = unreadable[name] {
                declared.append((name, 0, reason))
                continue
            }
            do {
                declared.append((name, try stableByteCount(of: url, name: name), nil))
            } catch ArchiveRefusal.readFailed {
                switch classify(name, at: url, protectedDataAvailable: protectedDataAvailable) {
                case let .unreadableFile(_, reason): declared.append((name, 0, reason))
                case let other: throw other
                }
            }
        }
        // Everything unreadable is not a session with damage in it; it is a
        // session with nothing in it, and no amount of retrying changes that.
        if !declared.isEmpty, declared.allSatisfy({ $0.unreadable != nil }) {
            throw ArchiveRefusal.sessionUnreadable
        }
        let totalBytes = declared.reduce(0) { $0 + $1.bytes }

        var files: [ArchiveFileEntry] = []
        var chunks: [ArchiveChunkEntry] = []
        var chunkHasher = SHA256()
        var chunkFilled = 0
        var hashedTotal = 0

        for entry in declared {
            let url = session.appendingPathComponent(entry.name)
            if let reason = entry.unreadable {
                // Declared, not dropped, and contributing no bytes: the offset
                // does not advance, so the chunk stream is exactly the stream of
                // the files that could be read.
                files.append(ArchiveFileEntry(name: entry.name, offset: offset, bytes: 0, unreadable: reason))
                continue
            }
            guard let handle = try? FileHandle(forReadingFrom: url) else {
                throw classify(entry.name, at: url, protectedDataAvailable: protectedDataAvailable)
            }
            defer { try? handle.close() }

            var fileHasher = SHA256()
            var readSoFar = 0
            while true {
                if isCancelled() { throw ArchiveRefusal.cancelled }
                let block: Data?
                do { block = try handle.read(upToCount: readBlockBytes) } catch {
                    throw classify(entry.name, at: url, protectedDataAvailable: protectedDataAvailable)
                }
                guard let block, !block.isEmpty else { break }
                fileHasher.update(data: block)
                readSoFar += block.count
                hashedTotal += block.count
                absorb(block, into: &chunkHasher, filled: &chunkFilled, chunkBytes: chunkBytes, chunks: &chunks)
                onProgress(.sealing(bytesHashed: hashedTotal, totalBytes: totalBytes))
            }

            // The declared size came from a `stat`; this is what the read
            // actually yielded.  A mismatch means the file changed underneath a
            // session that is supposed to be closed, and every subsequent
            // offset in the manifest is now wrong.  Checked rather than trusted
            // because the manifest's whole job is to be the thing the receiver
            // can rely on.
            guard readSoFar == entry.bytes else { throw ArchiveRefusal.fileUnstable(entry.name) }

            files.append(
                ArchiveFileEntry(
                    name: entry.name,
                    offset: offset,
                    bytes: entry.bytes,
                    sha256: hex(fileHasher.finalize())
                )
            )
            offset += entry.bytes
        }

        // The tail chunk, which is the only one allowed to be short.  A session
        // whose total is an exact multiple of `chunkBytes` leaves nothing here
        // and must not gain an empty final chunk.
        if chunkFilled > 0 {
            chunks.append(ArchiveChunkEntry(n: chunks.count, sha256: hex(chunkHasher.finalize())))
        }

        return SessionManifest(
            sessionID: session.lastPathComponent,
            chunkBytes: chunkBytes,
            chunkCount: chunks.count,
            chunks: chunks,
            files: files,
            terminalRecordType: terminalType
        )
    }

    /// T10's classification, and the reason it is a condition and not a count:
    /// at the errno level a protected file on a locked device and a file that
    /// is simply gone look identical, so `isProtectedDataAvailable` is asked
    /// *first*, and while it is false the failure is transient whatever the
    /// errno said.
    private static func classify(
        _ name: String,
        at url: URL,
        protectedDataAvailable: () -> Bool
    ) -> ArchiveRefusal {
        guard protectedDataAvailable() else { return .deviceLocked(name) }
        // Permanent by construction on a sealed session: the seal froze the
        // file set and R5 forbids anything writing it again, so waiting cannot
        // bring an absent file back or repair a bad read.
        let reason: UnreadableReason = FileManager.default.fileExists(atPath: url.path) ? .io : .absent
        return .unreadableFile(name, reason.rawValue)
    }

    /// Feeds a block into the chunk digest, closing chunks at every boundary the
    /// block crosses.  A single read can span more than one boundary whenever
    /// `readBlockBytes` exceeds `chunkBytes`, which is exactly the shape the
    /// tests use, so this loops rather than checking once.
    private static func absorb(
        _ block: Data,
        into hasher: inout SHA256,
        filled: inout Int,
        chunkBytes: Int,
        chunks: inout [ArchiveChunkEntry]
    ) {
        var cursor = block.startIndex
        while cursor < block.endIndex {
            let take = min(chunkBytes - filled, block.endIndex - cursor)
            hasher.update(data: block[cursor ..< cursor + take])
            filled += take
            cursor += take
            if filled == chunkBytes {
                chunks.append(ArchiveChunkEntry(n: chunks.count, sha256: hex(hasher.finalize())))
                hasher = SHA256()
                filled = 0
            }
        }
    }

    /// Every regular file in the session directory, sorted.
    ///
    /// Hidden files are **included**.  T3 makes the manifest exhaustive on the
    /// receiving side — "no file exists in staging that the manifest did not
    /// list" — so anything skipped here is a file that silently never transfers
    /// and that nothing reports.  The one hidden file that would matter,
    /// `.active`, cannot be here: `eligibility` refused already.
    private static func fileNames(in session: URL) throws -> [String] {
        let manager = FileManager.default
        guard let entries = try? manager.contentsOfDirectory(atPath: session.path) else {
            throw ArchiveRefusal.directoryUnreadable(session.lastPathComponent)
        }
        var names: [String] = []
        for name in entries.sorted() {
            var isDirectory: ObjCBool = false
            let path = session.appendingPathComponent(name).path
            guard manager.fileExists(atPath: path, isDirectory: &isDirectory) else {
                // Listed by the directory but not there when asked about: a
                // dangling link, or a file that went away between the two
                // calls.  Kept in the list so the seal classifies it (T10)
                // rather than refusing the whole session here, where the only
                // answer available is "read failed".
                names.append(name)
                continue
            }
            if isDirectory.boolValue { throw ArchiveRefusal.unexpectedDirectory(name) }
            names.append(name)
        }
        return names
    }

    /// R5 clause 4: the byte count is stable across two reads separated by a
    /// completed `fsync`.
    ///
    /// The sync is what gives the second read its meaning; without one, two
    /// equal counts are two reads of the same cached value.  So a sync that
    /// does not complete is reported as `stabilityUncheckable` and never as
    /// success — the check not running must not be spelled the same as the
    /// check passing.
    ///
    /// Opened read-only.  A recording is evidence, and this path is not
    /// entitled to hold a writable descriptor on one even for a sync.
    private static func stableByteCount(of url: URL, name: String) throws -> Int {
        guard let first = byteCount(of: url) else { throw ArchiveRefusal.readFailed(name) }

        let fd = open(url.path, O_RDONLY)
        guard fd >= 0 else { throw ArchiveRefusal.readFailed(name) }
        let synced = fcntl(fd, F_FULLFSYNC) != -1 || fsync(fd) != -1
        close(fd)
        guard synced else { throw ArchiveRefusal.stabilityUncheckable(name) }

        guard let second = byteCount(of: url) else { throw ArchiveRefusal.readFailed(name) }
        guard first == second else { throw ArchiveRefusal.fileUnstable(name) }
        return first
    }

    private static func byteCount(of url: URL) -> Int? {
        guard let attributes = try? FileManager.default.attributesOfItem(atPath: url.path) else { return nil }
        return (attributes[.size] as? NSNumber)?.intValue
    }

    static func hex(_ digest: SHA256Digest) -> String {
        digest.map { String(format: "%02x", $0) }.joined()
    }
}

// MARK: - Pass 2: materialise

extension SessionArchive {
    /// Where chunks are staged.
    ///
    /// Not under the recordings root, for the reason T4 gives the receiver: an
    /// unrecognised directory sitting in the recordings root is what the sweep
    /// and the cleanup path walk, and neither of them knows what this is.
    /// Not `Caches` either — the system may evict a Caches file at any moment,
    /// and a chunk that vanishes between staging and upload would be reported
    /// as a transfer failure rather than as the eviction it was.
    public static func stagingRoot() throws -> URL {
        let base = try FileManager.default.url(
            for: .applicationSupportDirectory,
            in: .userDomainMask,
            appropriateFor: nil,
            create: true
        )
        var root = base.appendingPathComponent("UploadStaging", isDirectory: true)
        try FileManager.default.createDirectory(
            at: root,
            withIntermediateDirectories: true,
            attributes: RecordingsLocation.directoryAttributes
        )
        // A staged chunk is a verbatim copy of recording bytes, so it inherits
        // the recording's posture rather than the container default.  Applied
        // to an existing root too, for the same reason `RecordingsLocation`
        // does it: a directory made by an earlier build must not keep whatever
        // class was in force the day it was created.
        try? FileManager.default.setAttributes(
            [.protectionKey: RecordingsLocation.fileProtection],
            ofItemAtPath: root.path
        )
        var values = URLResourceValues()
        values.isExcludedFromBackup = true
        try? root.setResourceValues(values)
        return root
    }

    /// Pass 2.  Writes chunk `n` and returns where it landed.
    ///
    /// The caller uploads it and then calls `discardChunk` before asking for the
    /// next one, which is what bounds the extra storage at one chunk.
    ///
    /// The chunk is written to a `.partial` name and renamed only once complete,
    /// so a file at the returned URL is always a whole chunk — a crash mid-write
    /// leaves a `.partial` that nothing will upload rather than a short chunk
    /// that everything will.  Its digest is then checked against the manifest:
    /// re-reading what we just wrote catches a storage fault here, on the
    /// device, instead of after 45 MiB has crossed the network.
    @discardableResult
    public static func materialiseChunk(
        _ n: Int,
        of manifest: SessionManifest,
        from session: URL,
        into staging: URL,
        onProgress: (ArchiveProgress) -> Void = { _ in },
        isCancelled: () -> Bool = { false }
    ) throws -> URL {
        guard n >= 0, n < manifest.chunkCount else { throw ArchiveRefusal.chunkOutOfRange(n) }
        onProgress(.materialising(chunk: n, of: manifest.chunkCount))

        let start = n * manifest.chunkBytes
        let end = min(start + manifest.chunkBytes, manifest.totalBytes)

        let directory = staging.appendingPathComponent(manifest.sessionID, isDirectory: true)
        try? FileManager.default.createDirectory(
            at: directory,
            withIntermediateDirectories: true,
            attributes: RecordingsLocation.directoryAttributes
        )
        let destination = directory.appendingPathComponent("chunk.\(n)")
        let partial = directory.appendingPathComponent("chunk.\(n).partial")
        try? FileManager.default.removeItem(at: partial)
        guard FileManager.default.createFile(
            atPath: partial.path,
            contents: nil,
            attributes: RecordingsLocation.fileAttributes
        ), let out = try? FileHandle(forWritingTo: partial) else {
            throw ArchiveRefusal.writeFailed("chunk.\(n)")
        }

        var hasher = SHA256()
        do {
            defer { try? out.close() }
            // `unreadable` first: such an entry declares zero bytes, and opening
            // the file to read none of them would fail for exactly the reason
            // the manifest already recorded.
            for file in manifest.files
            where file.unreadable == nil && file.offset < end && file.offset + file.bytes > start {
                let from = max(start, file.offset) - file.offset
                let upTo = min(end, file.offset + file.bytes) - file.offset
                guard let input = try? FileHandle(forReadingFrom: session.appendingPathComponent(file.name)) else {
                    throw ArchiveRefusal.readFailed(file.name)
                }
                defer { try? input.close() }
                try input.seek(toOffset: UInt64(from))
                var remaining = upTo - from
                while remaining > 0 {
                    if isCancelled() { throw ArchiveRefusal.cancelled }
                    guard let block = try input.read(upToCount: min(readBlockBytes, remaining)), !block.isEmpty else {
                        // The file is shorter than the manifest says.  It
                        // changed since sealing, so the manifest describes a
                        // session that no longer exists and no chunk built from
                        // it can be correct.
                        throw ArchiveRefusal.fileUnstable(file.name)
                    }
                    hasher.update(data: block)
                    try out.write(contentsOf: block)
                    remaining -= block.count
                }
            }
            try out.synchronize()
        } catch let refusal as ArchiveRefusal {
            try? FileManager.default.removeItem(at: partial)
            throw refusal
        } catch {
            try? FileManager.default.removeItem(at: partial)
            throw ArchiveRefusal.writeFailed("chunk.\(n)")
        }

        guard hex(hasher.finalize()) == manifest.chunks[n].sha256 else {
            try? FileManager.default.removeItem(at: partial)
            throw ArchiveRefusal.chunkDigestMismatch(n)
        }

        try? FileManager.default.removeItem(at: destination)
        do { try FileManager.default.moveItem(at: partial, to: destination) } catch {
            try? FileManager.default.removeItem(at: partial)
            throw ArchiveRefusal.writeFailed("chunk.\(n)")
        }
        return destination
    }

    /// Removes a staged chunk once it is no longer needed.
    ///
    /// Deleting the *staged copy* is always safe and is unrelated to T5's rule
    /// about deleting the recording: this is a derived artefact that
    /// `materialiseChunk` can rebuild from bytes that never moved.
    public static func discardChunk(_ n: Int, of manifest: SessionManifest, in staging: URL) {
        let directory = staging.appendingPathComponent(manifest.sessionID, isDirectory: true)
        try? FileManager.default.removeItem(at: directory.appendingPathComponent("chunk.\(n)"))
        try? FileManager.default.removeItem(at: directory.appendingPathComponent("chunk.\(n).partial"))
        // And the session's staging directory once it holds nothing, so a phone
        // that has uploaded a hundred sessions is not carrying a hundred empty
        // directories that look like staged transfers to anything that lists
        // them.  `materialiseChunk` recreates it on demand, so pruning early is
        // free rather than a decision about whether the transfer is finished.
        if (try? FileManager.default.contentsOfDirectory(atPath: directory.path))?.isEmpty == true {
            try? FileManager.default.removeItem(at: directory)
        }
    }
}
