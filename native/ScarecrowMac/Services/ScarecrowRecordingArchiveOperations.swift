import Darwin
import Foundation
import CryptoKit

/// Root/address-scoped native handle admission, frozen before the backend movement ticket.
public enum ScarecrowRecordingArchiveOperations {
    public enum AdmissionError: Error, LocalizedError {
        case fenced, invalidAddress, handlesDidNotDrain, metadataBusy
        public var errorDescription: String? {
            switch self {
            case .fenced: return "This recording is awaiting Trash recovery."
            case .invalidAddress: return "The recording address is outside this library."
            case .handlesDidNotDrain: return "Recording files are still in use. Recovery remains pending."
            case .metadataBusy: return "Recording metadata is busy. Try again."
            }
        }
    }
    private struct Readers {
        var intent: String?
        var handles: [UUID: (@Sendable () async -> Void)?] = [:]
    }
    private final class Registry: @unchecked Sendable {
        let lock = NSLock()
        var entries: [String: Readers] = [:]
    }
    private static let registry = Registry()

    public final class ReadLease: @unchecked Sendable {
        fileprivate let key: String
        fileprivate let id = UUID()
        public let recordingID: String
        public let root: URL
        public let identity: String?
        public let generation: String?
        private let descriptorLock = NSLock()
        private var descriptor: Int32?
        fileprivate init(key: String, root: URL, recordingID: String, descriptor: Int32, ledger: [String: Any]?) {
            self.key = key; self.root = root; self.recordingID = recordingID; self.descriptor = descriptor
            identity = ledger?["recording_id"] as? String; generation = ledger?["generation"] as? String
        }
        public func validate() throws {
            try Task.checkCancellation()
            let allowed = ScarecrowRecordingArchiveOperations.registry.lock.withLock {
                ScarecrowRecordingArchiveOperations.registry.entries[key]?.intent == nil && ScarecrowRecordingArchiveOperations.registry.entries[key]?.handles.keys.contains(id) == true
            }
            guard allowed, descriptorLock.withLock({ descriptor != nil }) else { throw AdmissionError.fenced }
            let ledger = try ScarecrowRecordingArchiveOperations.readLedger(root: root, recordingID: recordingID)
            try ScarecrowRecordingArchiveOperations.checkReadable(ledger)
            if let generation, ledger?["generation"] as? String != generation { throw AdmissionError.fenced }
        }
        /// Native publications use the existing root transaction lock before their own metadata lock.
        public func withCurrent<T>(_ operation: () throws -> T) throws -> T {
            let path = root.appendingPathComponent(".trash-intents/transaction.lock")
            let fd = open(path.path, O_CREAT | O_RDWR | O_NOFOLLOW | O_NONBLOCK, S_IRUSR | S_IWUSR)
            guard fd >= 0 else { throw AdmissionError.fenced }
            defer { Darwin.close(fd) }
            _ = try Identity(descriptor: fd)
            // Contention is ordinary serialization, not evidence of a durable Trash intent.
            let deadline = ProcessInfo.processInfo.systemUptime + 5
            while flock(fd, LOCK_EX | LOCK_NB) != 0 {
                let code = errno
                guard code == EWOULDBLOCK || code == EAGAIN || code == EINTR else { throw AdmissionError.fenced }
                try Task.checkCancellation()
                guard ProcessInfo.processInfo.systemUptime < deadline else { throw AdmissionError.metadataBusy }
                Thread.sleep(forTimeInterval: 0.005)
            }
            try validate()
            return try operation()
        }
        public func checkCurrent() throws { try validate() }
        public func release() { close() }
        public func close() {
            descriptorLock.withLock {
                if let descriptor { Darwin.close(descriptor); self.descriptor = nil }
            }
            ScarecrowRecordingArchiveOperations.registry.lock.withLock {
                ScarecrowRecordingArchiveOperations.registry.entries[key]?.handles.removeValue(forKey: id)
                if ScarecrowRecordingArchiveOperations.registry.entries[key]?.intent == nil && ScarecrowRecordingArchiveOperations.registry.entries[key]?.handles.isEmpty == true {
                    ScarecrowRecordingArchiveOperations.registry.entries.removeValue(forKey: key)
                }
            }
        }
        deinit { close() }
    }

