import Darwin
import Foundation

/// Closed-audio read admission. Trash integration can drain these reads before moving a session.
public enum ScarecrowRecordingArchiveOperations {
    struct AudioRead {
        let root: URL
        let session: URL
        let inventory: ScarecrowMacRecordingAudioInventory
        let segmentIdentities: [URL: Identity]
        private let deadline: TimeInterval
        private let rootIdentity: Identity
        private let sessionIdentity: Identity

        init(root: URL, session: URL, inventory: ScarecrowMacRecordingAudioInventory) throws {
            self.root = root.standardizedFileURL
            self.session = session.standardizedFileURL
            self.inventory = inventory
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
            try Task.checkCancellation()
            guard ProcessInfo.processInfo.systemUptime < deadline,
                  ScarecrowMacRecordingAudioInventory.directory(root),
                  ScarecrowMacRecordingAudioInventory.directory(session),
                  try Identity(path: root).sameObject(as: rootIdentity),
                  try Identity(path: session).sameObject(as: sessionIdentity),
                  let names = try? FileManager.default.contentsOfDirectory(atPath: session.path),
                  names.count <= 10_000,
                  Set(names).isDisjoint(with: [".active", ".incomplete", ".resume", ".discarded"]),
                  !names.contains(where: { $0.hasSuffix(".incomplete") || $0.hasSuffix(".partial") || $0.hasSuffix(".tmp") }) else {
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
