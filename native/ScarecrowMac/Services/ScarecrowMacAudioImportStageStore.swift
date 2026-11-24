import CryptoKit
import Darwin
import Foundation

/// Durable, path-free metadata for one Mac-owned preadmission audio stage.
enum ScarecrowMacAudioImportStageStore {
    struct Manifest: Codable, Equatable, Sendable {
        let schemaVersion: Int
        let stageID: String
        let sourceSHA256: String
        let sourceByteCount: Int64
        let sourceFormat: ScarecrowMacAudioImportSourceFormat
        let audioSHA256: String
        let audioByteCount: Int64
        let frameCount: Int64
        let sampleRate: Int
        let channels: Int
        let sampleFormat: String

        enum CodingKeys: String, CodingKey {
            case schemaVersion = "schema_version"
            case stageID = "stage_id"
            case sourceSHA256 = "source_sha256"
            case sourceByteCount = "source_bytes"
            case sourceFormat = "source_format"
            case audioSHA256 = "audio_sha256"
            case audioByteCount = "audio_bytes"
            case frameCount = "frames"
            case sampleRate = "sample_rate"
            case channels
            case sampleFormat = "sample_format"
        }

        func validate(expectedStageID: UUID) throws {
            let expectedAudioBytes = frameCount.multipliedReportingOverflow(by: 2)
            guard schemaVersion == 1,
                  UUID(uuidString: stageID)?.uuidString.lowercased() == stageID,
                  stageID == expectedStageID.uuidString.lowercased(),
                  Self.isDigest(sourceSHA256),
                  (1...ScarecrowMacAudioFileImport.maximumSourceBytes).contains(sourceByteCount),
                  Self.isDigest(audioSHA256),
                  (1...ScarecrowMacAudioFileImport.maximumOutputFrames).contains(frameCount),
                  !expectedAudioBytes.overflow,
                  audioByteCount == expectedAudioBytes.partialValue + 44,
                  sampleRate == ScarecrowMacAudioFileImport.outputSampleRate,
                  channels == ScarecrowMacAudioFileImport.outputChannels,
                  sampleFormat == "s16le" else {
                throw ScarecrowMacAudioFileImportError.invalidAudio
            }
        }

        private static func isDigest(_ value: String) -> Bool {
            value.utf8.count == 64
                && value.utf8.allSatisfy { (48...57).contains($0) || (97...102).contains($0) }
        }
    }

    private static let maximumManifestBytes = 4 * 1_024
    private static let manifestKeys: Set<String> = [
        "schema_version", "stage_id", "source_sha256", "source_bytes", "source_format",
        "audio_sha256", "audio_bytes", "frames", "sample_rate", "channels", "sample_format",
    ]

    static func manifestName(stageID: UUID) -> String {
        stageID.uuidString.lowercased() + ".json"
    }

    static func pendingStageIDs(recordingsRoot: URL, directoryFD: Int32) throws -> [UUID] {
        let inboxURL = recordingsRoot.appendingPathComponent(".audio_import_inbox", isDirectory: true)
        guard sameDirectory(inboxURL, fd: directoryFD) else {
            throw ScarecrowMacAudioFileImportError.unsafeLocation
        }
        let names: [String]
        do { names = try FileManager.default.contentsOfDirectory(atPath: inboxURL.path) }
        catch { throw ScarecrowMacAudioFileImportError.ioFailure }
        guard sameDirectory(inboxURL, fd: directoryFD) else {
            throw ScarecrowMacAudioFileImportError.unsafeLocation
        }
        return names.compactMap { name in
            guard name.hasSuffix(".json") else { return nil }
            let rawID = String(name.dropLast(".json".count))
            guard let id = UUID(uuidString: rawID), id.uuidString.lowercased() == rawID else { return nil }
            return id
        }.sorted { $0.uuidString < $1.uuidString }
    }

