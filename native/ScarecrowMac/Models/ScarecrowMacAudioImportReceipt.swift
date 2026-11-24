import AVFAudio
import CryptoKit
import Darwin
import Foundation

/// The typed, hash-bound provenance receipt for an imported audio recording.
struct ScarecrowMacAudioImportReceipt: Equatable, Sendable {
    struct Source: Equatable, Sendable {
        let sha256: String
        let bytes: Int
        let format: String
    }

    let stageID: String
    let intentID: String
    let intentDigest: String
    let recordingID: String
    let source: Source
    let audioSHA256: String
    let audioBytes: Int
    let frames: Int
    let transcriptSHA256: String
    let transcriptBytes: Int
    let transcriptEntries: Int
    let transcriptSegments: Int
    let speakerInput: String

    private struct DirectoryIdentity: Equatable {
        let device: dev_t
        let inode: ino_t
    }

    private struct VerificationProof: Equatable {
        let directory: DirectoryIdentity
        let receipt: ScarecrowMacAudioImportFileIO.FileIdentity
        let audio: ScarecrowMacAudioImportFileIO.FileIdentity
        let transcript: ScarecrowMacAudioImportFileIO.FileIdentity
    }

    private struct OpenDirectory {
        let descriptor: Int32
        let identity: DirectoryIdentity
        let url: URL
    }

    private struct OpenFile {
        let descriptor: Int32
        let name: String
        let identity: ScarecrowMacAudioImportFileIO.FileIdentity
    }

    private final class VerificationCache: @unchecked Sendable {
        private struct Entry {
            let proof: VerificationProof
            let receipt: ScarecrowMacAudioImportReceipt
            let fullVerificationCount: Int
        }

        private let lock = NSLock()
        private let capacity = 64
        private var entries: [String: Entry] = [:]
        private var order: [String] = []

        func receipt(
            for recordingID: String,
            proof: VerificationProof
        ) -> ScarecrowMacAudioImportReceipt? {
            lock.lock()
            defer { lock.unlock() }
            guard let entry = entries[recordingID] else { return nil }
            guard entry.proof == proof else {
                entries.removeValue(forKey: recordingID)
                order.removeAll { $0 == recordingID }
                return nil
            }
            touch(recordingID)
            return entry.receipt
        }

        func store(
            _ receipt: ScarecrowMacAudioImportReceipt,
            for recordingID: String,
            proof: VerificationProof
        ) {
            lock.lock()
            defer { lock.unlock() }
            let count = (entries[recordingID]?.fullVerificationCount ?? 0) + 1
            entries[recordingID] = Entry(
                proof: proof, receipt: receipt, fullVerificationCount: count)
            touch(recordingID)
            while order.count > capacity {
                entries.removeValue(forKey: order.removeLast())
            }
        }

        func fullVerificationCount(for recordingID: String) -> Int {
            lock.lock()
            defer { lock.unlock() }
            return entries[recordingID]?.fullVerificationCount ?? 0
        }

        private func touch(_ recordingID: String) {
            order.removeAll { $0 == recordingID }
            order.insert(recordingID, at: 0)
        }
    }

    private static let verificationCache = VerificationCache()

    static func fullVerificationCountForTesting(recordingID: String) -> Int {
        verificationCache.fullVerificationCount(for: recordingID)
    }

