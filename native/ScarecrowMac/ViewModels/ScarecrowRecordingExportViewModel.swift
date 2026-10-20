import Combine
import Foundation
import CryptoKit
import Darwin

/// A navigation-scoped owner of canonical text and audio actions sharing one in-flight lease.
@MainActor
public final class ScarecrowRecordingExportViewModel: ObservableObject {
    public typealias Payload = ScarecrowMacShareExporter.AudioExport
    public typealias Export = @Sendable (ScarecrowMacRecordingRow, String, UUID) async throws -> Payload
    @Published public private(set) var pendingRecordingID: String?
    /// The recording identifier associated with the current audio export error, if any.
    @Published public private(set) var errorRecordingID: String?
    @Published public private(set) var errorMessage: String?
    @Published public var payload: Payload?
    private var requestID: UUID?
    private var inFlightID: UUID?
    private var task: Task<Void, Never>?
    private static let busy = CurrentValueSubject<UUID?, Never>(nil)
    private var busySubscription: AnyCancellable?
    private var documentClient: ScarecrowRecordingDocumentClient?
    var readArtifact: @Sendable (ScarecrowRecordingExportArtifact) throws -> Data = { try $0.verifiedBytes() }
    @Published public var options = ScarecrowRecordingExportOptions() {
        didSet { if options != oldValue { navigationChanged() } }
    }
    @Published public private(set) var artifact: ScarecrowRecordingExportArtifact?
    @Published public var sharedArtifact: ScarecrowRecordingExportArtifact? {
        didSet { if sharedArtifact == nil { clearSharedCopy() } }
    }
    @Published public private(set) var sharedURL: URL?
    private var ownedShareCopy: ScarecrowOwnedShareCopy?
    @Published public private(set) var statusMessage: String?
    public var isBusy: Bool { Self.busy.value != nil }
    private let export: Export
    private let discard: @Sendable (Payload) async -> Void

    public init(exporter: ScarecrowMacShareExporter) {
        export = { row, channel, id in
            let copy = Task.detached(priority: .userInitiated) {
                try exporter.exportAudio(row, channelName: channel, requestID: id)
            }
            return try await withTaskCancellationHandler { try await copy.value } onCancel: { copy.cancel() }
        }
        discard = { result in await Task.detached { exporter.discardUnpresented(result) }.value }
        observeBusy()
    }

    init(export: @escaping Export, discard: @escaping @Sendable (Payload) async -> Void) {
        self.export = export; self.discard = discard
        observeBusy()
    }

    public convenience init(client: ScarecrowRecordingDocumentClient) {
        self.init(exporter: .init(recordingsDirectory: client.recordingsDirectory))
        documentClient = client
    }

    private func observeBusy() {
        busySubscription = Self.busy.sink { [weak self] _ in self?.objectWillChange.send() }
    }
    private func acquire(_ id: UUID) -> Bool {
        guard Self.busy.value == nil else { errorMessage = "Another export is still in progress."; return false }
        Self.busy.send(id); return true
    }
    private func release(_ id: UUID) { if Self.busy.value == id { Self.busy.send(nil) } }

    public var isPending: Bool { pendingRecordingID != nil }

    /// Repeated submissions are consumed while pending or while a payload is presented.
    public func share(_ row: ScarecrowMacRecordingRow, channelName: String) {
        guard !isPending, payload == nil else { return }
        let id = UUID()
        errorRecordingID = row.id
        guard acquire(id) else { return }
        requestID = id; inFlightID = id; pendingRecordingID = row.id; errorMessage = nil; errorRecordingID = nil
        let operation = export; let discard = discard
        task = Task { [weak self] in
            defer { if Self.busy.value == id { Self.busy.send(nil) } }
            do {
                let result = try await operation(row, channelName, id)
                guard let self, self.requestID == id, !Task.isCancelled,
                      result.id == id, result.recordingID == row.id, result.channelName == channelName else {
                    await discard(result)
                    self?.drained(id)
                    return
                }
                release(id); pendingRecordingID = nil; requestID = nil; inFlightID = nil; task = nil
                payload = result
            } catch {
                guard let self else { return }
                guard self.requestID == id else { self.drained(id); return }
                release(id); pendingRecordingID = nil; requestID = nil; inFlightID = nil; task = nil
                errorRecordingID = row.id
                errorMessage = error is CancellationError
                    ? "Audio sharing was cancelled. Try again."
                    : "Audio could not be shared. \(error.localizedDescription) Try again."
            }
        }
    }