    static func pruneUnmanifestedAudioFiles(
        recordingsRoot: URL,
        directoryFD: Int32,
        activeStageIDs: Set<UUID>
    ) throws {
        let inboxURL = recordingsRoot.appendingPathComponent(".audio_import_inbox", isDirectory: true)
        guard sameDirectory(inboxURL, fd: directoryFD) else {
            throw ScarecrowMacAudioFileImportError.unsafeLocation
        }
        let names: [String]
        do { names = try FileManager.default.contentsOfDirectory(atPath: inboxURL.path) }
        catch { throw ScarecrowMacAudioFileImportError.ioFailure }
        guard sameDirectory(inboxURL, fd: directoryFD) else {
            throw ScarecrowMacAudioFileImportError.unsafeLocation
        }
        var changed = false
        for name in names {
            let suffix: String
            let expectedMode: mode_t = 0o600
            if name.hasSuffix(".wav.partial") {
                suffix = ".wav.partial"
            } else if name.hasSuffix(".wav") {
                suffix = ".wav"
            } else if name.hasSuffix(".json.partial") {
                suffix = ".json.partial"
            } else {
                continue
            }
            let rawID = String(name.dropLast(suffix.count))
            guard let stageID = UUID(uuidString: rawID),
                  stageID.uuidString.lowercased() == rawID,
                  !activeStageIDs.contains(stageID),
                  !ScarecrowMacAudioImportFileIO.entryExists(manifestName(stageID: stageID), in: directoryFD) else {
                continue
            }
            changed = try removeIfPresent(name, from: directoryFD, expectedMode: expectedMode) || changed
        }
        if changed && Darwin.fsync(directoryFD) != 0 {
            throw ScarecrowMacAudioFileImportError.ioFailure
        }
    }

    static func openInboxIfPresent(_ root: URL) throws -> Int32? {
        guard root.isFileURL else { throw ScarecrowMacAudioFileImportError.unsafeLocation }
        var rootInfo = stat()
        if lstat(root.path, &rootInfo) != 0 {
            if errno == ENOENT { return nil }
            throw ScarecrowMacAudioFileImportError.ioFailure
        }
        guard rootInfo.st_mode & S_IFMT == S_IFDIR,
              rootInfo.st_uid == geteuid() else {
            throw ScarecrowMacAudioFileImportError.unsafeLocation
        }
        let inbox = root.appendingPathComponent(".audio_import_inbox", isDirectory: true)
        var pathInfo = stat()
        if lstat(inbox.path, &pathInfo) != 0 {
            if errno == ENOENT { return nil }
            throw ScarecrowMacAudioFileImportError.ioFailure
        }
        guard pathInfo.st_mode & S_IFMT == S_IFDIR,
              pathInfo.st_uid == geteuid(),
              pathInfo.st_mode & 0o077 == 0 else {
            throw ScarecrowMacAudioFileImportError.unsafeLocation
        }
        let fd = Darwin.open(inbox.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)
        guard fd >= 0 else { throw ScarecrowMacAudioFileImportError.unsafeLocation }
        var openedInfo = stat()
        guard Darwin.fstat(fd, &openedInfo) == 0,
              openedInfo.st_mode & S_IFMT == S_IFDIR,
              openedInfo.st_uid == geteuid(),
              openedInfo.st_mode & 0o077 == 0,
              (openedInfo.st_dev, openedInfo.st_ino) == (pathInfo.st_dev, pathInfo.st_ino) else {
            Darwin.close(fd)
            throw ScarecrowMacAudioFileImportError.unsafeLocation
        }
        return fd
    }

    static func write(_ manifest: Manifest, to directoryFD: Int32) throws {
        guard let stageID = UUID(uuidString: manifest.stageID) else {
            throw ScarecrowMacAudioFileImportError.invalidAudio
        }
        try manifest.validate(expectedStageID: stageID)
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        let data = try encoder.encode(manifest)
        guard data.count <= maximumManifestBytes else {
            throw ScarecrowMacAudioFileImportError.ioFailure
        }
        let names = ScarecrowMacAudioImportFileIO.StageNames(stageID: stageID)
        let fd = Darwin.openat(
            directoryFD,
            names.manifestPartialName,
            O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC,
            mode_t(0o600))
        guard fd >= 0 else { throw ScarecrowMacAudioFileImportError.ioFailure }
        do {
            try ScarecrowMacAudioImportFileIO.writeAll(data, to: fd)
            guard Darwin.fchmod(fd, mode_t(0o600)) == 0, Darwin.fsync(fd) == 0 else {
                throw ScarecrowMacAudioFileImportError.ioFailure
            }
        } catch {
            Darwin.close(fd)
            throw error
        }
        guard Darwin.close(fd) == 0,
              Darwin.linkat(directoryFD, names.manifestPartialName, directoryFD, names.manifestName, 0) == 0,
              Darwin.unlinkat(directoryFD, names.manifestPartialName, 0) == 0,
              Darwin.fsync(directoryFD) == 0 else {
            throw ScarecrowMacAudioFileImportError.ioFailure
        }
    }