    static func loadAndVerify(session: URL) -> Self? {
        guard let directory = openDirectory(session) else { return nil }
        defer { Darwin.close(directory.descriptor) }
        guard let receiptFile = openRegularFile(
            named: "audio_import.json", in: directory, maximumBytes: 256 * 1_024)
        else { return nil }
        defer { Darwin.close(receiptFile.descriptor) }
        guard let data = readBounded(receiptFile, in: directory, maximumBytes: 256 * 1_024),
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              Set(object.keys) == ["schema_version", "origin", "stage_id", "intent_id", "intent_digest",
                                   "recording_id", "source", "audio_file", "audio_sha256", "audio_bytes",
                                   "sample_rate", "channels", "sample_format", "frames", "transcript_file",
                                   "transcript_sha256", "transcript_bytes", "transcript_entries",
                                   "transcript_segments", "speaker_input"],
              recordingWireInteger(object["schema_version"]) == 1,
              object["origin"] as? String == "audio-file-import",
              let stageID = object["stage_id"] as? String, validUUID(stageID),
              let intentID = object["intent_id"] as? String, validUUID(intentID),
              let intentDigest = object["intent_digest"] as? String, validDigest(intentDigest),
              let recordingID = object["recording_id"] as? String,
              recordingID == session.lastPathComponent, validAddress(recordingID),
              let rawSource = object["source"] as? [String: Any],
              Set(rawSource.keys) == ["sha256", "bytes", "format", "verification"],
              let sourceHash = rawSource["sha256"] as? String, validDigest(sourceHash),
              let sourceBytes = recordingWireInteger(rawSource["bytes"]), (1...2_147_483_648).contains(sourceBytes),
              let sourceFormat = rawSource["format"] as? String, ["wav", "m4a", "mp3"].contains(sourceFormat),
              rawSource["verification"] as? String == "mac-attested",
              object["audio_file"] as? String == "audio_sys.wav",
              let audioHash = object["audio_sha256"] as? String, validDigest(audioHash),
              let audioBytes = recordingWireInteger(object["audio_bytes"]), audioBytes > 44,
              recordingWireInteger(object["sample_rate"]) == 16_000,
              recordingWireInteger(object["channels"]) == 1,
              object["sample_format"] as? String == "s16le",
              let frames = recordingWireInteger(object["frames"]),
              (1...(8 * 60 * 60 * 16_000)).contains(frames),
              object["transcript_file"] as? String == "transcript.jsonl",
              let transcriptHash = object["transcript_sha256"] as? String, validDigest(transcriptHash),
              let transcriptBytes = recordingWireInteger(object["transcript_bytes"]), (1...256 * 1_024 * 1_024).contains(transcriptBytes),
              let transcriptEntries = recordingWireInteger(object["transcript_entries"]),
              (1...1_000_000).contains(transcriptEntries),
              let transcriptSegments = recordingWireInteger(object["transcript_segments"]),
              (0...transcriptEntries).contains(transcriptSegments),
              object["speaker_input"] as? String == "auto_detect",
              Int64(audioBytes) == Int64(frames) * 2 + 44 else { return nil }

        guard let audioFile = openRegularFile(
            named: "audio_sys.wav", in: directory, maximumBytes: Int64(audioBytes)),
              let transcriptFile = openRegularFile(
                  named: "transcript.jsonl", in: directory, maximumBytes: Int64(transcriptBytes))
        else { return nil }
        defer { Darwin.close(audioFile.descriptor) }
        defer { Darwin.close(transcriptFile.descriptor) }
        guard audioFile.identity.byteCount == Int64(audioBytes),
              transcriptFile.identity.byteCount == Int64(transcriptBytes) else { return nil }

        let proof = VerificationProof(
            directory: directory.identity,
            receipt: receiptFile.identity,
            audio: audioFile.identity,
            transcript: transcriptFile.identity)
        let receipt = Self(
            stageID: stageID,
            intentID: intentID,
            intentDigest: intentDigest,
            recordingID: recordingID,
            source: .init(sha256: sourceHash, bytes: sourceBytes, format: sourceFormat),
            audioSHA256: audioHash,
            audioBytes: audioBytes,
            frames: frames,
            transcriptSHA256: transcriptHash,
            transcriptBytes: transcriptBytes,
            transcriptEntries: transcriptEntries,
            transcriptSegments: transcriptSegments,
            speakerInput: "auto_detect")
        if let cached = verificationCache.receipt(for: recordingID, proof: proof),
           cached == receipt,
           isStable(directory), isStable(receiptFile, in: directory),
           isStable(audioFile, in: directory), isStable(transcriptFile, in: directory) {
            return cached
        }

        let audioURL = session.appendingPathComponent("audio_sys.wav")
        guard verifyFile(audioFile, in: directory, bytes: Int64(audioBytes), sha256: audioHash),
              verifyFile(
                  transcriptFile, in: directory,
                  bytes: Int64(transcriptBytes), sha256: transcriptHash),
              let audio = try? AVAudioFile(forReading: audioURL),
              audio.length == Int64(frames),
              audio.fileFormat.sampleRate == 16_000,
              audio.fileFormat.channelCount == 1,
              audio.fileFormat.commonFormat == .pcmFormatInt16,
              audio.fileFormat.streamDescription.pointee.mFormatID == kAudioFormatLinearPCM,
              isStable(directory), isStable(receiptFile, in: directory),
              isStable(audioFile, in: directory), isStable(transcriptFile, in: directory)
        else { return nil }
        verificationCache.store(receipt, for: recordingID, proof: proof)
        return receipt
    }

