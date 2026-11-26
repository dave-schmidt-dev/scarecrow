import Darwin
import Foundation
import CryptoKit

/// Durable native evidence supplements the backend root intent; missing bookmarks never prove deletion.
public struct ScarecrowTrashRecoveryRecord: Codable, Equatable, Sendable, Identifiable {
    public enum State: String, Codable, Sendable {
        case prepared, moving, trashed, failed, cancelled, unknown, restoring, restored, confirmedRemoved
    }
    public let schema = 1
    public let id: String
    public let recordingID: String
    public let address: String
    public let sourceDigest: String
    public let phoneImportReceiptSHA256: String?
    public let actionToken: String
    public let movementTicket: String
    public var restoreTicket: String? = nil
    public let resourceIdentity: String
    public let bookmark: Data
    public let originalURL: URL
    public var resultURL: URL?
    public var state: State
    public var needsRecovery: Bool { [.prepared, .moving, .unknown, .restoring].contains(state) }
    private enum CodingKeys: String, CodingKey {
        case schema, id = "intent_id", recordingID = "recording_id", sourceDigest = "source_digest"
        case address, phoneImportReceiptSHA256 = "phone_import_receipt_sha256"
        case actionToken = "action_token", movementTicket = "movement_ticket", restoreTicket = "restore_ticket"
        case resourceIdentity = "resource_identity", bookmark, originalURL = "original_url", resultURL = "result_url", state
    }
}

public struct ScarecrowTrashRecoveryLocator: Sendable {
    public let root: URL
    public init(root: URL) { self.root = root.standardizedFileURL }
    private var journal: URL { root.appendingPathComponent(".native-trash-local", isDirectory: true) }