    private static func key(root: URL, recordingID: String) throws -> String {
        guard !recordingID.isEmpty, recordingID != ".", recordingID != "..",
              !recordingID.contains("/"), !recordingID.contains("\\"), !recordingID.contains("\0"),
              root.standardizedFileURL == root.resolvingSymlinksInPath().standardizedFileURL else {
            throw AdmissionError.invalidAddress
        }
        return root.standardizedFileURL.appendingPathComponent(recordingID, isDirectory: true).path
    }
    private static func ledgerKey(_ address: String) -> String {
        SHA256.hash(data: Data(address.utf8)).map { String(format: "%02x", $0) }.joined()
    }
    private static func ledgerDirectory(root: URL, create: Bool) throws -> URL? {
        let directory = root.appendingPathComponent(".trash-intents", isDirectory: true)
        var info = stat()
        if lstat(directory.path, &info) != 0 {
            guard errno == ENOENT else { throw AdmissionError.fenced }
            if !create { return nil }
            guard mkdir(directory.path, S_IRWXU) == 0 || errno == EEXIST else { throw AdmissionError.fenced }
        }
        guard ScarecrowMacRecordingAudioInventory.directory(directory) else { throw AdmissionError.fenced }
        return directory
    }
    /// Bounded raw ledger read is also available for strict tombstoned phone-receipt replay.
    public static func readLedger(root: URL, recordingID: String) throws -> [String: Any]? {
        _ = try key(root: root, recordingID: recordingID)
        guard let directory = try ledgerDirectory(root: root, create: false) else { return nil }
        let path = directory.appendingPathComponent(ledgerKey(recordingID) + ".json")
        let fd = open(path.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        if fd < 0, errno == ENOENT { return nil }
        guard fd >= 0 else { throw AdmissionError.fenced }
        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true); defer { try? handle.close() }
        let stamp = try Identity(descriptor: fd)
        guard stamp.bytes <= 65536, let data = try handle.read(upToCount: 65537), data.count <= 65536,
              let value = (try JSONSerialization.jsonObject(with: data)) as? [String: Any],
              recordingWireInteger(value["schema"]) == 1, value["address"] as? String == recordingID,
              let identity = value["recording_id"] as? String, !identity.isEmpty, identity.utf8.count <= 128,
              let generation = value["generation"] as? String, !generation.isEmpty, generation.utf8.count <= 128,
              value["state"] is String, stamp == (try Identity(descriptor: fd)) else { throw AdmissionError.fenced }
        return value
    }
    private static func checkReadable(_ ledger: [String: Any]?) throws {
        if let ledger, !["current", "cancelled", "failed", "restored"].contains(ledger["state"] as? String ?? "") {
            throw AdmissionError.fenced
        }
    }
    public static func beginRead(root: URL, recordingID: String,
                                 onFreeze: (@Sendable () async -> Void)? = nil) throws -> ReadLease {
        let key = try key(root: root, recordingID: recordingID)
        guard let directory = try ledgerDirectory(root: root, create: true) else { throw AdmissionError.fenced }
        let fd = open(directory.appendingPathComponent(ledgerKey(recordingID) + ".lock").path,
                      O_RDWR | O_CREAT | O_NOFOLLOW | O_NONBLOCK, S_IRUSR | S_IWUSR)
        guard fd >= 0 else { throw AdmissionError.fenced }
        var transferred = false
        defer { if !transferred { Darwin.close(fd) } }
        guard flock(fd, LOCK_SH | LOCK_NB) == 0 else { throw AdmissionError.fenced }
        let ledger = try readLedger(root: root, recordingID: recordingID)
        try checkReadable(ledger)
        let marker = URL(fileURLWithPath: key, isDirectory: true).appendingPathComponent(".scarecrow-trash-action.json")
        var markerInfo = stat()
        guard lstat(marker.path, &markerInfo) != 0, errno == ENOENT else { throw AdmissionError.fenced }
        return try registry.lock.withLock {
            guard registry.entries[key]?.intent == nil else { throw AdmissionError.fenced }
            let lease = ReadLease(key: key, root: root, recordingID: recordingID, descriptor: fd, ledger: ledger)
            var entry = registry.entries[key] ?? Readers()
            entry.handles[lease.id] = .some(onFreeze); registry.entries[key] = entry
            transferred = true
            return lease
        }
    }
    public static func isFenced(root: URL, recordingID: String) -> Bool {
        guard let key = try? key(root: root, recordingID: recordingID) else { return true }
        if registry.lock.withLock({ registry.entries[key]?.intent != nil }) { return true }
        do { try checkReadable(readLedger(root: root, recordingID: recordingID)); return false }
        catch { return true }
    }

    /// Lock order: native admission closes first; callbacks run unlocked; backend fence/store follows drain.
    /// A timeout retains this recording's fence and cannot authorize movement or an automatic retry.
    public static func freezeAndDrain(root: URL, recordingID: String, intentID: String,
                                      timeout: TimeInterval = 5) async throws {
        let key = try key(root: root, recordingID: recordingID)
        let callbacks: [@Sendable () async -> Void] = try registry.lock.withLock {
            var entry = registry.entries[key] ?? Readers()
            guard entry.intent == nil || entry.intent == intentID else { throw AdmissionError.fenced }
            entry.intent = intentID; registry.entries[key] = entry
            return entry.handles.values.compactMap { $0 }
        }
        for callback in callbacks { await callback() }
        let deadline = ProcessInfo.processInfo.systemUptime + max(0, min(timeout, 30))
        while registry.lock.withLock({ registry.entries[key]?.handles.isEmpty == false }) {
            try Task.checkCancellation()
            guard ProcessInfo.processInfo.systemUptime < deadline else { throw AdmissionError.handlesDidNotDrain }
            try await Task.sleep(for: .milliseconds(10))
        }
    }