    /// Render once through the canonical runtime and validate its contained immutable artifact.
    public func prepare(row: ScarecrowMacRecordingRow, document: ScarecrowRecordingDocument) {
        guard !isPending, let client = documentClient else { return }
        let id = UUID()
        errorRecordingID = nil
        guard acquire(id) else { return }
        let selectedOptions = options
        requestID = id; inFlightID = id; pendingRecordingID = row.id
        errorMessage = nil; artifact = nil; statusMessage = nil
        task = Task { [weak self] in
            defer { if Self.busy.value == id { Self.busy.send(nil) } }
            do {
                let selection = try ScarecrowRecordingExportSelection(row: row, document: document, root: client.recordingsDirectory)
                let response = try await client.bridge.sendDocumentCommand(name: "recording_export", payload: [
                    "recording_id": selection.recordingID, "expected_revision": selection.revision,
                    "expected_source_sha256": selection.sourceSHA256,
                    "expected_projection_digest": selection.projectionDigest, "options": selectedOptions.dictionary
                ], requestID: id.uuidString)
                guard response.requestID == id.uuidString, response.command == "recording_export" else {
                    throw ScarecrowBridgeClientError.invalidFrame
                }
                guard response.ok else { throw ScarecrowBridgeClientError.commandFailed(
                    response.error ?? "Export failed", code: response.errorCode) }
                let result = try ScarecrowRecordingExportArtifact.decode(response.payloadDictionary,
                    selection: selection, options: selectedOptions)
                try await Task.detached { _ = try result.verifiedBytes() }.value
                guard let self, requestID == id, options == selectedOptions, !Task.isCancelled else {
                    self?.drained(id); return
                }
                artifact = result; statusMessage = "Export ready."
                drained(id); requestID = nil
            } catch {
                guard let self else { return }
                if requestID == id {
                    errorRecordingID = nil
                    errorMessage = "Export could not be prepared. \(error.localizedDescription)"
                }
                drained(id); requestID = nil
            }
        }
    }

    public enum ArtifactAction: Sendable { case save(URL), reveal, share }

    /// Nil is a cancelled save panel: no destination is opened and no action is admitted.
    public func saveCopy(to destination: URL?) {
        guard let destination else { return }
        perform(.save(destination))
    }

    /// The destination panel owns the same lease as audio, rendering, copying and sharing.
    public func chooseAndSave(_ choose: @escaping @MainActor () async -> URL?) {
        guard !isPending, let artifact, artifact.options == options else { return }
        let id = UUID()
        errorRecordingID = nil
        guard acquire(id) else { return }
        requestID = id; inFlightID = id; pendingRecordingID = artifact.selection.recordingID
        errorMessage = nil
        task = Task { [weak self] in
            defer { if Self.busy.value == id { Self.busy.send(nil) } }
            do {
                let destination = await choose()
                guard let self, requestID == id, self.artifact == artifact, !Task.isCancelled else {
                    self?.drained(id); return
                }
                if let destination {
                    _ = try await Self.execute(artifact, action: .save(destination), read: readArtifact)
                    guard requestID == id else { drained(id); return }
                    statusMessage = "Copy saved."
                }
                drained(id); requestID = nil
            } catch {
                guard let self else { return }
                if requestID == id {
                    errorRecordingID = nil
                    errorMessage = "Copy could not be saved. \(error.localizedDescription)"
                }
                drained(id); requestID = nil
            }
        }
    }

    private static func execute(_ artifact: ScarecrowRecordingExportArtifact, action: ArtifactAction,
                                read: @escaping @Sendable (ScarecrowRecordingExportArtifact) throws -> Data) async throws -> (url: URL, share: ScarecrowOwnedShareCopy?) {
        let worker = Task.detached {
            let lease = try ScarecrowRecordingArchiveOperations.beginRead(
                root: artifact.selection.root, recordingID: artifact.selection.recordingID)
            defer { lease.close() }
            let data = try read(artifact)
            try lease.validate()
            try Task.checkCancellation()
            if case .save(let destination) = action {
                // Use the exact owner-selected URL; never substitute a name or extension.
                if destination.standardizedFileURL != artifact.fileURL.standardizedFileURL {
                    try data.write(to: destination, options: .atomic)
                }
                return (url: destination, share: nil as ScarecrowOwnedShareCopy?)
            }
            if case .share = action {
                let copy = try ScarecrowOwnedShareCopy.make(data: data, format: artifact.options.format.rawValue)
                return (url: copy.url, share: copy)
            }
            return (url: artifact.fileURL, share: nil as ScarecrowOwnedShareCopy?)
        }
        return try await withTaskCancellationHandler { try await worker.value } onCancel: { worker.cancel() }
    }