    static func load(stageID: UUID, from directoryFD: Int32) throws -> Manifest? {
        let name = manifestName(stageID: stageID)
        let fd = Darwin.openat(directoryFD, name, O_RDONLY | O_NOFOLLOW | O_CLOEXEC)
        if fd < 0 {
            if errno == ENOENT { return nil }
            throw ScarecrowMacAudioFileImportError.unsafeLocation
        }
        defer { Darwin.close(fd) }
        let before = try safeFileIdentity(
            fd, expectedMode: 0o600, maximumBytes: Int64(maximumManifestBytes))
        guard before.byteCount > 0 else { throw ScarecrowMacAudioFileImportError.invalidAudio }
        let data = try readExactly(fd, byteCount: Int(before.byteCount))
        guard try ScarecrowMacAudioImportFileIO.fingerprint(fd: fd) == before else {
            throw ScarecrowMacAudioFileImportError.sourceChanged
        }
        guard let object = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              Set(object.keys) == manifestKeys else {
            throw ScarecrowMacAudioFileImportError.invalidAudio
        }
        let manifest: Manifest
        do { manifest = try JSONDecoder().decode(Manifest.self, from: data) }
        catch { throw ScarecrowMacAudioFileImportError.invalidAudio }
        try manifest.validate(expectedStageID: stageID)
        return manifest
    }

    static func validateWAVIfPresent(
        stageID: UUID,
        manifest: Manifest,
        directoryFD: Int32
    ) throws -> ScarecrowMacAudioImportFileIO.FileIdentity? {
        let name = ScarecrowMacAudioImportFileIO.StageNames(stageID: stageID).finalName
        let fd = Darwin.openat(directoryFD, name, O_RDONLY | O_NOFOLLOW | O_CLOEXEC)
        if fd < 0 {
            if errno == ENOENT { return nil }
            throw ScarecrowMacAudioFileImportError.unsafeLocation
        }
        defer { Darwin.close(fd) }
        let before = try safeFileIdentity(fd, expectedMode: 0o600, maximumBytes: manifest.audioByteCount)
        guard before.byteCount == manifest.audioByteCount else {
            throw ScarecrowMacAudioFileImportError.invalidAudio
        }
        try validateCanonicalWAV(fd, expectedFrames: manifest.frameCount, expectedBytes: manifest.audioByteCount)
        let digest = try ScarecrowMacAudioImportFileIO.digest(
            fd: fd,
            byteCount: before.byteCount,
            cancellation: ScarecrowMacAudioImportCancellation())
        guard digest == manifest.audioSHA256,
              try ScarecrowMacAudioImportFileIO.fingerprint(fd: fd) == before else {
            throw ScarecrowMacAudioFileImportError.sourceChanged
        }
        return before
    }

    static func cleanRedundantPartials(stageID: UUID, directoryFD: Int32) throws {
        let names = ScarecrowMacAudioImportFileIO.StageNames(stageID: stageID)
        _ = try removeIfPresent(names.partialName, from: directoryFD, expectedMode: 0o600)
        _ = try removeIfPresent(names.manifestPartialName, from: directoryFD, expectedMode: 0o600)
    }

    static func regularFileIdentityIfPresent(
        _ name: String,
        from directoryFD: Int32,
        expectedMode: mode_t
    ) throws -> ScarecrowMacAudioImportFileIO.FileIdentity? {
        var info = stat()
        if Darwin.fstatat(directoryFD, name, &info, AT_SYMLINK_NOFOLLOW) != 0 {
            if errno == ENOENT { return nil }
            throw ScarecrowMacAudioFileImportError.ioFailure
        }
        guard info.st_mode & S_IFMT == S_IFREG,
              info.st_uid == geteuid(),
              info.st_mode & 0o777 == expectedMode,
              info.st_size >= 0 else {
            throw ScarecrowMacAudioFileImportError.unsafeLocation
        }
        return .init(
            device: info.st_dev,
            inode: info.st_ino,
            byteCount: Int64(info.st_size),
            modificationSeconds: Int64(info.st_mtimespec.tv_sec),
            modificationNanoseconds: Int64(info.st_mtimespec.tv_nsec),
            changeSeconds: Int64(info.st_ctimespec.tv_sec),
            changeNanoseconds: Int64(info.st_ctimespec.tv_nsec))
    }

