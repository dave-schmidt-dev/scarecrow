import CryptoKit
import Darwin
import Foundation

/// Atomic writes reject stale snapshots under a shared library-root file lock.
public struct ScarecrowLibraryReadingStateStore: Sendable {
    public let root: URL
    public init(root: URL) { self.root = root.standardizedFileURL }
    public var identity: String {
        var info = stat()
        let exists = lstat(root.path, &info) == 0
        let text = "\(root.path)|\(exists ? info.st_dev : 0)|\(exists ? info.st_ino : 0)"
        return SHA256.hash(data: Data(text.utf8)).map { String(format: "%02x", $0) }.joined()
    }
    private var path: URL { root.appendingPathComponent(".recording-library-ui-state.json") }
    public func load() -> ScarecrowLibraryReadingState {
        let empty = ScarecrowLibraryReadingState(libraryIdentity: identity)
        guard ScarecrowMacRecordingAudioInventory.directory(root), ScarecrowMacRecordingAudioInventory.regular(path),
              let size = try? path.resourceValues(forKeys: [.fileSizeKey]).fileSize, size <= 64 * 1024,
              let data = try? Data(contentsOf: path), data.count <= 64 * 1024,
              let value = try? JSONDecoder().decode(ScarecrowLibraryReadingState.self, from: data),
              value.isValid, value.libraryIdentity == identity else { return empty }
        return value
    }
    public func save(_ value: ScarecrowLibraryReadingState) throws {
        guard value.isValid, value.libraryIdentity == identity, ScarecrowMacRecordingAudioInventory.directory(root) else {
            throw CocoaError(.fileWriteInvalidFileName)
        }
        let data = try JSONEncoder().encode(value)
        guard data.count <= 64 * 1024 else { throw CocoaError(.fileWriteOutOfSpace) }
        let directoryFD = open(root.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
        guard directoryFD >= 0 else { throw CocoaError(.fileWriteNoPermission) }
        defer { close(directoryFD) }
        let lockFD = openat(directoryFD, ".recording-library-ui-state.lock", O_CREAT | O_RDWR | O_NOFOLLOW | O_NONBLOCK, 0o600)
        guard lockFD >= 0 else { throw CocoaError(.fileWriteNoPermission) }
        defer { close(lockFD) }
        var lockInfo = stat()
        guard fstat(lockFD, &lockInfo) == 0, lockInfo.st_mode & S_IFMT == S_IFREG else { throw CocoaError(.fileWriteNoPermission) }
        guard flock(lockFD, LOCK_EX) == 0 else { throw CocoaError(.fileWriteNoPermission) }
        defer { flock(lockFD, LOCK_UN) }
        let current = load()
        guard current.revision < value.revision || current == value else { return }
        var existing = stat()
        if fstatat(directoryFD, path.lastPathComponent, &existing, AT_SYMLINK_NOFOLLOW) == 0,
           existing.st_mode & S_IFMT != S_IFREG { throw CocoaError(.fileWriteNoPermission) }
        let temp = ".recording-library-ui-state.\(UUID().uuidString).tmp"
        let descriptor = openat(directoryFD, temp, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0o600)
        guard descriptor >= 0 else { throw CocoaError(.fileWriteNoPermission) }
        defer { close(descriptor); unlinkat(directoryFD, temp, 0) }
        try data.withUnsafeBytes { buffer in
            var position = 0
            while position < buffer.count {
                let count = write(descriptor, buffer.baseAddress!.advanced(by: position), buffer.count - position)
                guard count > 0 else { throw CocoaError(.fileWriteUnknown) }; position += count
            }
        }
        guard fsync(descriptor) == 0, renameat(directoryFD, temp, directoryFD, path.lastPathComponent) == 0,
              fsync(directoryFD) == 0 else { throw CocoaError(.fileWriteUnknown) }
    }
}