    @discardableResult
    public func perform(_ action: ArtifactAction) -> Task<URL?, Never>? {
        guard !isPending, let artifact, artifact.options == options else { return nil }
        if case .share = action, sharedArtifact != nil { return nil }
        let id = UUID()
        errorRecordingID = nil
        guard acquire(id) else { return nil }
        requestID = id; inFlightID = id; pendingRecordingID = artifact.selection.recordingID
        errorMessage = nil; statusMessage = nil
        let read = readArtifact
        let operation = Task { [weak self] () -> URL? in
            defer { if Self.busy.value == id { Self.busy.send(nil) } }
            do {
                let result = try await Self.execute(artifact, action: action, read: read)
                guard let self, requestID == id, self.artifact == artifact, !Task.isCancelled else {
                    if let owned = result.share { await Task.detached { owned.remove() }.value }
                    self?.drained(id); return nil
                }
                if case .share = action {
                    clearSharedCopy(); ownedShareCopy = result.share; sharedURL = result.url; sharedArtifact = artifact
                }
                statusMessage = "Export ready."
                drained(id); requestID = nil
                return result.url
            } catch {
                guard let self else { return nil }
                if requestID == id {
                    errorRecordingID = nil
                    errorMessage = "Export action failed. \(error.localizedDescription)"
                }
                drained(id); requestID = nil
                return nil
            }
        }
        task = Task {
            await withTaskCancellationHandler { _ = await operation.value } onCancel: { operation.cancel() }
        }
        return operation
    }

    public func cancel() {
        guard isPending else { return }
        errorRecordingID = pendingRecordingID
        requestID = nil; task?.cancel()
        errorMessage = "Export was cancelled. Try again."
    }

    private func drained(_ id: UUID) {
        guard inFlightID == id else { return }
        release(id); pendingRecordingID = nil; inFlightID = nil; task = nil
    }

    private func clearSharedCopy() {
        sharedURL = nil
        if let owned = ownedShareCopy { Task.detached { owned.remove() } }
        ownedShareCopy = nil
    }
    deinit {
        task?.cancel()
        if let owned = ownedShareCopy { Task.detached { owned.remove() } }
    }

    public func navigationChanged() {
        cancel(); payload = nil; artifact = nil; sharedArtifact = nil; statusMessage = nil; errorMessage = nil; errorRecordingID = nil
    }
}

public struct ScarecrowRecordingExportOptions: Equatable, Sendable {
    public enum Format: String, CaseIterable, Sendable { case md, txt, json, srt, vtt }
    public var format: Format = .md
    public var speakers = true
    public var timestamps = true
    public var summary = true
    public var notes = true
    public var tasks = true
    public var participants = true
    public var references = false
    var usesReferences: Bool { references && [.md, .txt, .json].contains(format) }
    public var dictionary: [String: Any] {
        var result: [String: Any] = ["format": format.rawValue, "speakers": speakers, "timestamps": timestamps,
         "summary": summary, "notes": notes, "tasks": tasks, "participants": participants]
        if usesReferences { result["references"] = true }
        return result
    }
    var digest: String { get throws { try ScarecrowRecordingIntent.digest(dictionary) } }
}