    static func removeIfPresent(
        _ name: String,
        from directoryFD: Int32,
        expectedMode: mode_t,
        expectedIdentity: ScarecrowMacAudioImportFileIO.FileIdentity? = nil
    ) throws -> Bool {
        guard let identity = try regularFileIdentityIfPresent(
            name, from: directoryFD, expectedMode: expectedMode) else { return false }
        if let expectedIdentity, identity != expectedIdentity {
            throw ScarecrowMacAudioFileImportError.sourceChanged
        }
        guard Darwin.unlinkat(directoryFD, name, 0) == 0 else {
            throw ScarecrowMacAudioFileImportError.ioFailure
        }
        return true
    }

    private static func safeFileIdentity(
        _ fd: Int32,
        expectedMode: mode_t,
        maximumBytes: Int64
    ) throws -> ScarecrowMacAudioImportFileIO.FileIdentity {
        var info = stat()
        guard Darwin.fstat(fd, &info) == 0,
              info.st_mode & S_IFMT == S_IFREG,
              info.st_uid == geteuid(),
              info.st_mode & 0o777 == expectedMode,
              info.st_size >= 0,
              Int64(info.st_size) <= maximumBytes else {
            throw ScarecrowMacAudioFileImportError.unsafeLocation
        }
        return try ScarecrowMacAudioImportFileIO.fingerprint(fd: fd)
    }

    private static func sameDirectory(_ url: URL, fd: Int32) -> Bool {
        var pathInfo = stat()
        var openedInfo = stat()
        return lstat(url.path, &pathInfo) == 0
            && Darwin.fstat(fd, &openedInfo) == 0
            && pathInfo.st_mode & S_IFMT == S_IFDIR
            && (pathInfo.st_dev, pathInfo.st_ino) == (openedInfo.st_dev, openedInfo.st_ino)
    }

    private static func readExactly(_ fd: Int32, byteCount: Int) throws -> Data {
        var bytes = [UInt8](repeating: 0, count: byteCount)
        try bytes.withUnsafeMutableBytes { buffer in
            guard let base = buffer.baseAddress else { throw ScarecrowMacAudioFileImportError.ioFailure }
            var offset = 0
            while offset < byteCount {
                let count = Darwin.read(fd, base.advanced(by: offset), byteCount - offset)
                if count < 0 && errno == EINTR { continue }
                guard count > 0 else { throw ScarecrowMacAudioFileImportError.ioFailure }
                offset += count
            }
        }
        return Data(bytes)
    }

    private static func validateCanonicalWAV(
        _ fd: Int32,
        expectedFrames: Int64,
        expectedBytes: Int64
    ) throws {
        var header = [UInt8](repeating: 0, count: 44)
        let count = header.withUnsafeMutableBytes { Darwin.pread(fd, $0.baseAddress, $0.count, 0) }
        guard count == header.count else { throw ScarecrowMacAudioFileImportError.invalidAudio }
        func u16(_ offset: Int) -> UInt16 {
            UInt16(header[offset]) | (UInt16(header[offset + 1]) << 8)
        }
        func u32(_ offset: Int) -> UInt32 {
            UInt32(header[offset])
                | (UInt32(header[offset + 1]) << 8)
                | (UInt32(header[offset + 2]) << 16)
                | (UInt32(header[offset + 3]) << 24)
        }
        let expectedDataBytes = expectedFrames * 2
        guard Array(header[0..<4]) == Array("RIFF".utf8),
              Int64(u32(4)) == expectedBytes - 8,
              Array(header[8..<12]) == Array("WAVE".utf8),
              Array(header[12..<20]) == Array("fmt ".utf8) + [16, 0, 0, 0],
              u16(20) == 1,
              u16(22) == 1,
              u32(24) == 16_000,
              u32(28) == 32_000,
              u16(32) == 2,
              u16(34) == 16,
              Array(header[36..<40]) == Array("data".utf8),
              Int64(u32(40)) == expectedDataBytes,
              expectedBytes == expectedDataBytes + 44 else {
            throw ScarecrowMacAudioFileImportError.invalidAudio
        }
    }
}
