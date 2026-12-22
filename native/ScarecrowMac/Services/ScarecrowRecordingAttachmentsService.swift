import AppKit
import CoreFoundation
import Darwin
import Foundation
import UniformTypeIdentifiers

/// One file attached to a saved recording. The runtime never reads its contents.
public struct ScarecrowRecordingAttachment: Codable, Equatable, Identifiable, Sendable {
    public let id: String
    public let name: String
    public let storedName: String
    public let bytes: Int
    public let addedAt: String
    public let available: Bool

    public init(id: String, name: String, storedName: String, bytes: Int,
                addedAt: String, available: Bool) {
        self.id = id
        self.name = name
        self.storedName = storedName
        self.bytes = bytes
        self.addedAt = addedAt
        self.available = available
    }

    enum CodingKeys: String, CodingKey {
        case id, name, bytes, available
        case storedName = "stored_name"
        case addedAt = "added_at"
    }
}

/// The bounded attachment list and revision returned by `list` or `remove`.
public struct ScarecrowRecordingAttachmentsList: Equatable, Sendable {
    public let revision: Int
    public let items: [ScarecrowRecordingAttachment]

    public init(revision: Int, items: [ScarecrowRecordingAttachment]) {
        self.revision = revision
        self.items = items
    }
}

/// The attachment list plus the added attachment identity and duplicate flag.
public struct ScarecrowRecordingAttachmentAddResult: Equatable, Sendable {
    public let revision: Int
    public let items: [ScarecrowRecordingAttachment]
    public let attachmentID: String
    public let duplicate: Bool

    public init(revision: Int, items: [ScarecrowRecordingAttachment],
                attachmentID: String, duplicate: Bool) {
        self.revision = revision
        self.items = items
        self.attachmentID = attachmentID
        self.duplicate = duplicate
    }
}

/// The three `recording_attachments` actions for one saved recording address.
@MainActor
public protocol ScarecrowRecordingAttachmentsService: AnyObject {
    var isSupported: Bool { get set }
    func list(address: String) async throws -> ScarecrowRecordingAttachmentsList
    func add(address: String, sourcePath: String) async throws -> ScarecrowRecordingAttachmentAddResult
    func remove(address: String, attachmentID: String) async throws -> ScarecrowRecordingAttachmentsList
}

/// Allowed attachment extensions and the open-panel content types derived from them.
public enum ScarecrowRecordingAttachmentTypes {
    public static let allowedExtensions = [
        "pdf", "png", "jpg", "jpeg", "heic", "gif", "webp", "tiff", "txt", "md",
        "csv", "tsv", "json", "rtf", "doc", "docx", "xls", "xlsx", "ppt", "pptx",
        "key", "pages", "numbers", "odt", "ods", "odp", "eml", "ics",
    ]

    /// Content types for `NSOpenPanel`, in allowed-extension order without duplicates.
    ///
    /// Every type registered for an extension is listed, not only the preferred one,
    /// so a file claimed by a second app (or a package type) stays selectable. An
    /// extension nothing declares still yields its dynamic type, which the panel matches.
    public static var allowedContentTypes: [UTType] {
        var seen = Set<String>()
        return allowedExtensions.flatMap { extensionName -> [UTType] in
            let preferred = UTType(filenameExtension: extensionName).map { [$0] } ?? []
            return preferred + UTType.types(tag: extensionName, tagClass: .filenameExtension, conformingTo: nil)
        }
        .filter { seen.insert($0.identifier).inserted }
    }

    /// The dropped items that are local files, as path URLs. Finder can hand over
    /// file reference URLs, which the runtime could not open. Type, size and kind are
    /// not filtered here: the runtime refuses those with its own message.
    public static func droppedFiles(_ urls: [URL]) -> [URL] {
        urls.filter(\.isFileURL).map { ($0 as NSURL).filePathURL ?? $0 }
    }
}

/// Bridge adapter for the capability-gated `recording_attachments` command.
@MainActor
public final class ScarecrowBridgeRecordingAttachmentsService: ScarecrowRecordingAttachmentsService {
    public static let commandName = "recording_attachments"
    public static let capability = ScarecrowBridgeFrameParser.recordingAttachmentsCapability
    public static let addTimeout: TimeInterval = 120
    private static let responseLimit = 512 * 1024
    private static let itemLimit = 50
    /// The runtime counts a display name in code points, not bytes.
    private static let nameLimit = 200
    private static let byteLimit = 100 * 1024 * 1024

    private let bridge: any ScarecrowBridgeServing
    public var isSupported: Bool

    public init(bridge: any ScarecrowBridgeServing, isSupported: Bool = false) {
        self.bridge = bridge
        self.isSupported = isSupported
    }

    public func list(address: String) async throws -> ScarecrowRecordingAttachmentsList {
        guard validAddress(address) else { throw invalidPayload() }
        let payload = try await send("list", fields: ["address": address])
        return try decodeList(payload)
    }

