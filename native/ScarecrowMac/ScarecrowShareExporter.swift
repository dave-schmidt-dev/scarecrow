import Darwin
import Foundation

public enum ScarecrowMacShareExporterError: Error, Equatable, LocalizedError, Sendable {
    case actionUnavailable
    case sourceOutsideRecordings
    case invalidSource

    public var errorDescription: String? {
        switch self {
        case .actionUnavailable: return "This recording is not ready to share."
        case .sourceOutsideRecordings: return "The recording is outside Scarecrow storage."
        case .invalidSource: return "The recording audio is not a validated regular file."
        }
    }
}

public struct ScarecrowMacShareExporter: Sendable {
    public let recordingsDirectory: URL
    public let exportDirectory: URL

    public init(
        recordingsDirectory: URL,
        exportDirectory: URL = FileManager.default.temporaryDirectory.resolvingSymlinksInPath()
            .appendingPathComponent("ScarecrowShare", isDirectory: true)
    ) {
        self.recordingsDirectory = recordingsDirectory
        self.exportDirectory = exportDirectory
    }

    /// Legacy single-item callers must not silently discard later segments.
    public func export(_ row: ScarecrowMacRecordingRow) throws -> URL {
        guard row.enabledActions.contains(.shareAudio), row.processingState == .complete else {
            throw ScarecrowMacShareExporterError.actionUnavailable
        }
        let inventory = ScarecrowMacRecordingAudioInventory.scan(
            session: row.audioURL.deletingLastPathComponent(), libraryRoot: recordingsDirectory)
        guard let channel = inventory.channels.first(where: { $0.segments.contains(where: {
            $0.url.standardizedFileURL == row.audioURL.standardizedFileURL
        }) }),
              channel.segments.count == 1 else { throw ScarecrowMacShareExporterError.invalidSource }
        return try exportAudio(row, channelName: channel.name, inventory: inventory).urls[0]
    }

    public struct AudioExport: Identifiable, Equatable, Sendable {
        public let id: UUID
        public let recordingID: String
        public let channelName: String
        public let directory: URL
        public let urls: [URL]
        let identity: ScarecrowRecordingArchiveOperations.Identity
    }

