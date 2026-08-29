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
        exportDirectory: URL = FileManager.default.temporaryDirectory
            .appendingPathComponent("ScarecrowShare", isDirectory: true)
    ) {
        self.recordingsDirectory = recordingsDirectory
        self.exportDirectory = exportDirectory
    }

    /// Creates a path-safe, metadata-free temporary copy without mutating the library.
    public func export(_ row: ScarecrowMacRecordingRow) throws -> URL {
        guard row.enabledActions.contains(.shareAudio) else {
            throw ScarecrowMacShareExporterError.actionUnavailable
        }
        let root = recordingsDirectory.resolvingSymlinksInPath().standardizedFileURL
        let source = row.audioURL.resolvingSymlinksInPath().standardizedFileURL
        let rootPrefix = root.path.hasSuffix("/") ? root.path : root.path + "/"
        guard source.path.hasPrefix(rootPrefix) else {
            throw ScarecrowMacShareExporterError.sourceOutsideRecordings
        }
        var info = stat()
        guard lstat(row.audioURL.path, &info) == 0, (info.st_mode & S_IFMT) == S_IFREG else {
            throw ScarecrowMacShareExporterError.invalidSource
        }

        let data = try Data(contentsOf: source, options: .mappedIfSafe)
        guard !data.isEmpty else { throw ScarecrowMacShareExporterError.invalidSource }
        try FileManager.default.createDirectory(at: exportDirectory, withIntermediateDirectories: true)
        let stem = Self.sanitizedStem(row.displayTitle) ?? "Scarecrow-Recording"
        let fileExtension = source.pathExtension.lowercased() == "flac" ? "flac" : "wav"
        let destination = exportDirectory.appendingPathComponent("\(stem)-\(UUID().uuidString).\(fileExtension)")
        try data.write(to: destination, options: .withoutOverwriting)
        return destination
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
