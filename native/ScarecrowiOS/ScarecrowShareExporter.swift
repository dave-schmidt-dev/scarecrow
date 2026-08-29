import Foundation

public actor ScarecrowShareExporter {
    public let exportDirectory: URL

    public init(exportDirectory: URL = FileManager.default.temporaryDirectory
        .appendingPathComponent("ScarecrowShare", isDirectory: true)) {
        self.exportDirectory = exportDirectory
    }

    /// Creates a metadata-free temporary copy for the system share sheet.
    /// The library asset and all transfer/presence state remain untouched.
    public func export(record: ScarecrowRecordingLibraryRecord, sourceURL: URL) throws -> URL {
        let resolved = ScarecrowRecordingResolver.resolve(record)
        guard resolved.enabledActions.contains(.shareAudio) else {
            throw ScarecrowRecordingLibraryError.assetUnavailable(record.sessionID)
        }
        try FileManager.default.createDirectory(at: exportDirectory, withIntermediateDirectories: true)
        let safeStem = Self.sanitizedStem(record.displayTitle) ?? "Scarecrow Recording"
        let destination = exportDirectory.appendingPathComponent("\(safeStem)-\(UUID().uuidString).wav")
        // Rewriting only the bytes avoids carrying filesystem metadata or an
        // original filename into the share payload.
        try Data(contentsOf: sourceURL, options: .mappedIfSafe).write(to: destination, options: .atomic)
        return destination
    }

    private static func sanitizedStem(_ title: String?) -> String? {
        guard let title else { return nil }
        let cleaned = title.unicodeScalars.map { scalar -> Character in
            CharacterSet.alphanumerics.contains(scalar) || scalar == " " || scalar == "-" || scalar == "_"
                ? Character(String(scalar)) : "-"
        }
        let collapsed = String(cleaned)
            .split(whereSeparator: { $0 == " " || $0 == "-" })
            .prefix(8)
            .joined(separator: "-")
        return collapsed.isEmpty ? nil : String(collapsed.prefix(80))
    }
}