    func completionMarkerMatches(session: URL) -> Bool {
        guard let data = Self.readBoundedNamedFile(
            session: session, name: "audio_import_complete.json", maximumBytes: 16 * 1_024),
              let value = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              Set(value.keys) == [
                  "version", "recording_id", "intent_id", "intent_digest",
                  "audio_sha256", "transcript_sha256",
              ],
              recordingWireInteger(value["version"]) == 1,
              value["recording_id"] as? String == recordingID,
              value["intent_id"] as? String == intentID,
              value["intent_digest"] as? String == intentDigest,
              value["audio_sha256"] as? String == audioSHA256,
              value["transcript_sha256"] as? String == transcriptSHA256 else { return false }
        return true
    }

    private static func validUUID(_ value: String) -> Bool {
        UUID(uuidString: value)?.uuidString.lowercased() == value
    }

    private static func validDigest(_ value: String) -> Bool {
        value.range(of: #"^[0-9a-f]{64}$"#, options: .regularExpression) != nil
    }

    private static func validAddress(_ value: String) -> Bool {
        value.range(
            of: #"^[0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9]{2}-[0-9]{2}-[0-9]{2}_audioimport_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"#,
            options: .regularExpression) != nil
    }

    private static func openDirectory(_ url: URL) -> OpenDirectory? {
        let descriptor = Darwin.open(url.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        guard descriptor >= 0 else { return nil }
        var opened = stat()
        var named = stat()
        guard Darwin.fstat(descriptor, &opened) == 0,
              opened.st_mode & S_IFMT == S_IFDIR,
              Darwin.lstat(url.path, &named) == 0,
              named.st_mode & S_IFMT == S_IFDIR,
              opened.st_dev == named.st_dev, opened.st_ino == named.st_ino else {
            Darwin.close(descriptor)
            return nil
        }
        return OpenDirectory(
            descriptor: descriptor,
            identity: .init(device: opened.st_dev, inode: opened.st_ino),
            url: url)
    }

    private static func openRegularFile(
        named name: String,
        in directory: OpenDirectory,
        maximumBytes: Int64
    ) -> OpenFile? {
        let descriptor = Darwin.openat(
            directory.descriptor,
            name,
            O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC)
        guard descriptor >= 0 else { return nil }
        guard let identity = try? ScarecrowMacAudioImportFileIO.fingerprint(fd: descriptor),
              identity.byteCount > 0,
              identity.byteCount <= maximumBytes,
              namedFileIdentity(name, in: directory) == identity,
              isStable(directory) else {
            Darwin.close(descriptor)
            return nil
        }
        return OpenFile(descriptor: descriptor, name: name, identity: identity)
    }

    private static func namedFileIdentity(
        _ name: String,
        in directory: OpenDirectory
    ) -> ScarecrowMacAudioImportFileIO.FileIdentity? {
        var info = stat()
        guard Darwin.fstatat(
            directory.descriptor, name, &info, AT_SYMLINK_NOFOLLOW) == 0,
              info.st_mode & S_IFMT == S_IFREG else { return nil }
        return .init(
            device: info.st_dev,
            inode: info.st_ino,
            byteCount: Int64(info.st_size),
            modificationSeconds: Int64(info.st_mtimespec.tv_sec),
            modificationNanoseconds: Int64(info.st_mtimespec.tv_nsec),
            changeSeconds: Int64(info.st_ctimespec.tv_sec),
            changeNanoseconds: Int64(info.st_ctimespec.tv_nsec))
    }

    private static func isStable(_ directory: OpenDirectory) -> Bool {
        var opened = stat()
        var named = stat()
        return Darwin.fstat(directory.descriptor, &opened) == 0
            && Darwin.lstat(directory.url.path, &named) == 0
            && opened.st_mode & S_IFMT == S_IFDIR
            && named.st_mode & S_IFMT == S_IFDIR
            && opened.st_dev == directory.identity.device
            && opened.st_ino == directory.identity.inode
            && named.st_dev == directory.identity.device
            && named.st_ino == directory.identity.inode
    }

    private static func isStable(_ file: OpenFile, in directory: OpenDirectory) -> Bool {
        (try? ScarecrowMacAudioImportFileIO.fingerprint(fd: file.descriptor)) == file.identity
            && namedFileIdentity(file.name, in: directory) == file.identity
            && isStable(directory)
    }

    private static func readBoundedNamedFile(
        session: URL,
        name: String,
        maximumBytes: Int
    ) -> Data? {
        guard let directory = openDirectory(session) else { return nil }
        defer { Darwin.close(directory.descriptor) }
        guard let file = openRegularFile(
            named: name, in: directory, maximumBytes: Int64(maximumBytes)) else { return nil }
        defer { Darwin.close(file.descriptor) }
        return readBounded(file, in: directory, maximumBytes: maximumBytes)
    }

    private static func readBounded(
        _ file: OpenFile,
        in directory: OpenDirectory,
        maximumBytes: Int
    ) -> Data? {
        guard file.identity.byteCount <= Int64(maximumBytes),
              Darwin.lseek(file.descriptor, 0, SEEK_SET) == 0 else { return nil }
        var data = Data(capacity: Int(file.identity.byteCount))
        var buffer = [UInt8](repeating: 0, count: 64 * 1_024)
        while data.count <= maximumBytes {
            let remaining = maximumBytes + 1 - data.count
            let requested = min(buffer.count, remaining)
            let count = buffer.withUnsafeMutableBytes { bytes in
                Darwin.read(file.descriptor, bytes.baseAddress, requested)
            }
            if count < 0 && errno == EINTR { continue }
            guard count >= 0 else { return nil }
            if count == 0 { break }
            data.append(contentsOf: buffer.prefix(count))
            if data.count > maximumBytes { return nil }
        }
        guard Int64(data.count) == file.identity.byteCount,
              isStable(file, in: directory) else { return nil }
        return data
    }

    private static func verifyFile(
        _ file: OpenFile,
        in directory: OpenDirectory,
        bytes: Int64,
        sha256: String
    ) -> Bool {
        guard file.identity.byteCount == bytes,
              Darwin.lseek(file.descriptor, 0, SEEK_SET) == 0 else { return false }
        var hasher = SHA256()
        var observed: Int64 = 0
        var buffer = [UInt8](repeating: 0, count: 1_048_576)
        while true {
            let count = buffer.withUnsafeMutableBytes { bytes in
                Darwin.read(file.descriptor, bytes.baseAddress, bytes.count)
            }
            if count < 0 && errno == EINTR { continue }
            guard count >= 0 else { return false }
            if count == 0 { break }
            let (next, overflow) = observed.addingReportingOverflow(Int64(count))
            guard !overflow, next <= bytes else { return false }
            observed = next
            hasher.update(data: Data(buffer.prefix(count)))
        }
        guard observed == bytes, isStable(file, in: directory) else { return false }
        return hasher.finalize().map { String(format: "%02x", $0) }.joined() == sha256
    }
}