public struct ScarecrowRecordingExportSelection: Equatable, Sendable {
    public let root: URL
    public let recordingID: String
    public let revision: Int
    public let sourceSHA256: String
    public let inputDigest: String
    public let projectionDigest: String
    public init(row: ScarecrowMacRecordingRow, document: ScarecrowRecordingDocument, root: URL) throws {
        guard row.canonicalDirectoryName == document.sessionID,
              row.processingState == .complete, document.correctionStateAvailable,
              document.historyComplete, !document.hasConflict, !document.isReadOnly,
              Self.component(document.sessionID), document.revision >= 0,
              let input = document.inputDigest, let projection = document.projectionDigest,
              [document.sourceSHA256, input, projection].allSatisfy(Self.hex) else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        self.root = root.standardizedFileURL; recordingID = document.sessionID
        revision = document.revision; sourceSHA256 = document.sourceSHA256
        inputDigest = input; projectionDigest = projection
    }
    static func hex(_ text: String) -> Bool {
        text.count == 64 && text.utf8.allSatisfy { (48...57).contains($0) || (97...102).contains($0) }
    }
    static func component(_ text: String) -> Bool {
        !text.isEmpty && text != "." && text != ".." && !text.contains("/") && !text.contains("\\") && !text.contains("\0")
    }
}

/// Content-free receipt with a file URL derived exclusively from trusted selection state.
public struct ScarecrowRecordingExportArtifact: Identifiable, Equatable, Sendable {
    public let id: String
    public let selection: ScarecrowRecordingExportSelection
    public let options: ScarecrowRecordingExportOptions
    public let byteCount: Int
    public let sha256: String
    public let warnings: [String]
    public var fileURL: URL {
        selection.root.appendingPathComponent(selection.recordingID, isDirectory: true)
            .appendingPathComponent("exports", isDirectory: true).appendingPathComponent(id, isDirectory: true)
            .appendingPathComponent("recording.\(options.format.rawValue)")
    }
    public static func decode(_ raw: [String: Any], selection: ScarecrowRecordingExportSelection,
                              options: ScarecrowRecordingExportOptions) throws -> Self {
        guard validReferences(raw["enrichment"], selection: selection, options: options),
              recordingWireInteger(raw["schema_version"]) == 1,
              raw["recording_id"] as? String == selection.recordingID,
              recordingWireInteger(raw["revision"]) == selection.revision,
              raw["source_sha256"] as? String == selection.sourceSHA256,
              raw["input_digest"] as? String == selection.inputDigest,
              raw["projection_digest"] as? String == selection.projectionDigest,
              raw["format"] as? String == options.format.rawValue,
              raw["options_digest"] as? String == (try options.digest),
              let id = raw["export_id"] as? String, ScarecrowRecordingExportSelection.hex(id),
              raw["relative_path"] as? String == "exports/\(id)/recording.\(options.format.rawValue)",
              let count = recordingWireInteger(raw["byte_count"]), (0...128 * 1024 * 1024).contains(count),
              let hash = raw["sha256"] as? String, ScarecrowRecordingExportSelection.hex(hash),
              let warnings = raw["warnings"] as? [String], warnings.count <= 64,
              warnings.allSatisfy({ $0.utf8.count <= 1024 }) else { throw ScarecrowBridgeClientError.invalidFrame }
        return .init(id: id, selection: selection, options: options, byteCount: count, sha256: hash, warnings: warnings)
    }

    private static func validReferences(_ raw: Any?, selection: ScarecrowRecordingExportSelection,
                                        options: ScarecrowRecordingExportOptions) -> Bool {
        guard options.usesReferences else { return raw == nil }
        guard let value = raw as? [String: Any], Set(value.keys) == Set([
            "state", "sidecar_sha256", "frozen_catalog_sha256", "current_catalog_sha256",
            "catalog", "current_catalog", "projection_digest", "transcript_revision", "enrichment_revision"]),
              let state = value["state"] as? String,
              ["absent", "present", "incomplete", "stale", "unavailable"].contains(state),
              value["projection_digest"] as? String == selection.projectionDigest,
              recordingWireInteger(value["transcript_revision"]) == selection.revision else { return false }
        for key in ["sidecar_sha256", "frozen_catalog_sha256", "current_catalog_sha256"] {
            guard value[key] is NSNull || (value[key] as? String).map(ScarecrowRecordingExportSelection.hex) == true else { return false }
        }
        for key in ["catalog", "current_catalog"] {
            if value[key] is NSNull { continue }
            guard let catalog = value[key] as? [String: Any],
                  Set(catalog.keys) == Set(["catalog_id", "revision", "digest"]),
                  let id = catalog["catalog_id"] as? String, id.utf8.count <= 512,
                  ScarecrowRecordingExportSelection.component(id),
                  let revision = recordingWireInteger(catalog["revision"]), revision >= 1,
                  let digest = catalog["digest"] as? String,
                  ScarecrowRecordingExportSelection.hex(digest) else { return false }
        }
        if state == "absent" {
            return ["sidecar_sha256", "frozen_catalog_sha256", "current_catalog_sha256",
                    "catalog", "current_catalog", "enrichment_revision"].allSatisfy { value[$0] is NSNull }
        }
        guard value["sidecar_sha256"] is String,
              let revision = recordingWireInteger(value["enrichment_revision"]), revision >= 0 else { return false }
        if ["present", "incomplete"].contains(state) {
            return value["frozen_catalog_sha256"] is String && value["current_catalog_sha256"] is String
                && value["catalog"] is [String: Any] && value["current_catalog"] is [String: Any]
        }
        return true
    }

