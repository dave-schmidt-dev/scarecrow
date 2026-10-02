import AppKit
import AVFAudio
import CloudKit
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
        if artifact.kind == .transcript {
            let session = resolvedURL.deletingLastPathComponent()
            for name in ["recording_document.json", "corrections.json"] {
                var info = stat()
                if lstat(session.appendingPathComponent(name).path, &info) == 0 {
                    throw ScarecrowMacArtifactLoadError.unreadable
                }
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

public struct ScarecrowMacRecordingMetadata: Codable, Equatable, Sendable {
    public var displayTitle: String?
    public var details: String?

    public init(displayTitle: String? = nil, details: String? = nil) {
        self.displayTitle = Self.normalized(displayTitle)
        self.details = Self.normalized(details)
    }

    private static func normalized(_ value: String?) -> String? {
        guard let value else { return nil }
        let trimmed = value.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? nil : String(trimmed.prefix(2_000))
    }
}

/// Mutable user metadata keyed by immutable recording session identity.
/// This root sidecar is deliberately outside canonical recording directories.
public struct ScarecrowMacRecordingMetadataStore: Sendable {
    public static let sidecarName = ".recording-library-metadata.json"
    public let recordingsDirectory: URL

    public init(recordingsDirectory: URL) { self.recordingsDirectory = recordingsDirectory }

    public func load() throws -> [String: ScarecrowMacRecordingMetadata] {
        let url = recordingsDirectory.appendingPathComponent(Self.sidecarName)
        guard Self.isRegularFile(url) else { return [:] }
        let data = try Data(contentsOf: url, options: .mappedIfSafe)
        guard data.count <= 4 * 1_024 * 1_024 else {
            throw ScarecrowCloudError.invalidRecord("recording metadata sidecar is too large")
        }
        return try JSONDecoder().decode([String: ScarecrowMacRecordingMetadata].self, from: data)
    }

    public func update(sessionID: String, displayTitle: String?, details: String?) throws {
        guard ScarecrowMacCoordinator.isValidSessionID(sessionID) else {
            throw ScarecrowMacError.invalidSessionID
        }
        try FileManager.default.createDirectory(at: recordingsDirectory, withIntermediateDirectories: true)
        var records = try load()
        let metadata = ScarecrowMacRecordingMetadata(displayTitle: displayTitle, details: details)
        if metadata.displayTitle == nil && metadata.details == nil {
            records.removeValue(forKey: sessionID)
        } else {
            records[sessionID] = metadata
        }
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys]
        let data = try encoder.encode(records)
        let target = recordingsDirectory.appendingPathComponent(Self.sidecarName)
        let temporary = recordingsDirectory.appendingPathComponent(".recording-metadata-\(UUID().uuidString).tmp")
        try data.write(to: temporary, options: .withoutOverwriting)
        let descriptor = open(temporary.path, O_RDONLY)
        guard descriptor >= 0 else { throw ScarecrowMacError.stagingFailed("could not open recording metadata") }
        defer { close(descriptor) }
        guard fsync(descriptor) == 0 else { throw ScarecrowMacError.stagingFailed("could not sync recording metadata") }
        if FileManager.default.fileExists(atPath: target.path) {
            _ = try FileManager.default.replaceItemAt(target, withItemAt: temporary)
        } else {
            try FileManager.default.moveItem(at: temporary, to: target)
        }
        let directoryDescriptor = open(recordingsDirectory.path, O_RDONLY)
        guard directoryDescriptor >= 0 else { throw ScarecrowMacError.stagingFailed("could not open recordings directory") }
        defer { close(directoryDescriptor) }
        guard fsync(directoryDescriptor) == 0 else { throw ScarecrowMacError.stagingFailed("could not sync recordings directory") }
    }

    private static func isRegularFile(_ url: URL) -> Bool {
        var info = stat()
        return lstat(url.path, &info) == 0 && (info.st_mode & S_IFMT) == S_IFREG
    }
}