    /// Only a proven pre-move rejection or confirmed restoration may retire a matching fence.
    public static func releaseFence(root: URL, recordingID: String, intentID: String) throws {
        let key = try key(root: root, recordingID: recordingID)
        try registry.lock.withLock {
            guard let entry = registry.entries[key], entry.intent == intentID,
                  entry.handles.isEmpty else { throw AdmissionError.fenced }
            registry.entries.removeValue(forKey: key)
        }
    }

    struct AudioRead {
        let root: URL
        let session: URL
        let inventory: ScarecrowMacRecordingAudioInventory
        let segmentIdentities: [URL: Identity]
        let lease: ReadLease
        private let deadline: TimeInterval
        private let rootIdentity: Identity
        private let sessionIdentity: Identity

        init(root: URL, session: URL, inventory: ScarecrowMacRecordingAudioInventory) throws {
            self.root = root.standardizedFileURL
            self.session = session.standardizedFileURL
            self.inventory = inventory
            lease = try ScarecrowRecordingArchiveOperations.beginRead(root: self.root, recordingID: self.session.lastPathComponent)
            deadline = ProcessInfo.processInfo.systemUptime + 120
            let segments = inventory.channels.flatMap(\.segments)
            guard segments.count <= 10_000 else { throw ScarecrowMacShareExporterError.invalidSource }
            var identities: [URL: Identity] = [:]
            for segment in segments {
                guard segment.url.deletingLastPathComponent().standardizedFileURL == self.session,
                      identities[segment.url] == nil else { throw ScarecrowMacShareExporterError.invalidSource }
                identities[segment.url] = try Identity(path: segment.url)
            }
            segmentIdentities = identities
            guard self.session.deletingLastPathComponent() == self.root,
                  ScarecrowMacRecordingAudioInventory.directory(self.root),
                  ScarecrowMacRecordingAudioInventory.directory(self.session) else {
                throw ScarecrowMacShareExporterError.sourceOutsideRecordings
            }
            rootIdentity = try Identity(path: self.root)
            sessionIdentity = try Identity(path: self.session)
            try validate()
        }

        /// Check the whole inventory at admission and completion, including phone receipts.
        func validateInventory() throws {
            try validate()
            guard ScarecrowMacRecordingAudioInventory.scan(session: session, libraryRoot: root) == inventory else {
                throw ScarecrowMacShareExporterError.invalidSource
            }
        }

        /// Cheap checks between bounded reads; no source handle survives a failed check.
        func validate() throws {
            try lease.validate()
            guard ProcessInfo.processInfo.systemUptime < deadline,
                  ScarecrowMacRecordingAudioInventory.directory(root),
                  ScarecrowMacRecordingAudioInventory.directory(session),
                  try Identity(path: root).sameObject(as: rootIdentity),
                  try Identity(path: session).sameObject(as: sessionIdentity),
                  // Admission is refused while the layout is mid-migration and
                  // for any staging name in the root or the state directory.
                  let entries = try? ScarecrowSessionLayout.entryNames(in: session),
                  entries.root.count + entries.state.count <= 10_000,
                  Set(entries.root + entries.state).isDisjoint(with: [".active", ".incomplete", ".resume", ".discarded"]),
                  !(entries.root + entries.state).contains(where: {
                      $0.hasSuffix(".incomplete") || $0.hasSuffix(".partial") || $0.hasSuffix(".tmp")
                  }) else {
                throw ScarecrowMacShareExporterError.invalidSource
            }
        }
    }

    /// Compare an opened descriptor with its path, rather than trusting a pre-open check.
    struct Identity: Equatable, Sendable {
        let device: dev_t
        let inode: ino_t
        let bytes: off_t
        let modifiedSeconds: Int
        let modifiedNanoseconds: Int
        let changedSeconds: Int
        let changedNanoseconds: Int

        init(_ value: stat) {
            device = value.st_dev; inode = value.st_ino; bytes = value.st_size
            modifiedSeconds = value.st_mtimespec.tv_sec; modifiedNanoseconds = value.st_mtimespec.tv_nsec
            changedSeconds = value.st_ctimespec.tv_sec; changedNanoseconds = value.st_ctimespec.tv_nsec
        }
        init(path: URL) throws {
            var value = stat()
            guard lstat(path.path, &value) == 0 else { throw ScarecrowMacShareExporterError.invalidSource }
            self.init(value)
        }
        init(descriptor: Int32) throws {
            var value = stat()
            guard fstat(descriptor, &value) == 0, (value.st_mode & S_IFMT) == S_IFREG else {
                throw ScarecrowMacShareExporterError.invalidSource
            }
            self.init(value)
        }
        init(directoryDescriptor: Int32) throws {
            var value = stat()
            guard fstat(directoryDescriptor, &value) == 0, (value.st_mode & S_IFMT) == S_IFDIR else {
                throw ScarecrowMacShareExporterError.invalidSource
            }
            self.init(value)
        }
        func sameObject(as other: Self) -> Bool { device == other.device && inode == other.inode }
    }
}