    /// Open only the receipt's contained regular file, then bind size and digest to that descriptor.
    func verifiedBytes(didReadChunk: @Sendable () throws -> Void = {}) throws -> Data {
        let lease = try ScarecrowRecordingArchiveOperations.beginRead(root: selection.root, recordingID: selection.recordingID)
        defer { lease.close() }
        let session = selection.root.appendingPathComponent(selection.recordingID, isDirectory: true)
        let directories = [selection.root, session, session.appendingPathComponent("exports", isDirectory: true), fileURL.deletingLastPathComponent()]
        guard directories.allSatisfy(ScarecrowMacRecordingAudioInventory.directory),
              ScarecrowMacRecordingAudioInventory.regular(fileURL) else { throw ScarecrowBridgeClientError.invalidFrame }
        let directoryIdentities = try directories.map { try ScarecrowRecordingArchiveOperations.Identity(path: $0) }
        let initial = try ScarecrowRecordingArchiveOperations.Identity(path: fileURL)
        let fd = open(fileURL.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        guard fd >= 0 else { throw ScarecrowBridgeClientError.invalidFrame }
        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        defer { try? handle.close() }
        guard initial.bytes == byteCount,
              initial == (try ScarecrowRecordingArchiveOperations.Identity(descriptor: fd)) else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        var data = Data()
        while let chunk = try handle.read(upToCount: min(1024 * 1024, byteCount - data.count + 1)), !chunk.isEmpty {
            try lease.validate()
            data.append(chunk)
            try didReadChunk()
            guard try zip(directories, directoryIdentities).allSatisfy({
                try ScarecrowRecordingArchiveOperations.Identity(path: $0.0).sameObject(as: $0.1)
            }), data.count <= byteCount else { throw ScarecrowBridgeClientError.invalidFrame }
        }
        try lease.validate()
        guard data.count == byteCount,
              SHA256.hash(data: data).map({ String(format: "%02x", $0) }).joined() == sha256,
              initial == (try ScarecrowRecordingArchiveOperations.Identity(descriptor: fd)),
              initial == (try ScarecrowRecordingArchiveOperations.Identity(path: fileURL)),
              directories.allSatisfy(ScarecrowMacRecordingAudioInventory.directory) else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        return data
    }
}


private struct ScarecrowOwnedShareCopy: Sendable {
    let url: URL
    let directory: URL
    let identity: ScarecrowRecordingArchiveOperations.Identity
    static func make(data: Data, format: String) throws -> Self {
        let root = FileManager.default.temporaryDirectory.resolvingSymlinksInPath()
            .appendingPathComponent("ScarecrowDocumentShare", isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        guard ScarecrowMacRecordingAudioInventory.directory(root) else { throw CocoaError(.fileWriteInvalidFileName) }
        let directory = root.appendingPathComponent(UUID().uuidString, isDirectory: true)
        guard mkdir(directory.path, S_IRWXU) == 0 else { throw CocoaError(.fileWriteFileExists) }
        let identity = try ScarecrowRecordingArchiveOperations.Identity(path: directory)
        let copy = Self(url: directory.appendingPathComponent("recording.\(format)"), directory: directory, identity: identity)
        var committed = false
        defer { if !committed { copy.remove() } }
        try Task.checkCancellation()
        try data.write(to: copy.url, options: .withoutOverwriting)
        try Task.checkCancellation()
        committed = true
        return copy
    }
    func remove() {
        guard ScarecrowMacRecordingAudioInventory.directory(directory),
              let current = try? ScarecrowRecordingArchiveOperations.Identity(path: directory),
              current.sameObject(as: identity) else { return }
        try? FileManager.default.removeItem(at: directory)
    }
}