    public func add(address: String, sourcePath: String) async throws -> ScarecrowRecordingAttachmentAddResult {
        guard validAddress(address), !sourcePath.isEmpty, !sourcePath.contains("\0") else {
            throw ScarecrowBridgeClientError.commandFailed("That file can't be attached.")
        }
        let payload = try await send(
            "add", fields: ["address": address, "source_path": sourcePath], timeout: Self.addTimeout)
        try requireKeys(payload, ["revision", "items", "attachment_id", "duplicate"])
        guard let revision = strictInteger(payload["revision"]), revision >= 0,
              let attachmentID = validHexID(payload["attachment_id"]),
              let duplicate = strictBoolean(payload["duplicate"]) else { throw invalidPayload() }
        let items = try decodeItems(payload["items"])
        return .init(revision: revision, items: items, attachmentID: attachmentID, duplicate: duplicate)
    }

    public func remove(address: String, attachmentID: String) async throws -> ScarecrowRecordingAttachmentsList {
        guard validAddress(address), validHexID(attachmentID) != nil else { throw invalidPayload() }
        let payload = try await send(
            "remove", fields: ["address": address, "attachment_id": attachmentID])
        return try decodeList(payload)
    }

    private func send(_ action: String, fields: [String: Any],
                      timeout: TimeInterval? = nil) async throws -> [String: Any] {
        guard isSupported else {
            throw ScarecrowBridgeClientError.commandFailed(
                "This recorder does not support attachments.", code: "unsupported_capability")
        }
        var payload = fields
        payload["action"] = action
        let requestID = UUID().uuidString
        let response: ScarecrowRecordingDocumentResponse
        if let timeout {
            response = try await bridge.sendDocumentCommand(
                name: Self.commandName, payload: payload, requestID: requestID, timeout: timeout)
        } else {
            response = try await bridge.sendDocumentCommand(
                name: Self.commandName, payload: payload, requestID: requestID)
        }
        guard response.command == Self.commandName else { throw ScarecrowBridgeClientError.invalidFrame }
        guard response.ok else {
            throw ScarecrowBridgeClientError.commandFailed(
                response.error ?? "The recorder refused the attachments request.",
                code: response.errorCode)
        }
        guard response.payloadData.count <= Self.responseLimit,
              let object = try JSONSerialization.jsonObject(with: response.payloadData) as? [String: Any] else {
            throw invalidPayload()
        }
        return object
    }

    private func decodeList(_ payload: [String: Any]) throws -> ScarecrowRecordingAttachmentsList {
        try requireKeys(payload, ["revision", "items"])
        guard let revision = strictInteger(payload["revision"]), revision >= 0 else { throw invalidPayload() }
        return .init(revision: revision, items: try decodeItems(payload["items"]))
    }

    private func decodeItems(_ value: Any?) throws -> [ScarecrowRecordingAttachment] {
        guard let raw = value as? [[String: Any]], raw.count <= Self.itemLimit else { throw invalidPayload() }
        var seen = Set<String>()
        return try raw.map { object in
            let item = try decodeAttachment(object)
            guard seen.insert(item.id).inserted else { throw invalidPayload() }
            return item
        }
    }

    private func decodeAttachment(_ raw: [String: Any]) throws -> ScarecrowRecordingAttachment {
        try requireKeys(raw, ["id", "name", "stored_name", "bytes", "added_at", "available"])
        guard let id = validHexID(raw["id"]),
              let name = validName(raw["name"]),
              let storedName = validStoredName(raw["stored_name"]),
              let bytes = strictInteger(raw["bytes"]), bytes >= 0, bytes <= Self.byteLimit,
              let addedAt = raw["added_at"] as? String, addedAt.utf8.count <= 64, Self.isTimestamp(addedAt),
              let available = strictBoolean(raw["available"]) else { throw invalidPayload() }
        return .init(id: id, name: name, storedName: storedName, bytes: bytes,
                     addedAt: addedAt, available: available)
    }

    private func requireKeys(_ object: [String: Any], _ expected: [String]) throws {
        guard Set(object.keys) == Set(expected) else { throw invalidPayload() }
    }

    private func validAddress(_ value: String) -> Bool {
        Self.plainComponent(value, byteLimit: 512)
    }

    private static func plainComponent(_ value: String, byteLimit: Int) -> Bool {
        guard !value.isEmpty, value.utf8.count <= byteLimit, !value.hasPrefix("."),
              !value.contains("/"), !value.contains("\\"), !value.contains("\0") else { return false }
        return value.unicodeScalars.allSatisfy { $0.value >= 0x20 && $0.value != 0x7F }
    }

    private func validStoredName(_ value: Any?) -> String? {
        guard let text = value as? String, Self.plainComponent(text, byteLimit: 255) else { return nil }
        return text
    }

