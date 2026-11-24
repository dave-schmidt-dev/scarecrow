import CryptoKit
import Darwin
import Foundation
import ScarecrowShared

/// Holds the same cross-process reader lease that fences Mac archive Trash.
/// The lease remains open until the complete nearby response has been sent.
final class ScarecrowNearbyResultReadPermit: @unchecked Sendable {
    private let recordingsRoot: URL
    private let address: String
    private let lockName: String
    private let descriptorLock = NSLock()
    private var lockDescriptor: Int32?
    private var directoryDescriptor: Int32?

    private init(
        recordingsRoot: URL,
        address: String,
        lockName: String,
        lockDescriptor: Int32,
        directoryDescriptor: Int32
    ) {
        self.recordingsRoot = recordingsRoot
        self.address = address
        self.lockName = lockName
        self.lockDescriptor = lockDescriptor
        self.directoryDescriptor = directoryDescriptor
    }

    static func acquire(recordingsRoot: URL, address: String) throws -> Self {
        guard isPlainAddress(address) else {
            throw ScarecrowNearbyResultsProviderError.unavailable
        }
        let directoryFD = try openTrashDirectory(recordingsRoot: recordingsRoot)
        let key = digest(Data(address.utf8))
        let lockName = key + ".lock"
        let fd: Int32
        do {
            fd = try openLock(in: directoryFD, name: lockName)
        } catch {
            _ = close(directoryFD)
            throw ScarecrowNearbyResultsProviderError.busy
        }
        guard flock(fd, LOCK_SH | LOCK_NB) == 0 else {
            _ = close(fd)
            _ = close(directoryFD)
            throw ScarecrowNearbyResultsProviderError.busy
        }
        let permit = Self(
            recordingsRoot: recordingsRoot,
            address: address,
            lockName: lockName,
            lockDescriptor: fd,
            directoryDescriptor: directoryFD)
        do {
            try permit.checkCurrent()
            return permit
        } catch {
            permit.release()
            throw ScarecrowNearbyResultsProviderError.fenced
        }
    }

    func checkCurrent() throws {
        let descriptors = descriptorLock.withLock { (lockDescriptor, directoryDescriptor) }
        guard let lockFD = descriptors.0, let directoryFD = descriptors.1 else {
            throw ScarecrowNearbyResultsProviderError.fenced
        }
        let directory = recordingsRoot.appendingPathComponent(".trash-intents", isDirectory: true)
        var pinned = stat()
        var current = stat()
        guard fstat(directoryFD, &pinned) == 0,
              lstat(directory.path, &current) == 0,
              (current.st_mode & S_IFMT) == S_IFDIR,
              pinned.st_dev == current.st_dev,
              pinned.st_ino == current.st_ino,
              pinned.st_uid == getuid(),
              (pinned.st_mode & 0o777) == 0o700,
              fcntl(lockFD, F_GETFD) >= 0 else {
            throw ScarecrowNearbyResultsProviderError.fenced
        }
        var lockInfo = stat()
        var linkedLockInfo = stat()
        guard fstat(lockFD, &lockInfo) == 0,
              lockName.withCString({
                  fstatat(directoryFD, $0, &linkedLockInfo, AT_SYMLINK_NOFOLLOW)
              }) == 0,
              (lockInfo.st_mode & S_IFMT) == S_IFREG,
              lockInfo.st_uid == getuid(),
              (lockInfo.st_mode & 0o777) == 0o600,
              lockInfo.st_dev == linkedLockInfo.st_dev,
              lockInfo.st_ino == linkedLockInfo.st_ino else {
            throw ScarecrowNearbyResultsProviderError.fenced
        }
        guard let data = try Self.readRegularIntentWithoutFollowingSymlinks(
            in: directoryFD, name: Self.digest(Data(address.utf8)) + ".json") else { return }
        guard
              let record = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              record["schema"] as? Int == 1,
              record["address"] as? String == address,
              let recordingID = record["recording_id"] as? String,
              !recordingID.isEmpty,
              let generation = record["generation"] as? String,
              !generation.isEmpty,
              let state = record["state"] as? String,
              ["current", "cancelled", "failed", "restored"].contains(state) else {
            throw ScarecrowNearbyResultsProviderError.fenced
        }
    }

    func release() {
        let descriptors = descriptorLock.withLock { () -> (Int32?, Int32?) in
            defer {
                lockDescriptor = nil
                directoryDescriptor = nil
            }
            return (lockDescriptor, directoryDescriptor)
        }
        if let fd = descriptors.0 { _ = close(fd) }
        if let fd = descriptors.1 { _ = close(fd) }
    }

    deinit {
        release()
    }

