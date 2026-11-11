import AppKit
import AVFAudio
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import ScarecrowShared

public struct ScarecrowMacArtifactLoader: Sendable {
    public static let defaultMaximumBytes = 4 * 1_024 * 1_024

    private let recordingsDirectory: URL
    private let maximumBytes: Int

    public init(
        recordingsDirectory: URL,
        maximumBytes: Int = ScarecrowMacArtifactLoader.defaultMaximumBytes
    ) {
        self.recordingsDirectory = recordingsDirectory.standardizedFileURL
        self.maximumBytes = max(1, maximumBytes)
    }

    public func load(
        _ artifact: ScarecrowMacRecordingRow.Artifact
    ) async throws -> ScarecrowMacArtifactDocument {
        let root = recordingsDirectory
        let limit = maximumBytes
        return try await Task.detached(priority: .userInitiated) {
            try Self.loadSynchronously(artifact, root: root, maximumBytes: limit)
        }.value
    }

    private static func loadSynchronously(
        _ artifact: ScarecrowMacRecordingRow.Artifact,
        root: URL,
        maximumBytes: Int
    ) throws -> ScarecrowMacArtifactDocument {
        guard artifact.kind == .transcript || artifact.kind == .summary else {
            throw ScarecrowMacArtifactLoadError.unsupported
        }
        let resolvedRoot = root.resolvingSymlinksInPath().standardizedFileURL
        let resolvedURL = artifact.url.resolvingSymlinksInPath().standardizedFileURL
        let rootPrefix = resolvedRoot.path + "/"
        guard resolvedURL.path.hasPrefix(rootPrefix),
              resolvedURL.lastPathComponent == artifact.kind.filename else {
            throw ScarecrowMacArtifactLoadError.outsideLibrary
        }
        let session = resolvedURL.deletingLastPathComponent()
        let lease = try ScarecrowRecordingArchiveOperations.beginRead(root: resolvedRoot, recordingID: session.lastPathComponent)
        defer { lease.close() }
        if artifact.kind == .transcript {
            var info = stat()
            let sidecarURL = try ScarecrowSessionLayout.url(.recordingDocument, in: session)
            if lstat(sidecarURL.path, &info) == 0 {
                throw ScarecrowMacArtifactLoadError.unreadable
            }
        }
        let values: URLResourceValues
        do {
            values = try resolvedURL.resourceValues(forKeys: [.isRegularFileKey, .fileSizeKey])
        } catch {
            throw ScarecrowMacArtifactLoadError.invalidFile
        }
        guard values.isRegularFile == true else {
            throw ScarecrowMacArtifactLoadError.invalidFile
        }
        guard let fileSize = values.fileSize else {
            throw ScarecrowMacArtifactLoadError.invalidFile
        }
        guard fileSize <= maximumBytes else {
            throw ScarecrowMacArtifactLoadError.tooLarge(maximumBytes: maximumBytes)
        }
        let data: Data
        do {
            let handle = try FileHandle(forReadingFrom: resolvedURL)
            defer { try? handle.close() }
            data = try handle.read(upToCount: maximumBytes + 1) ?? Data()
            try lease.validate()
        } catch {
            throw ScarecrowMacArtifactLoadError.invalidFile
        }
        guard data.count <= maximumBytes else {
            throw ScarecrowMacArtifactLoadError.tooLarge(maximumBytes: maximumBytes)
        }
        switch artifact.kind {
        case .summary:
            guard let text = String(data: data, encoding: .utf8) else {
                throw ScarecrowMacArtifactLoadError.unreadable
            }
            return .init(kind: .summary, title: "Summary", text: text)
        case .transcript:
            return .init(
                kind: .transcript,
                title: "Transcript",
                text: try normalizedTranscript(data))
        case .html, .pdf:
            throw ScarecrowMacArtifactLoadError.unsupported
        }
    }

    private static func normalizedTranscript(_ data: Data) throws -> String {
        guard let raw = String(data: data, encoding: .utf8) else {
            throw ScarecrowMacArtifactLoadError.unreadable
        }
        var lines: [String] = []
        for (offset, rawLine) in raw.split(separator: "\n", omittingEmptySubsequences: false).enumerated() {
            let line = rawLine.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !line.isEmpty else { continue }
            guard let lineData = line.data(using: .utf8),
                  let event = try? JSONSerialization.jsonObject(with: lineData) as? [String: Any] else {
                throw ScarecrowMacArtifactLoadError.malformedTranscript(line: offset + 1)
            }
            let source = event["source"] as? String
            let lane = ScarecrowTranscriptLane(source: source)
            if let text = (event["text"] as? String)?.trimmingCharacters(
                in: .whitespacesAndNewlines), !text.isEmpty {
                lines.append("[\(lane.label)] \(text)")
            } else if let type = event["type"] as? String {
                let label = type.replacingOccurrences(of: "_", with: " ").capitalized
                lines.append("[EVENT] \(label)")
            }
        }
        return lines.isEmpty ? "No transcript entries." : lines.joined(separator: "\n\n")
    }
}