    private func validHexID(_ value: Any?) -> String? {
        guard let text = value as? String, text.utf8.count == 32,
              text.utf8.allSatisfy({ (0x30...0x39).contains($0) || (0x61...0x66).contains($0) }) else {
            return nil
        }
        return text
    }

    private func validName(_ value: Any?) -> String? {
        guard let text = value as? String, !text.isEmpty, text.unicodeScalars.count <= Self.nameLimit,
              !text.contains("/"), !text.contains("\\"),
              text.unicodeScalars.allSatisfy({ $0.properties.generalCategory != .control }) else { return nil }
        return text
    }

    private func strictBoolean(_ value: Any?) -> Bool? {
        guard let number = value as? NSNumber, CFGetTypeID(number) == CFBooleanGetTypeID() else { return nil }
        return number.boolValue
    }

    private func strictInteger(_ value: Any?) -> Int? {
        guard let number = value as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID(),
              number.doubleValue.isFinite, number.doubleValue.rounded() == number.doubleValue,
              number.doubleValue >= Double(Int.min), number.doubleValue <= Double(Int.max) else {
            return nil
        }
        return number.intValue
    }

    private static func isTimestamp(_ value: String) -> Bool {
        let internet = ISO8601DateFormatter()
        if internet.date(from: value) != nil { return true }
        internet.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return internet.date(from: value) != nil
    }

    private func invalidPayload() -> ScarecrowBridgeClientError {
        .commandFailed("The recorder returned an invalid attachments response.", code: "invalid_frame")
    }
}

/// Errors raised before opening or trashing an attachment file.
public enum ScarecrowRecordingAttachmentFileError: Error, Equatable, LocalizedError, Sendable {
    case invalidLocation
    case attachmentsUnavailable
    case fileUnavailable

    public var errorDescription: String? {
        switch self {
        case .invalidLocation:
            "The attachment location is invalid."
        case .attachmentsUnavailable:
            "The attachments folder is missing or is not a folder."
        case .fileUnavailable:
            "The file is missing or is not a regular file."
        }
    }
}

/// Local file actions for attachments, isolated so tests never open an app or the Trash.
@MainActor
public protocol ScarecrowRecordingAttachmentFileSystem: AnyObject {
    /// Resolves the file under the library root after checking the attachments
    /// folder is a real directory and the file is a regular file, not a symlink.
    func verifiedURL(libraryRoot: URL, address: String, storedName: String) throws -> URL
    func open(_ url: URL) -> Bool
    func revealInFinder(_ url: URL)
    func trash(_ url: URL) throws
}

/// AppKit and FileManager implementation of attachment file actions.
@MainActor
public final class ScarecrowRecordingAttachmentFileManager: ScarecrowRecordingAttachmentFileSystem {
    public init() {}

    public func verifiedURL(libraryRoot: URL, address: String, storedName: String) throws -> URL {
        guard Self.plainComponent(address), Self.plainComponent(storedName) else {
            throw ScarecrowRecordingAttachmentFileError.invalidLocation
        }
        // The library root itself may be a link the owner set up; nothing below it may be.
        let recording = libraryRoot.standardizedFileURL.appendingPathComponent(address, isDirectory: true)
        let folder = recording.appendingPathComponent("attachments", isDirectory: true)
        guard Self.mode(of: recording) == S_IFDIR, Self.mode(of: folder) == S_IFDIR else {
            throw ScarecrowRecordingAttachmentFileError.attachmentsUnavailable
        }
        let file = folder.appendingPathComponent(storedName, isDirectory: false)
        guard Self.mode(of: file) == S_IFREG else {
            throw ScarecrowRecordingAttachmentFileError.fileUnavailable
        }
        return file
    }

    /// The `lstat` file type of the item itself (a link is never followed), or nil when absent.
    private static func mode(of url: URL) -> mode_t? {
        var info = stat()
        // A trailing slash would make `lstat` follow a final link.
        var path = url.path(percentEncoded: false)
        while path.count > 1, path.hasSuffix("/") { path.removeLast() }
        guard Darwin.lstat(path, &info) == 0 else { return nil }
        return info.st_mode & S_IFMT
    }

    public func open(_ url: URL) -> Bool {
        NSWorkspace.shared.open(url)
    }

    public func revealInFinder(_ url: URL) {
        NSWorkspace.shared.activateFileViewerSelecting([url])
    }

    public func trash(_ url: URL) throws {
        var result: NSURL?
        try FileManager.default.trashItem(at: url, resultingItemURL: &result)
    }

    private static func plainComponent(_ value: String) -> Bool {
        guard !value.isEmpty, value.utf8.count <= 512, !value.hasPrefix("."),
              !value.contains("/"), !value.contains("\\"), !value.contains("\0") else { return false }
        return value.unicodeScalars.allSatisfy { $0.value >= 0x20 && $0.value != 0x7F }
    }
}