    public static func resourceIdentity(_ url: URL) throws -> String {
        guard ScarecrowMacRecordingAudioInventory.directory(url) else { throw ScarecrowRecordingArchiveOperations.AdmissionError.invalidAddress }
        let value = try ScarecrowRecordingArchiveOperations.Identity(path: url)
        return "\(value.device):\(value.inode)"
    }
    public static func bookmark(_ url: URL) throws -> Data {
        let data = try url.bookmarkData(options: [.minimalBookmark], includingResourceValuesForKeys: [.fileResourceIdentifierKey], relativeTo: nil)
        guard data.count <= 24 * 1024 else { throw CocoaError(.fileWriteOutOfSpace) }
        return data
    }
    /// Exact peer manifest: compact sorted-key ASCII JSON, all regular files sorted by relative POSIX path.
    ///
    /// A recording whose state directory is mid-migration has no trustworthy
    /// manifest, so the scan refuses instead of hashing a moving layout.
    public static func sourceIdentity(
        _ directory: URL,
        phoneImportReceiptSHA256: String? = nil
    ) throws -> (digest: String, resourceIdentity: String) {
        _ = try ScarecrowSessionLayout.stateDirectory(for: directory)
        let resource = try resourceIdentity(directory)
        let started = ProcessInfo.processInfo.systemUptime
        var total: Int64 = 0; var entries = 0
        var stamps: [URL: ScarecrowRecordingArchiveOperations.Identity] = [:]
        var manifest: [[String: Any]] = []
        func check() throws {
            guard ProcessInfo.processInfo.systemUptime - started <= 15, total <= 16 * 1024 * 1024 * 1024,
                  entries <= 8192, manifest.count <= 4096 else { throw CocoaError(.fileReadTooLarge) }
        }
        func visit(_ folder: URL, relative: String, depth: Int) throws {
            try check()
            guard depth <= 8, ScarecrowMacRecordingAudioInventory.directory(folder) else { throw CocoaError(.fileReadCorruptFile) }
            stamps[folder] = try ScarecrowRecordingArchiveOperations.Identity(path: folder)
            for path in try FileManager.default.contentsOfDirectory(at: folder, includingPropertiesForKeys: nil) {
                entries += 1; try check()
                let name = relative.isEmpty ? path.lastPathComponent : relative + "/" + path.lastPathComponent
                if ScarecrowMacRecordingAudioInventory.directory(path) { try visit(path, relative: name, depth: depth + 1); continue }
                guard ScarecrowMacRecordingAudioInventory.regular(path) else { throw CocoaError(.fileReadCorruptFile) }
                // Excluded names compare relative to the recording and match the
                // Python peer exactly: only the document lock has a hidden form.
                let lock = ScarecrowSessionLayout.StateFile.recordingDocumentLock.rawValue
                if [".scarecrow-trash-action.json", lock, ScarecrowSessionLayout.stateDirectoryName + "/" + lock,
                     ".active.claim.lock"].contains(name) { continue }
                let fd = open(path.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
                guard fd >= 0 else { throw CocoaError(.fileReadNoPermission) }
                let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
                defer { try? handle.close() }
                let stamp = try ScarecrowRecordingArchiveOperations.Identity(descriptor: fd)
                var hash = SHA256(); var bytes: Int64 = 0
                while let chunk = try handle.read(upToCount: 1024 * 1024), !chunk.isEmpty {
                    bytes += Int64(chunk.count); total += Int64(chunk.count); try check(); hash.update(data: chunk)
                }
                guard stamp.bytes == bytes, stamp == (try ScarecrowRecordingArchiveOperations.Identity(descriptor: fd)),
                      stamp == (try ScarecrowRecordingArchiveOperations.Identity(path: path)) else { throw CocoaError(.fileReadCorruptFile) }
                stamps[path] = stamp
                manifest.append(["path": name, "size": bytes, "sha256": hash.finalize().map { String(format: "%02x", $0) }.joined()])
                try check()
            }
        }
        try visit(directory, relative: "", depth: 0)
        if !manifest.contains(where: { $0["path"] as? String == "transcript.jsonl" }) {
            guard let phoneImportReceiptSHA256,
                  ScarecrowRecordingExportSelection.hex(phoneImportReceiptSHA256),
                  manifest.contains(where: {
                      $0["path"] as? String == "phone_import.json"
                          && $0["sha256"] as? String == phoneImportReceiptSHA256
                  }) else {
                throw CocoaError(.fileReadCorruptFile)
            }
        }
        for (path, stamp) in stamps {
            guard try ScarecrowRecordingArchiveOperations.Identity(path: path) == stamp else { throw CocoaError(.fileReadCorruptFile) }
        }
        manifest.sort {
            ($0["path"] as? String ?? "").unicodeScalars.map(\.value)
                .lexicographicallyPrecedes(($1["path"] as? String ?? "").unicodeScalars.map(\.value))
        }
        let data = try JSONSerialization.data(withJSONObject: manifest, options: [.sortedKeys, .withoutEscapingSlashes])
        guard let json = String(data: data, encoding: .utf8) else { throw CocoaError(.fileReadCorruptFile) }
        var ascii = ""
        for unit in json.utf16 {
            if unit > 127 { ascii += String(format: "\\u%04x", unit) }
            else if let scalar = UnicodeScalar(unit) { ascii.unicodeScalars.append(scalar) }
        }
        let digest = SHA256.hash(data: Data(ascii.utf8)).map { String(format: "%02x", $0) }.joined()
        return (digest, resource)
    }

    static func token(_ value: String) -> Bool {
        value.utf8.count == 32 && value.utf8.allSatisfy { (48...57).contains($0) || (97...102).contains($0) }
    }
    private func path(_ id: String) throws -> URL {
        guard UUID(uuidString: id) != nil else { throw CocoaError(.fileReadInvalidFileName) }
        return journal.appendingPathComponent(id.lowercased() + ".json")
    }

    /// The acknowledged destination is written atomically and fsynced before a backend result command.
    public func persist(_ record: ScarecrowTrashRecoveryRecord) throws {
        guard ScarecrowMacRecordingAudioInventory.directory(root),
              record.originalURL.standardizedFileURL == root.appendingPathComponent(record.address, isDirectory: true).standardizedFileURL,
              ScarecrowRecordingExportSelection.component(record.address),
              ScarecrowRecordingExportSelection.hex(record.sourceDigest),
              Self.token(record.actionToken), record.bookmark.count <= 24 * 1024 else {
            throw CocoaError(.fileWriteInvalidFileName)
        }
        guard mkdir(journal.path, S_IRWXU) == 0 || errno == EEXIST else { throw CocoaError(.fileWriteNoPermission) }
        guard ScarecrowMacRecordingAudioInventory.directory(journal) else { throw CocoaError(.fileWriteInvalidFileName) }
        let target = try path(record.id)
        let data = try JSONEncoder().encode(record)
        guard data.count <= 128 * 1024 else { throw CocoaError(.fileWriteOutOfSpace) }
        let temporary = journal.appendingPathComponent(".pending-\(UUID().uuidString)")
        let fd = open(temporary.path, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, S_IRUSR | S_IWUSR)
        guard fd >= 0 else { throw CocoaError(.fileWriteNoPermission) }
        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        defer { try? handle.close(); try? FileManager.default.removeItem(at: temporary) }
        try handle.write(contentsOf: data); try handle.synchronize()
        guard rename(temporary.path, target.path) == 0 else { throw CocoaError(.fileWriteUnknown) }
        let directory = open(journal.path, O_RDONLY | O_DIRECTORY | O_NOFOLLOW)
        guard directory >= 0 else { throw CocoaError(.fileWriteUnknown) }
        defer { close(directory) }
        guard fsync(directory) == 0 else { throw CocoaError(.fileWriteUnknown) }
    }

    public func records() throws -> [ScarecrowTrashRecoveryRecord] {
        guard FileManager.default.fileExists(atPath: journal.path) else { return [] }
        guard ScarecrowMacRecordingAudioInventory.directory(journal) else { throw CocoaError(.fileReadCorruptFile) }
        let files = try FileManager.default.contentsOfDirectory(at: journal, includingPropertiesForKeys: [.fileSizeKey])
        guard files.count <= 1024 else { throw CocoaError(.fileReadTooLarge) }
        return try files.filter { !$0.lastPathComponent.hasPrefix(".") }.map { file in
            guard file.pathExtension == "json", UUID(uuidString: file.deletingPathExtension().lastPathComponent) != nil,
                  ScarecrowMacRecordingAudioInventory.regular(file),
                  (try file.resourceValues(forKeys: [.fileSizeKey]).fileSize ?? Int.max) <= 128 * 1024 else {
                throw CocoaError(.fileReadCorruptFile)
            }
            let data = try Data(contentsOf: file)
            guard let raw = (try JSONSerialization.jsonObject(with: data)) as? [String: Any],
                  recordingWireInteger(raw["schema"]) == 1 else { throw CocoaError(.fileReadCorruptFile) }
            let record = try JSONDecoder().decode(ScarecrowTrashRecoveryRecord.self, from: data)
            guard file.standardizedFileURL == (try path(record.id)).standardizedFileURL, ScarecrowRecordingExportSelection.component(record.address),
                  record.originalURL.standardizedFileURL == root.appendingPathComponent(record.address, isDirectory: true).standardizedFileURL,
                  ScarecrowRecordingExportSelection.hex(record.sourceDigest),
                  Self.token(record.actionToken), record.bookmark.count <= 24 * 1024 else {
                throw CocoaError(.fileReadCorruptFile)
            }
            return record
        }
    }

    /// Only recorded paths, a resolved ordinary bookmark, or an explicitly selected URL are inspected.
    /// A candidate still needs backend full-manifest verification before any restoration/visibility change.
    public func candidate(for record: ScarecrowTrashRecoveryRecord, selected: URL? = nil) throws -> URL? {
        var locations = selected.map { [$0] } ?? [record.originalURL] + (record.resultURL.map { [$0] } ?? [])
        if selected == nil, !record.bookmark.isEmpty {
            var stale = false
            if let resolved = try? URL(resolvingBookmarkData: record.bookmark, options: [.withoutUI, .withoutMounting],
                                       relativeTo: nil, bookmarkDataIsStale: &stale) { locations.append(resolved) }
        }
        let matches = locations.map(\.standardizedFileURL).filter { location in
            guard (try? Self.resourceIdentity(location)) == record.resourceIdentity else { return false }
            let token = location.appendingPathComponent(".scarecrow-trash-action.json")
            guard ScarecrowMacRecordingAudioInventory.regular(token),
                  let size = try? token.resourceValues(forKeys: [.fileSizeKey]).fileSize, size <= 16 * 1024,
                  let data = try? Data(contentsOf: token), data.count <= 16 * 1024,
                  let value = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any],
                  Set(value.keys) == Set(["schema", "intent_id", "recording_id", "source_digest", "action_token"]),
                  recordingWireInteger(value["schema"]) == 1,
                  value["intent_id"] as? String == record.id, value["recording_id"] as? String == record.recordingID,
                  value["source_digest"] as? String == record.sourceDigest, value["action_token"] as? String == record.actionToken else { return false }
            return true
        }
        let unique = Set(matches)
        guard unique.count <= 1 else { throw CocoaError(.fileReadCorruptFile) }
        return unique.first
    }
}
