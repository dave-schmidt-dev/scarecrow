import Combine
import Foundation

/// One line under the attachment list: a refused file or a duplicate.
public struct ScarecrowRecordingAttachmentNotice: Equatable, Sendable {
    public let text: String
    public let isFailure: Bool

    public init(text: String, isFailure: Bool) {
        self.text = text
        self.isFailure = isFailure
    }
}

/// Owns the attachment list, the one-at-a-time add queue and the file actions for one recording.
///
/// A reply is used only while the recording, connection and support state that started
/// it are still current, so a late reply for another recording never shows. A list is
/// also ignored when its revision is older than the one shown.
@MainActor
public final class ScarecrowRecordingAttachmentsModel: ObservableObject {
    @Published public private(set) var items: [ScarecrowRecordingAttachment] = []
    /// The file being added, or nil when no add is running.
    @Published public private(set) var addingName: String?
    @Published public private(set) var notices: [ScarecrowRecordingAttachmentNotice] = []
    /// Why the list could not be read.
    @Published public private(set) var loadError: String?
    /// Why the latest open, reveal, trash or remove failed.
    @Published public private(set) var actionError: String?
    @Published public private(set) var busyIDs: Set<String> = []
    @Published public private(set) var isSupported: Bool
    public private(set) var address: String

    public var isAdding: Bool { addingName != nil }

    /// Whether a row can be trashed or removed now. An add holds the recording's lock while
    /// it copies, so a file trashed meanwhile could keep its record.
    public func canRemove(_ item: ScarecrowRecordingAttachment) -> Bool {
        isSupported && !isAdding && !busyIDs.contains(item.id)
    }

    private let service: ScarecrowRecordingAttachmentsService
    private let libraryRoot: URL
    private let fileSystem: any ScarecrowRecordingAttachmentFileSystem
    private var revision = 0
    private var generation = 0
    private var context: String?

    public init(address: String, service: ScarecrowRecordingAttachmentsService,
                libraryRoot: URL, isSupported: Bool,
                fileSystem: any ScarecrowRecordingAttachmentFileSystem = ScarecrowRecordingAttachmentFileManager()) {
        self.address = address
        self.service = service
        self.libraryRoot = libraryRoot
        self.isSupported = isSupported
        self.fileSystem = fileSystem
        service.isSupported = isSupported
    }

    /// Points the model at a recording and support state, dropping everything from before.
    /// A repeat of the current `context` changes nothing, so a view that reappears keeps
    /// its failures and the running add.
    public func configure(address: String, isSupported: Bool, context: String) {
        service.isSupported = isSupported
        guard context != self.context else { return }
        self.context = context
        generation += 1
        self.address = address
        self.isSupported = isSupported
        revision = 0
        items = []
        addingName = nil
        notices = []
        loadError = nil
        actionError = nil
        busyIDs = []
    }

    /// Reads the list. Does nothing, and sends nothing, without support.
    public func load() async {
        guard isSupported else { return }
        let token = generation
        do {
            let listed = try await service.list(address: address)
            guard token == generation else { return }
            apply(listed.revision, listed.items)
        } catch {
            guard token == generation else { return }
            loadError = Self.message(for: error)
        }
    }

    /// Adds files one at a time, in order. A refused file is listed and does not stop the
    /// rest. Ignored while an earlier add is running.
    public func addFiles(_ urls: [URL]) async {
        guard isSupported, !isAdding, let first = urls.first else { return }
        let token = generation
        let target = address
        addingName = first.lastPathComponent
        notices = []
        actionError = nil
        for url in urls {
            let name = url.lastPathComponent
            addingName = name
            do {
                let result = try await service.add(address: target, sourcePath: url.path(percentEncoded: false))
                guard token == generation else { return }
                apply(result.revision, result.items)
                if result.duplicate {
                    notices.append(.init(text: "\(name) is already attached.", isFailure: false))
                }
            } catch {
                guard token == generation else { return }
                notices.append(.init(text: "\(name): \(Self.message(for: error))", isFailure: true))
            }
        }
        addingName = nil
    }

    public func dismissNotices() {
        notices = []
    }

    /// Opens the file in its default app after checking it.
    public func open(_ item: ScarecrowRecordingAttachment) async {
        guard item.available, let url = await verified(item) else { return }
        actionError = fileSystem.open(url) ? nil : "Couldn't open \"\(item.name)\"."
    }

    public func reveal(_ item: ScarecrowRecordingAttachment) async {
        guard item.available, let url = await verified(item) else { return }
        actionError = nil
        fileSystem.revealInFinder(url)
    }

    /// Trashes the verified file, then removes its record. Nothing is sent when trashing
    /// fails. When the remove fails, the list is re-read so the row shows as missing.
    public func moveToTrash(_ item: ScarecrowRecordingAttachment) async {
        guard item.available, canRemove(item) else { return }
        let token = generation
        busyIDs.insert(item.id)
        defer { if token == generation { busyIDs.remove(item.id) } }
        actionError = nil
        guard let url = await verified(item) else { return }
        do {
            try fileSystem.trash(url)
        } catch {
            actionError = Self.message(for: error)
            return
        }
        await sendRemove(item)
    }

    /// Removes the record of a missing file without touching the disk.
    public func removeFromList(_ item: ScarecrowRecordingAttachment) async {
        guard canRemove(item) else { return }
        let token = generation
        busyIDs.insert(item.id)
        defer { if token == generation { busyIDs.remove(item.id) } }
        actionError = nil
        await sendRemove(item)
    }

    private func sendRemove(_ item: ScarecrowRecordingAttachment) async {
        let token = generation
        do {
            let listed = try await service.remove(address: address, attachmentID: item.id)
            guard token == generation else { return }
            apply(listed.revision, listed.items)
        } catch {
            guard token == generation else { return }
            actionError = Self.message(for: error)
            await load()
        }
    }

    /// The checked file URL, or nil after showing why and re-reading the list.
    private func verified(_ item: ScarecrowRecordingAttachment) async -> URL? {
        do {
            return try fileSystem.verifiedURL(
                libraryRoot: libraryRoot, address: address, storedName: item.storedName)
        } catch {
            actionError = Self.message(for: error)
            await load()
            return nil
        }
    }

    private func apply(_ newRevision: Int, _ newItems: [ScarecrowRecordingAttachment]) {
        guard newRevision >= revision else { return }
        revision = newRevision
        items = newItems
        loadError = nil
    }

    /// The runtime's refusal text is shown as is; other errors describe themselves.
    static func message(for error: Error) -> String {
        if let bridgeError = error as? ScarecrowBridgeClientError,
           case let .commandFailed(message, _) = bridgeError {
            return message
        }
        return error.localizedDescription
    }
}
