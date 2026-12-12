import Darwin
import Foundation

enum ScarecrowRecordingDurabilityCheckpoint: Equatable, Sendable {
    case beforeReplace
    case afterReplace
    case directorySync
}

/// Durable replacement shared by capture intents, assets and the library journal.
public struct ScarecrowRecordingDurability: Sendable {
    private let didPersist: @Sendable (URL) throws -> Void
    private let checkpoint: @Sendable (URL, ScarecrowRecordingDurabilityCheckpoint) throws -> Void

    public init(didPersist: @escaping @Sendable (URL) throws -> Void = { _ in }) {
        self.didPersist = didPersist
        self.checkpoint = { _, _ in }
    }

    init(
        didPersist: @escaping @Sendable (URL) throws -> Void = { _ in },
        checkpoint: @escaping @Sendable (URL, ScarecrowRecordingDurabilityCheckpoint) throws -> Void
    ) {
        self.didPersist = didPersist
        self.checkpoint = checkpoint
    }

    public func syncDirectory(_ directory: URL) throws {
        let descriptor = open(directory.path, O_RDONLY | O_DIRECTORY)
        guard descriptor >= 0 else { throw ScarecrowRecordingLibraryError.storage("could not open directory") }
        var openDescriptor = true
        defer {
            if openDescriptor { close(descriptor) }
        }
        guard fsync(descriptor) == 0 else {
            throw ScarecrowRecordingLibraryError.storage("could not sync directory")
        }
        let closeResult = close(descriptor)
        openDescriptor = false
        guard closeResult == 0 else {
            throw ScarecrowRecordingLibraryError.storage("could not close directory")
        }
    }

    public func remove(_ url: URL) throws {
        if FileManager.default.fileExists(atPath: url.path) {
            try FileManager.default.removeItem(at: url)
        }
        // Retry must flush even an already absent entry: a previous removal
        // may have succeeded before its directory fsync failed.
        try syncDirectory(url.deletingLastPathComponent())
    }

    public func write(_ data: Data, to url: URL) throws {
        let directory = url.deletingLastPathComponent()
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let temporaryURL = directory.appendingPathComponent(".\(url.lastPathComponent).\(UUID().uuidString).tmp")
        let descriptor = open(temporaryURL.path, O_WRONLY | O_CREAT | O_EXCL, S_IRUSR | S_IWUSR)
        guard descriptor >= 0 else { throw ScarecrowRecordingLibraryError.storage("could not create journal") }
        var openDescriptor = true
        var replacementOccurred = false
        do {
            try data.withUnsafeBytes { bytes in
                var offset = 0
                while offset < bytes.count {
                    let count = Darwin.write(descriptor, bytes.baseAddress!.advanced(by: offset), bytes.count - offset)
                    guard count > 0 else { throw ScarecrowRecordingLibraryError.storage("could not write journal") }
                    offset += count
                }
            }
            guard fsync(descriptor) == 0 else {
                throw ScarecrowRecordingLibraryError.storage("could not sync file")
            }
            let closeResult = close(descriptor)
            openDescriptor = false
            guard closeResult == 0 else {
                throw ScarecrowRecordingLibraryError.storage("could not close file")
            }
            try checkpoint(url, .beforeReplace)
            guard Darwin.rename(temporaryURL.path, url.path) == 0 else {
                throw ScarecrowRecordingLibraryError.storage("could not replace journal")
            }
            replacementOccurred = true
            try checkpoint(url, .afterReplace)
            try checkpoint(url, .directorySync)
            try syncDirectory(directory)
            try checkpoint(url, .directorySync)
            try syncDirectory(directory.deletingLastPathComponent())
            try didPersist(url)
        } catch {
            if openDescriptor { close(descriptor) }
            if !replacementOccurred {
                try? FileManager.default.removeItem(at: temporaryURL)
            }
            throw error
        }
    }

}