    private static func openTrashDirectory(recordingsRoot: URL) throws -> Int32 {
        let rootFD = recordingsRoot.path.withCString {
            open($0, O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
        }
        guard rootFD >= 0 else { throw ScarecrowNearbyResultsProviderError.unavailable }
        defer { _ = close(rootFD) }
        let name = ".trash-intents"
        if name.withCString({ mkdirat(rootFD, $0, 0o700) }) != 0 && errno != EEXIST {
            throw ScarecrowNearbyResultsProviderError.unavailable
        }
        let fd = name.withCString {
            openat(rootFD, $0, O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
        }
        guard fd >= 0 else { throw ScarecrowNearbyResultsProviderError.unavailable }
        var info = stat()
        guard fstat(fd, &info) == 0,
              (info.st_mode & S_IFMT) == S_IFDIR,
              info.st_uid == getuid(),
              (info.st_mode & 0o777) == 0o700 else {
            _ = close(fd)
            throw ScarecrowNearbyResultsProviderError.unavailable
        }
        return fd
    }

    private static func openLock(in directoryFD: Int32, name: String) throws -> Int32 {
        let fd = name.withCString {
            openat(directoryFD, $0, O_CREAT | O_EXCL | O_RDWR | O_NOFOLLOW | O_NONBLOCK, 0o600)
        }
        if fd >= 0 { return fd }
        guard errno == EEXIST else { throw ScarecrowNearbyResultsProviderError.busy }
        let existing = name.withCString {
            openat(directoryFD, $0, O_RDWR | O_NOFOLLOW | O_NONBLOCK)
        }
        guard existing >= 0 else { throw ScarecrowNearbyResultsProviderError.busy }
        var info = stat()
        guard fstat(existing, &info) == 0,
              (info.st_mode & S_IFMT) == S_IFREG,
              info.st_uid == getuid(),
              (info.st_mode & 0o777) == 0o600 else {
            _ = close(existing)
            throw ScarecrowNearbyResultsProviderError.unavailable
        }
        return existing
    }

    private static func isPlainAddress(_ value: String) -> Bool {
        !value.isEmpty
            && value.utf8.count <= 255
            && value != "."
            && value != ".."
            && !value.contains("/")
            && !value.contains("\\")
            && !value.contains("\u{0}")
    }

    private static func readRegularIntentWithoutFollowingSymlinks(
        in directoryFD: Int32,
        name: String
    ) throws -> Data? {
        let fd = name.withCString {
            openat(directoryFD, $0, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        }
        guard fd >= 0 else {
            if errno == ENOENT { return nil }
            throw ScarecrowNearbyResultsProviderError.fenced
        }
        defer { _ = close(fd) }
        var info = stat()
        guard fstat(fd, &info) == 0,
              (info.st_mode & S_IFMT) == S_IFREG,
              info.st_size <= 65_536 else {
            throw ScarecrowNearbyResultsProviderError.fenced
        }
        var result = Data()
        var buffer = [UInt8](repeating: 0, count: 4096)
        while true {
            let count = buffer.withUnsafeMutableBytes {
                Darwin.read(fd, $0.baseAddress, $0.count)
            }
            guard count >= 0 else { throw ScarecrowNearbyResultsProviderError.fenced }
            if count == 0 { break }
            guard result.count <= 65_536 - count else {
                throw ScarecrowNearbyResultsProviderError.fenced
            }
            result.append(contentsOf: buffer.prefix(count))
        }
        return result
    }

    private static func digest(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }
}

/// A prepared result retains the Trash lease through the final network frame.
final class ScarecrowNearbyResultDelivery: @unchecked Sendable {
    let payload: ScarecrowNearbyResultPayload
    private let permit: ScarecrowNearbyResultReadPermit
    private let validatePair: @MainActor () -> Bool
    private let source: ScarecrowNearbyResultSource
    private let recordingsDirectory: URL

    init(
        payload: ScarecrowNearbyResultPayload,
        permit: ScarecrowNearbyResultReadPermit,
        source: ScarecrowNearbyResultSource,
        recordingsDirectory: URL,
        validatePair: @escaping @MainActor () -> Bool
    ) {
        self.payload = payload
        self.permit = permit
        self.source = source
        self.recordingsDirectory = recordingsDirectory
        self.validatePair = validatePair
    }

    @MainActor
    func validateBeforeSend() throws {
        guard validatePair(),
              (try? ScarecrowMacResultOwnership.verify(
                recordingsDirectory: recordingsDirectory, source: source)) != nil else {
            throw ScarecrowNearbyResultsProviderError.fenced
        }
        try permit.checkCurrent()
    }

    func release() {
        permit.release()
    }
}