public struct ScarecrowMacRecordingResolvedState: Equatable, Sendable {
    public let location: ScarecrowMacRecordingRow.Location
    public let transferBadge: ScarecrowMacRecordingRow.TransferBadge?
    public let enabledActions: Set<ScarecrowMacRecordingRow.Action>
}

public struct ScarecrowMacLibrarySummary: Equatable, Sendable {
    public let recordingCount: Int
    public let totalLocalBytes: Int64
    public let unknownSizeCount: Int
    public let recordingsDirectory: URL

    public init(rows: [ScarecrowMacRecordingRow], recordingsDirectory: URL) {
        recordingCount = rows.count
        totalLocalBytes = rows.reduce(into: Int64(0)) { total, row in
            guard let bytes = row.byteCount, bytes > 0, total <= Int64.max - bytes else { return }
            total += bytes
        }
        unknownSizeCount = rows.reduce(into: 0) { count, row in
            if (row.byteCount ?? 0) <= 0 { count += 1 }
        }
        self.recordingsDirectory = recordingsDirectory.standardizedFileURL
    }
}

public enum ScarecrowMacRecordingResolver {
    public static func resolve(
        hasValidatedMacAsset: Bool,
        hasVerifiedIPhoneAsset: Bool,
        isComplete: Bool,
        isQuarantined: Bool,
        transferBadge: ScarecrowMacRecordingRow.TransferBadge?
    ) -> ScarecrowMacRecordingResolvedState {
        let location: ScarecrowMacRecordingRow.Location = hasVerifiedIPhoneAsset ? .both : .mac
        let enabledActions: Set<ScarecrowMacRecordingRow.Action> =
            hasValidatedMacAsset && isComplete && !isQuarantined
            ? Set(ScarecrowMacRecordingRow.Action.allCases)
            : []
        return .init(location: location, transferBadge: transferBadge, enabledActions: enabledActions)
    }
}

public struct ScarecrowAutonameReceipt: Codable, Equatable, Sendable {
    public let intentID: String
    public let revision: Int
    public let previousTitle: String?
    public let previousOrigin: String?
    public let sourceDigest: String
    public let projectionDigest: String
    public let sourceFingerprint: String
}

public struct ScarecrowMacRecordingMetadata: Codable, Equatable, Sendable {
    public var displayTitle: String?
    public var details: String?
    public var revision: Int
    public var titleOrigin: String?
    public var titleReceipt: ScarecrowAutonameReceipt?
    enum CodingKeys: String, CodingKey { case displayTitle, details, revision, titleOrigin, titleReceipt }
    public init(displayTitle: String? = nil, details: String? = nil) {
        self.displayTitle = Self.normalized(displayTitle); self.details = Self.normalized(details)
        revision = 0; titleOrigin = self.displayTitle == nil ? nil : "manual"
    }
    public init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        self.init(displayTitle: try values.decodeIfPresent(String.self, forKey: .displayTitle),
                  details: try values.decodeIfPresent(String.self, forKey: .details))
        revision = try values.decodeIfPresent(Int.self, forKey: .revision) ?? 0
        let origin = try values.decodeIfPresent(String.self, forKey: .titleOrigin)
        titleOrigin = origin.map { ["manual", "generated"].contains($0) } == true ? origin : (displayTitle == nil ? nil : "manual")
        titleReceipt = try values.decodeIfPresent(ScarecrowAutonameReceipt.self, forKey: .titleReceipt)
        guard revision >= 0 else { throw CocoaError(.fileReadCorruptFile) }
    }
    private static func normalized(_ value: String?) -> String? {
        guard let value else { return nil }
        let trimmed = value.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? nil : String(trimmed.prefix(2_000))
    }
}