    /// Copies the entire frozen selected channel, checking ownership between bounded reads.
    public func exportAudio(
        _ row: ScarecrowMacRecordingRow, channelName: String,
        inventory: ScarecrowMacRecordingAudioInventory? = nil,
        requestID: UUID = UUID(),
        didCopyChunk: @Sendable () throws -> Void = {}
    ) throws -> AudioExport {
        guard row.enabledActions.contains(.shareAudio), row.processingState == .complete else {
            throw ScarecrowMacShareExporterError.actionUnavailable
        }
        let inventory = inventory ?? row.audioInventory
        guard inventory.unavailableReason == nil,
              let channel = inventory.channels.first(where: { $0.name == channelName }),
              ["mic", "sys", "imported"].contains(channel.name), channel.unavailableReason == nil,
              !channel.segments.isEmpty, channel.duration != nil,
              channel.segments.map(\.number) == Array(1...channel.segments.count) else {
            throw ScarecrowMacShareExporterError.invalidSource
        }
        let session = recordingsDirectory.appendingPathComponent(row.canonicalDirectoryName, isDirectory: true) // layout-ok: catalog row's canonical directory under the library root
        let admission = try ScarecrowRecordingArchiveOperations.AudioRead(
            root: recordingsDirectory, session: session, inventory: inventory)
        try admission.validateInventory()
        let manager = FileManager.default
        try manager.createDirectory(at: exportDirectory, withIntermediateDirectories: true)
        guard ScarecrowMacRecordingAudioInventory.directory(exportDirectory) else {
            throw ScarecrowMacShareExporterError.invalidSource
        }
        // Never adopt an existing directory, even when a caller repeats a request ID.
        let owned = exportDirectory.appendingPathComponent(requestID.uuidString, isDirectory: true)
        guard mkdir(owned.path, S_IRWXU) == 0 else { throw ScarecrowMacShareExporterError.invalidSource }
        let ownedIdentity = try ScarecrowRecordingArchiveOperations.Identity(path: owned)
        var committed = false
        defer {
            if !committed,
               let current = try? ScarecrowRecordingArchiveOperations.Identity(path: owned),
               current.sameObject(as: ownedIdentity) { try? manager.removeItem(at: owned) }
        }
        let directoryDescriptor = open(owned.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
        guard directoryDescriptor >= 0 else { throw ScarecrowMacShareExporterError.invalidSource }
        defer { close(directoryDescriptor) }
        guard try ScarecrowRecordingArchiveOperations.Identity(directoryDescriptor: directoryDescriptor)
            .sameObject(as: ownedIdentity) else { throw ScarecrowMacShareExporterError.invalidSource }
        let stem = Self.sanitizedStem(row.displayTitle) ?? "Scarecrow-Recording"
        var urls: [URL] = []
        for segment in channel.segments {
            try admission.validate()
            guard segment.url.deletingLastPathComponent().standardizedFileURL == session.standardizedFileURL,
                  segment.isCurrent(), segment.byteCount > 0 else { throw ScarecrowMacShareExporterError.invalidSource }
            let ext = segment.url.pathExtension.lowercased()
            guard ["wav", "flac"].contains(ext) else { throw ScarecrowMacShareExporterError.invalidSource }
            let target = owned.appendingPathComponent("\(stem)-\(channel.name)-\(String(format: "%04d", segment.number)).\(ext)")
            try copy(segment, to: target, directoryDescriptor: directoryDescriptor, admission: admission, didCopyChunk: didCopyChunk)
            urls.append(target)
        }
        try admission.validateInventory()
        guard ScarecrowMacRecordingAudioInventory.directory(owned),
              try ScarecrowRecordingArchiveOperations.Identity(path: owned).sameObject(as: ownedIdentity) else {
            throw ScarecrowMacShareExporterError.invalidSource
        }
        try Task.checkCancellation()
        committed = true
        return AudioExport(id: requestID, recordingID: row.id, channelName: channel.name, directory: owned, urls: urls, identity: ownedIdentity)
    }

    /// Only an unpublished request's exact owned directory may be removed.
    public func discardUnpresented(_ result: AudioExport) {
        guard result.directory.deletingLastPathComponent().standardizedFileURL == exportDirectory.standardizedFileURL,
              result.directory.lastPathComponent == result.id.uuidString,
              ScarecrowMacRecordingAudioInventory.directory(exportDirectory),
              ScarecrowMacRecordingAudioInventory.directory(result.directory),
              let current = try? ScarecrowRecordingArchiveOperations.Identity(path: result.directory),
              current.sameObject(as: result.identity) else { return }
        try? FileManager.default.removeItem(at: result.directory)
    }

    private func copy(_ segment: ScarecrowRecordingAudioSegment, to target: URL, directoryDescriptor: Int32,
                      admission: ScarecrowRecordingArchiveOperations.AudioRead,
                      didCopyChunk: @Sendable () throws -> Void) throws {
        let descriptor = open(segment.url.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        guard descriptor >= 0 else { throw ScarecrowMacShareExporterError.invalidSource }
        let input = FileHandle(fileDescriptor: descriptor, closeOnDealloc: true)
        defer { try? input.close() }
        let identity = try ScarecrowRecordingArchiveOperations.Identity(descriptor: descriptor)
        guard identity == admission.segmentIdentities[segment.url],
              identity == (try ScarecrowRecordingArchiveOperations.Identity(path: segment.url)),
              identity.bytes == segment.byteCount, segment.isCurrent() else {
            throw ScarecrowMacShareExporterError.invalidSource
        }
        let outputDescriptor = openat(directoryDescriptor, target.lastPathComponent, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, S_IRUSR | S_IWUSR)
        guard outputDescriptor >= 0 else { throw ScarecrowMacShareExporterError.invalidSource }
        let output = FileHandle(fileDescriptor: outputDescriptor, closeOnDealloc: true)
        defer { try? output.close() }
        var count: Int64 = 0
        while let data = try input.read(upToCount: 1024 * 1024), !data.isEmpty {
            try admission.validate()
            guard identity == (try ScarecrowRecordingArchiveOperations.Identity(descriptor: descriptor)),
                  identity == (try ScarecrowRecordingArchiveOperations.Identity(path: segment.url)),
                  segment.isCurrent() else { throw ScarecrowMacShareExporterError.invalidSource }
            count += Int64(data.count)
            guard count <= segment.byteCount else { throw ScarecrowMacShareExporterError.invalidSource }
            try output.write(contentsOf: data)
            try didCopyChunk()
        }
        try admission.validate()
        guard count == segment.byteCount,
              identity == (try ScarecrowRecordingArchiveOperations.Identity(descriptor: descriptor)),
              identity == (try ScarecrowRecordingArchiveOperations.Identity(path: segment.url)),
              segment.isCurrent() else { throw ScarecrowMacShareExporterError.invalidSource }
        try output.synchronize()
    }

    public static func sanitizedStem(_ title: String?) -> String? {
        guard let title else { return nil }
        let allowed = CharacterSet.alphanumerics.union(CharacterSet(charactersIn: "-_"))
        var result = ""
        var pendingSeparator = false
        for scalar in title.unicodeScalars {
            if allowed.contains(scalar) {
                if pendingSeparator && !result.isEmpty { result.append("-") }
                result.unicodeScalars.append(scalar)
                pendingSeparator = false
            } else {
                pendingSeparator = true
            }
            if result.count >= 80 { break }
        }
        let trimmed = String(result.prefix(80)).trimmingCharacters(in: CharacterSet(charactersIn: "-_"))
        return trimmed.isEmpty ? nil : trimmed
    }
}