/// One library-root file lock serializes every manual, generated and Undo metadata write.
public struct ScarecrowMacRecordingMetadataStore: Sendable {
    public static let sidecarName = ".recording-library-metadata.json"
    public let recordingsDirectory: URL
    public struct TitleGuard: Equatable, Sendable {
        public let rootIdentity: String
        public let sourceFingerprint: String
        public let sourceDigest: String
        public let entry: ScarecrowMacRecordingMetadata?
    }
    public init(recordingsDirectory: URL) { self.recordingsDirectory = recordingsDirectory.standardizedFileURL }
    private func identity() throws -> String {
        var value = stat()
        guard lstat(recordingsDirectory.path, &value) == 0, value.st_mode & S_IFMT == S_IFDIR else { throw CocoaError(.fileReadInvalidFileName) }
        return "\(recordingsDirectory.path)|\(value.st_dev)|\(value.st_ino)"
    }
    public func load() throws -> [String: ScarecrowMacRecordingMetadata] {
        let url = recordingsDirectory.appendingPathComponent(Self.sidecarName) // layout-ok: library-root sidecar, not per-recording state
        var info = stat()
        if lstat(url.path, &info) != 0 {
            if errno == ENOENT { return [:] }
            throw CocoaError(.fileReadUnknown)
        }
        guard info.st_mode & S_IFMT == S_IFREG, info.st_size <= 4 * 1_024 * 1_024 else { throw CocoaError(.fileReadCorruptFile) }
        let fd = open(url.path, O_RDONLY | O_NOFOLLOW)
        guard fd >= 0 else { throw CocoaError(.fileReadNoPermission) }
        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        defer { try? handle.close() }
        let data = try handle.read(upToCount: 4 * 1_024 * 1_024 + 1) ?? Data()
        guard data.count <= 4 * 1_024 * 1_024 else { throw CocoaError(.fileReadCorruptFile) }
        return try JSONDecoder().decode([String: ScarecrowMacRecordingMetadata].self, from: data)
    }
    private func withLock<T>(lease: ScarecrowRecordingArchiveOperations.ReadLease? = nil,
                             _ operation: (Int32) throws -> T) throws -> T {
        if let lease { return try lease.withCurrent { try withLock(operation) } }
        try FileManager.default.createDirectory(at: recordingsDirectory, withIntermediateDirectories: true)
        let expected = try identity()
        let directory = open(recordingsDirectory.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
        guard directory >= 0 else { throw CocoaError(.fileWriteNoPermission) }
        defer { close(directory) }
        var rootInfo = stat()
        guard fstat(directory, &rootInfo) == 0,
              "\(recordingsDirectory.path)|\(rootInfo.st_dev)|\(rootInfo.st_ino)" == expected else { throw CocoaError(.fileWriteInvalidFileName) }
        let lock = openat(directory, ".recording-library-metadata.lock", O_CREAT | O_RDWR | O_NOFOLLOW | O_NONBLOCK, 0o600)
        guard lock >= 0 else { throw CocoaError(.fileWriteNoPermission) }
        defer { close(lock) }
        var info = stat()
        guard fstat(lock, &info) == 0, info.st_mode & S_IFMT == S_IFREG, flock(lock, LOCK_EX) == 0 else { throw CocoaError(.fileWriteNoPermission) }
        defer { flock(lock, LOCK_UN) }
        guard try identity() == expected else { throw CocoaError(.fileWriteInvalidFileName) }
        return try operation(directory)
    }
    private func write(_ records: [String: ScarecrowMacRecordingMetadata], directory: Int32, cancellable: Bool = false) throws {
        var descriptorInfo = stat(); var pathInfo = stat()
        guard fstat(directory, &descriptorInfo) == 0, lstat(recordingsDirectory.path, &pathInfo) == 0,
              descriptorInfo.st_dev == pathInfo.st_dev, descriptorInfo.st_ino == pathInfo.st_ino else { throw CocoaError(.fileWriteInvalidFileName) }
        let encoder = JSONEncoder(); encoder.outputFormatting = [.sortedKeys]
        let data = try encoder.encode(records)
        guard data.count <= 4 * 1_024 * 1_024 else { throw CocoaError(.fileWriteOutOfSpace) }
        let temporary = ".recording-metadata-\(UUID().uuidString).tmp"
        let fd = openat(directory, temporary, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, 0o600)
        guard fd >= 0 else { throw CocoaError(.fileWriteNoPermission) }
        defer { close(fd); unlinkat(directory, temporary, 0) }
        try data.withUnsafeBytes { bytes in
            var position = 0
            while position < bytes.count {
                let count = Darwin.write(fd, bytes.baseAddress!.advanced(by: position), bytes.count - position)
                guard count > 0 else { throw CocoaError(.fileWriteUnknown) }; position += count
            }
        }
        guard fsync(fd) == 0 else { throw CocoaError(.fileWriteUnknown) }
        if cancellable { try Task.checkCancellation() }
        guard renameat(directory, temporary, directory, Self.sidecarName) == 0,
              fsync(directory) == 0 else { throw CocoaError(.fileWriteUnknown) }
    }
    private func address(_ sessionID: String) throws -> URL {
        guard ScarecrowMacSessionIDValidator.isValidSessionID(sessionID) else { throw ScarecrowMacError.invalidSessionID }
        let url = recordingsDirectory.appendingPathComponent(sessionID) // layout-ok: validated session id joined to the library root
        var info = stat()
        guard lstat(url.path, &info) == 0, info.st_mode & S_IFMT == S_IFDIR else { throw CocoaError(.fileReadInvalidFileName) }
        return url
    }
    private func digest(_ url: URL, required: Bool = false) throws -> String {
        let fd = open(url.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        if fd < 0, errno == ENOENT, !required { return "absent" }
        guard fd >= 0 else { throw CocoaError(.fileReadNoPermission) }
        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        defer { try? handle.close() }
        var info = stat()
        guard fstat(fd, &info) == 0, info.st_mode & S_IFMT == S_IFREG, info.st_size <= 128 * 1024 * 1024 else { throw CocoaError(.fileReadCorruptFile) }
        var hash = SHA256(); var count = 0
        while let data = try handle.read(upToCount: min(256 * 1024, 128 * 1024 * 1024 - count + 1)), !data.isEmpty {
            count += data.count
            guard count <= 128 * 1024 * 1024 else { throw CocoaError(.fileReadTooLarge) }
            hash.update(data: data)
        }
        var after = stat(); var pathInfo = stat()
        guard fstat(fd, &after) == 0, lstat(url.path, &pathInfo) == 0,
              info.st_dev == after.st_dev, info.st_ino == after.st_ino,
              info.st_size == after.st_size, Int64(count) == info.st_size,
              info.st_mtimespec.tv_sec == after.st_mtimespec.tv_sec, info.st_mtimespec.tv_nsec == after.st_mtimespec.tv_nsec,
              info.st_ctimespec.tv_sec == after.st_ctimespec.tv_sec, info.st_ctimespec.tv_nsec == after.st_ctimespec.tv_nsec,
              pathInfo.st_dev == info.st_dev, pathInfo.st_ino == info.st_ino else { throw CocoaError(.fileReadCorruptFile) }
        return hash.finalize().map { String(format: "%02x", $0) }.joined()
    }
    private func source(_ sessionID: String) throws -> (String, String) {
        let session = try address(sessionID)
        let transcript = try digest(session.appendingPathComponent("transcript.jsonl"), required: true)
        let document = try digest(ScarecrowSessionLayout.url(.recordingDocument, in: session))
        let draft = try digest(ScarecrowSessionLayout.url(.recordingHumanDraft, in: session))
        let summary = try digest(session.appendingPathComponent("summary.md"))
        let speakerOps = try digest(ScarecrowSessionLayout.url(.speakerOps, in: session))
        return (transcript, [transcript, document, draft, summary, speakerOps].joined(separator: ":"))
    }
    public func captureTitleGuard(sessionID: String) throws -> TitleGuard {
        let lease = try ScarecrowRecordingArchiveOperations.beginRead(root: recordingsDirectory, recordingID: sessionID)
        defer { lease.close() }
        try lease.validate()
        return try withLock { _ in
            let current = try source(sessionID)
            return .init(rootIdentity: try identity(), sourceFingerprint: current.1, sourceDigest: current.0, entry: try load()[sessionID])
        }
    }
    public func update(sessionID: String, displayTitle: String?, details: String?, manualTitle: Bool = true, preserveDetails: Bool = false) throws {
        let lease = try ScarecrowRecordingArchiveOperations.beginRead(root: recordingsDirectory, recordingID: sessionID)
        defer { lease.close() }
        try lease.validate()
        guard ScarecrowMacSessionIDValidator.isValidSessionID(sessionID) else { throw ScarecrowMacError.invalidSessionID }
        try withLock(lease: lease) { directory in
            var records = try load()
            var entry = records[sessionID] ?? .init()
            if manualTitle { entry.displayTitle = ScarecrowMacRecordingMetadata(displayTitle: displayTitle).displayTitle; entry.titleOrigin = "manual" }
            if !preserveDetails { entry.details = ScarecrowMacRecordingMetadata(details: details).details }
            entry.revision += 1; records[sessionID] = entry
            try lease.validate()
            try write(records, directory: directory)
        }
    }
    @discardableResult
    public func applyGenerated(sessionID: String, title: String, intentID: String, projectionDigest: String, guard expected: TitleGuard) throws -> ScarecrowAutonameReceipt {
        let lease = try ScarecrowRecordingArchiveOperations.beginRead(root: recordingsDirectory, recordingID: sessionID)
        defer { lease.close() }
        try lease.validate()
        return try withLock(lease: lease) { directory in
            var records = try load()
            let current = try source(sessionID)
            guard try identity() == expected.rootIdentity, current.0 == expected.sourceDigest,
                  current.1 == expected.sourceFingerprint, records[sessionID] == expected.entry,
                  records[sessionID]?.titleOrigin != "manual", UUID(uuidString: intentID) != nil,
                  title.count <= 160, title.unicodeScalars.allSatisfy({ ![.control, .format, .lineSeparator, .paragraphSeparator].contains($0.properties.generalCategory) }) else { throw CocoaError(.fileWriteFileExists) }
            try Task.checkCancellation()
            var entry = records[sessionID] ?? .init()
            let receipt = ScarecrowAutonameReceipt(intentID: intentID, revision: entry.revision + 1,
                previousTitle: entry.displayTitle, previousOrigin: entry.titleOrigin, sourceDigest: expected.sourceDigest,
                projectionDigest: projectionDigest, sourceFingerprint: expected.sourceFingerprint)
            entry.displayTitle = title; entry.titleOrigin = "generated"; entry.revision += 1; entry.titleReceipt = receipt
            try lease.validate()
            records[sessionID] = entry; try write(records, directory: directory, cancellable: true)
            return receipt
        }
    }
    public func undoGenerated(sessionID: String, intentID: String) throws {
        let lease = try ScarecrowRecordingArchiveOperations.beginRead(root: recordingsDirectory, recordingID: sessionID)
        defer { lease.close() }
        try lease.validate()
        try withLock(lease: lease) { directory in
            var records = try load()
            guard var entry = records[sessionID], let receipt = entry.titleReceipt,
                  receipt.intentID == intentID, entry.titleOrigin == "generated", entry.revision == receipt.revision else { throw CocoaError(.fileWriteFileExists) }
            entry.displayTitle = receipt.previousTitle; entry.titleOrigin = receipt.previousOrigin
            entry.revision += 1; entry.titleReceipt = nil; records[sessionID] = entry
            try lease.validate()
            try write(records, directory: directory)
        }
    }
    public func titleProposal(sessionID: String, intentID: String, path: String, intentDigest: String,
                              sourceDigest: String, projectionDigest: String, revision: Int, date: String) throws -> String {
        let lease = try ScarecrowRecordingArchiveOperations.beginRead(root: recordingsDirectory, recordingID: sessionID)
        defer { lease.close() }
        try lease.validate()
        guard UUID(uuidString: intentID) != nil else { throw CocoaError(.fileReadInvalidFileName) }
        let session = try address(sessionID)
        let namespace = try ScarecrowSessionLayout.url(.archiveJobs, in: session)
        let directory = namespace.appendingPathComponent(intentID)
        for url in [namespace, directory] {
            var info = stat()
            guard lstat(url.path, &info) == 0, info.st_mode & S_IFMT == S_IFDIR else { throw CocoaError(.fileReadInvalidFileName) }
        }
        let expected = directory.appendingPathComponent("result.json")
        guard URL(fileURLWithPath: path).standardizedFileURL == expected.standardizedFileURL else { throw CocoaError(.fileReadInvalidFileName) }
        let fd = open(expected.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        guard fd >= 0 else { throw CocoaError(.fileReadNoPermission) }
        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true); defer { try? handle.close() }
        var info = stat()
        guard fstat(fd, &info) == 0, info.st_mode & S_IFMT == S_IFREG, info.st_size <= 4096,
              let data = try handle.read(upToCount: 4097), data.count <= 4096,
              let result = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              result["kind"] as? String == "title", result["intent_digest"] as? String == intentDigest,
              result["source_digest"] as? String == sourceDigest, result["projection_digest"] as? String == projectionDigest,
              recordingWireInteger(result["source_revision"]) == revision,
              let proposal = result["title"] as? [String: Any], recordingWireInteger(proposal["schema_version"]) == 1,
              proposal["date"] as? String == date, let title = proposal["title"] as? String,
              (3...5).contains(title.split(whereSeparator: \.isWhitespace).count), title.count <= 120,
              title.unicodeScalars.allSatisfy({ ![.control, .format, .lineSeparator, .paragraphSeparator].contains($0.properties.generalCategory) }),
              let display = proposal["display_title"] as? String, display == date + " " + title else { throw CocoaError(.fileReadCorruptFile) }
        return display
    }
}
