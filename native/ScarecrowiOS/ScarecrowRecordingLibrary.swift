import CryptoKit
import Darwin
import Foundation
import ScarecrowShared

public enum ScarecrowRecordingLibraryError: Error, Equatable, LocalizedError, Sendable {
    case assetUnavailable(String)
    case corruptAsset(String)
    case recordingNotFound(String)
    case storage(String)

    public var errorDescription: String? {
        switch self {
        case .assetUnavailable(let id): return "Recording \(id) is not available on this iPhone."
        case .corruptAsset(let id): return "Recording \(id) failed integrity validation."
        case .recordingNotFound(let id): return "Recording \(id) is not in the library."
        case .storage(let message): return "Recording library error: \(message)"
        }
    }
}

public enum ScarecrowRecordingTransferState: String, Codable, Equatable, Sendable {
    case waiting
    case sending
    case awaitingReceipt = "awaiting_receipt"
    case sent
    case needsRetry = "needs_retry"
}

public enum ScarecrowRecordingLocation: String, Equatable, Sendable {
    case iPhone
    case mac = "Mac"
    case both = "Both"
    case unavailable = "Unavailable"
}

public enum ScarecrowRecordingTransferBadge: String, Equatable, Sendable {
    case readyToSend = "Ready to send"
    case sending = "Sending"
    case waitingForMac = "Waiting for Mac"
    case onMac = "On Mac"
    case needsRetry = "Needs retry"
}

public enum ScarecrowRecordingAction: String, CaseIterable, Equatable, Sendable {
    case rename
    case editDetails
    case shareAudio
    case sendToMac
    case retryToMac
}

public struct ScarecrowRecordingResolvedState: Equatable, Sendable {
    public let location: ScarecrowRecordingLocation
    public let transferBadge: ScarecrowRecordingTransferBadge
    public let enabledActions: Set<ScarecrowRecordingAction>

    public init(
        location: ScarecrowRecordingLocation,
        transferBadge: ScarecrowRecordingTransferBadge,
        enabledActions: Set<ScarecrowRecordingAction>
    ) {
        self.location = location
        self.transferBadge = transferBadge
        self.enabledActions = enabledActions
    }
}

/// Immutable recording identity and asset facts plus user-editable metadata.
///
/// The library owns its audio copy. Outbox staging may be removed after an
/// exact receipt without changing the library row or its iPhone asset.
public struct ScarecrowRecordingLibraryRecord: Codable, Equatable, Identifiable, Sendable {
    public let id: String
    public let sessionID: String
    public let createdAt: Date
    public let audioFileName: String
    public let audioByteCount: Int64
    public let audioSHA256: String
    public var displayTitle: String?
    public var details: String?
    public var hasVerifiedIPhoneAsset: Bool
    public var hasVerifiedMacAsset: Bool
    public var transferState: ScarecrowRecordingTransferState
    public var lastTransferError: String?
    public var isIncomplete: Bool
    public var isQuarantined: Bool
    public var updatedAt: Date

    public init(
        sessionID: String,
        createdAt: Date,
        audioFileName: String = "audio.wav",
        audioByteCount: Int64,
        audioSHA256: String,
        displayTitle: String? = nil,
        details: String? = nil,
        hasVerifiedIPhoneAsset: Bool,
        hasVerifiedMacAsset: Bool = false,
        transferState: ScarecrowRecordingTransferState = .waiting,
        lastTransferError: String? = nil,
        isIncomplete: Bool = false,
        isQuarantined: Bool = false,
        updatedAt: Date = Date()
    ) {
        id = sessionID
        self.sessionID = sessionID
        self.createdAt = createdAt
        self.audioFileName = audioFileName
        self.audioByteCount = audioByteCount
        self.audioSHA256 = audioSHA256
        self.displayTitle = displayTitle
        self.details = details
        self.hasVerifiedIPhoneAsset = hasVerifiedIPhoneAsset
        self.hasVerifiedMacAsset = hasVerifiedMacAsset
        self.transferState = transferState
        self.lastTransferError = lastTransferError
        self.isIncomplete = isIncomplete
        self.isQuarantined = isQuarantined
        self.updatedAt = updatedAt
    }
}

public enum ScarecrowRecordingResolver {
    public static func resolve(_ record: ScarecrowRecordingLibraryRecord) -> ScarecrowRecordingResolvedState {
        let location: ScarecrowRecordingLocation
        switch (record.hasVerifiedIPhoneAsset, record.hasVerifiedMacAsset) {
        case (true, true): location = .both
        case (true, false): location = .iPhone
        case (false, true): location = .mac
        case (false, false): location = .unavailable
        }

        let transferBadge: ScarecrowRecordingTransferBadge
        switch record.transferState {
        case .waiting: transferBadge = .readyToSend
        case .sending: transferBadge = .sending
        case .awaitingReceipt: transferBadge = .waitingForMac
        case .sent: transferBadge = record.hasVerifiedMacAsset ? .onMac : .waitingForMac
        case .needsRetry: transferBadge = .needsRetry
        }

        let isUsableLocalAsset = record.audioFileName == "audio.wav" &&
            record.hasVerifiedIPhoneAsset && !record.isIncomplete && !record.isQuarantined
        var actions: Set<ScarecrowRecordingAction> = []
        if !record.isIncomplete && !record.isQuarantined {
            actions.formUnion([.rename, .editDetails])
        }
        if isUsableLocalAsset {
            actions.insert(.shareAudio)
            switch record.transferState {
            case .waiting: actions.insert(.sendToMac)
            case .needsRetry: actions.insert(.retryToMac)
            case .sending, .awaitingReceipt, .sent: break
            }
        }
        return .init(location: location, transferBadge: transferBadge, enabledActions: actions)
    }
}

public actor ScarecrowRecordingLibrary {
    public let libraryDirectory: URL
    private let outboxDirectory: URL?
    private var records: [String: ScarecrowRecordingLibraryRecord] = [:]

    private var assetsDirectory: URL { libraryDirectory.appendingPathComponent("Assets", isDirectory: true) }
    private var journalURL: URL { libraryDirectory.appendingPathComponent("recording_library.json") }

    public init(libraryDirectory: URL, migratingOutboxDirectory outboxDirectory: URL? = nil) {
        self.libraryDirectory = libraryDirectory
        self.outboxDirectory = outboxDirectory
    }

    public func start() throws {
        try FileManager.default.createDirectory(at: assetsDirectory, withIntermediateDirectories: true)
        try loadJournal()
        if let outboxDirectory { try migrateOutboxJournal(at: outboxDirectory) }
        try verifyPersistedAssets()
        try saveJournal()
    }

    @discardableResult
    public func commitLocalRecording(
        sessionID: String,
        createdAt: Date,
        audioSourceURL: URL,
        displayTitle: String? = nil,
        details: String? = nil,
        isIncomplete: Bool = false,
        isQuarantined: Bool = false
    ) throws -> ScarecrowRecordingLibraryRecord {
        _ = try ScarecrowCanonicalSessionID.validate(sessionID)
        let data = try Data(contentsOf: audioSourceURL, options: .mappedIfSafe)
        guard !data.isEmpty else { throw ScarecrowRecordingLibraryError.corruptAsset(sessionID) }
        let digest = Self.sha256(data)
        let recordDirectory = assetsDirectory.appendingPathComponent(sessionID, isDirectory: true)
        try FileManager.default.createDirectory(at: recordDirectory, withIntermediateDirectories: true)
        let targetURL = recordDirectory.appendingPathComponent("audio.wav")

        if let existing = records[sessionID] {
            guard existing.audioSHA256 == digest, existing.audioByteCount == Int64(data.count) else {
                throw ScarecrowRecordingLibraryError.corruptAsset(sessionID)
            }
            if !FileManager.default.fileExists(atPath: targetURL.path) {
                try data.write(to: targetURL, options: .atomic)
            }
            return existing
        }

        try data.write(to: targetURL, options: .atomic)
        var record = ScarecrowRecordingLibraryRecord(
            sessionID: sessionID,
            createdAt: createdAt,
            audioByteCount: Int64(data.count),
            audioSHA256: digest,
            displayTitle: Self.cleaned(displayTitle),
            details: Self.cleaned(details),
            hasVerifiedIPhoneAsset: true,
            isIncomplete: isIncomplete,
            isQuarantined: isQuarantined)
        record.updatedAt = Date()
        records[sessionID] = record
        try saveJournal()
        return record
    }

    public func allRecords() -> [ScarecrowRecordingLibraryRecord] {
        records.values.sorted { $0.createdAt < $1.createdAt }
    }

    public func record(for sessionID: String) -> ScarecrowRecordingLibraryRecord? { records[sessionID] }

    public func rename(sessionID: String, to title: String?) throws {
        guard var record = records[sessionID] else {
            throw ScarecrowRecordingLibraryError.recordingNotFound(sessionID)
        }
        record.displayTitle = Self.cleaned(title)
        record.updatedAt = Date()
        records[sessionID] = record
        try saveJournal()
    }

    public func editDetails(sessionID: String, details: String?) throws {
        guard var record = records[sessionID] else {
            throw ScarecrowRecordingLibraryError.recordingNotFound(sessionID)
        }
        record.details = Self.cleaned(details)
        record.updatedAt = Date()
        records[sessionID] = record
        try saveJournal()
    }

    public func updateTransfer(
        sessionID: String,
        state: ScarecrowRecordingTransferState,
        error: String? = nil
    ) throws {
        guard var record = records[sessionID] else {
            throw ScarecrowRecordingLibraryError.recordingNotFound(sessionID)
        }
        record.transferState = state
        record.lastTransferError = error
        record.updatedAt = Date()
        records[sessionID] = record
        try saveJournal()
    }

    public func acknowledgeMacPresence(sessionID: String) throws {
        guard var record = records[sessionID] else {
            throw ScarecrowRecordingLibraryError.recordingNotFound(sessionID)
        }
        record.hasVerifiedMacAsset = true
        record.transferState = .sent
        record.lastTransferError = nil
        record.updatedAt = Date()
        records[sessionID] = record
        try saveJournal()
    }

    public func validatedAssetURL(for sessionID: String) throws -> URL {
        guard var record = records[sessionID] else {
            throw ScarecrowRecordingLibraryError.recordingNotFound(sessionID)
        }
        guard record.audioFileName == "audio.wav" else {
            record.hasVerifiedIPhoneAsset = false
            record.isQuarantined = true
            records[sessionID] = record
            try saveJournal()
            throw ScarecrowRecordingLibraryError.assetUnavailable(sessionID)
        }
        guard !record.isIncomplete, !record.isQuarantined else {
            throw ScarecrowRecordingLibraryError.assetUnavailable(sessionID)
        }
        let url = assetsDirectory.appendingPathComponent(sessionID, isDirectory: true)
            .appendingPathComponent(record.audioFileName)
        guard let data = try? Data(contentsOf: url, options: .mappedIfSafe),
              Int64(data.count) == record.audioByteCount,
              Self.sha256(data) == record.audioSHA256 else {
            record.hasVerifiedIPhoneAsset = false
            records[sessionID] = record
            try saveJournal()
            throw ScarecrowRecordingLibraryError.assetUnavailable(sessionID)
        }
        return url
    }

    private func loadJournal() throws {
        guard FileManager.default.fileExists(atPath: journalURL.path) else { return }
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601
        let loaded = try decoder.decode([ScarecrowRecordingLibraryRecord].self, from: Data(contentsOf: journalURL))
        records = Dictionary(uniqueKeysWithValues: loaded.map { ($0.sessionID, $0) })
    }

    private func migrateOutboxJournal(at directory: URL) throws {
        let outboxJournal = directory.appendingPathComponent("outbox_journal.json")
        guard FileManager.default.fileExists(atPath: outboxJournal.path) else { return }
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601
        let outboxRecords = try decoder.decode([ScarecrowOutboxRecord].self, from: Data(contentsOf: outboxJournal))
        for source in outboxRecords where records[source.sessionID] == nil {
            guard source.audioFileName == "audio.wav" else {
                records[source.sessionID] = ScarecrowRecordingLibraryRecord(
                    sessionID: source.sessionID,
                    createdAt: source.createdAt,
                    audioByteCount: source.audioByteCount,
                    audioSHA256: source.audioSHA256,
                    hasVerifiedIPhoneAsset: false,
                    hasVerifiedMacAsset: source.state == .acknowledged,
                    transferState: Self.transferState(for: source),
                    lastTransferError: source.lastError,
                    isIncomplete: source.isMarkedIncomplete,
                    isQuarantined: true)
                continue
            }
            let sourceURL = directory.appendingPathComponent(source.sessionID, isDirectory: true)
                .appendingPathComponent(source.audioFileName)
            if FileManager.default.fileExists(atPath: sourceURL.path) {
                _ = try commitLocalRecording(
                    sessionID: source.sessionID,
                    createdAt: source.createdAt,
                    audioSourceURL: sourceURL,
                    isIncomplete: source.isMarkedIncomplete)
            } else {
                records[source.sessionID] = ScarecrowRecordingLibraryRecord(
                    sessionID: source.sessionID,
                    createdAt: source.createdAt,
                    audioFileName: source.audioFileName,
                    audioByteCount: source.audioByteCount,
                    audioSHA256: source.audioSHA256,
                    hasVerifiedIPhoneAsset: false,
                    hasVerifiedMacAsset: source.state == .acknowledged,
                    transferState: Self.transferState(for: source),
                    lastTransferError: source.lastError,
                    isIncomplete: source.isMarkedIncomplete)
            }
            if source.state == .acknowledged { try acknowledgeMacPresence(sessionID: source.sessionID) }
            if source.state == .failed {
                try updateTransfer(sessionID: source.sessionID, state: .needsRetry, error: source.lastError)
            } else if source.state == .publishing {
                try updateTransfer(sessionID: source.sessionID, state: .sending)
            } else if source.state == .published {
                try updateTransfer(sessionID: source.sessionID, state: .awaitingReceipt)
            }
        }
    }

    private func verifyPersistedAssets() throws {
        for (sessionID, var record) in records {
            guard record.audioFileName == "audio.wav" else {
                record.hasVerifiedIPhoneAsset = false
                record.isQuarantined = true
                records[sessionID] = record
                continue
            }
            let url = assetsDirectory.appendingPathComponent(sessionID, isDirectory: true)
                .appendingPathComponent(record.audioFileName)
            if let data = try? Data(contentsOf: url, options: .mappedIfSafe) {
                record.hasVerifiedIPhoneAsset = Int64(data.count) == record.audioByteCount && Self.sha256(data) == record.audioSHA256
            } else {
                record.hasVerifiedIPhoneAsset = false
            }
            records[sessionID] = record
        }
    }

    private func saveJournal() throws {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        encoder.dateEncodingStrategy = .iso8601
        let data = try encoder.encode(allRecords())
        try durableAtomicWrite(data, to: journalURL)
    }

    private func durableAtomicWrite(_ data: Data, to url: URL) throws {
        let directory = url.deletingLastPathComponent()
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let temporaryURL = directory.appendingPathComponent(".\(url.lastPathComponent).\(UUID().uuidString).tmp")
        let descriptor = open(temporaryURL.path, O_WRONLY | O_CREAT | O_EXCL, S_IRUSR | S_IWUSR)
        guard descriptor >= 0 else { throw ScarecrowRecordingLibraryError.storage("could not create journal") }
        var openDescriptor = true
        do {
            try data.withUnsafeBytes { bytes in
                var offset = 0
                while offset < bytes.count {
                    let count = Darwin.write(descriptor, bytes.baseAddress!.advanced(by: offset), bytes.count - offset)
                    guard count > 0 else { throw ScarecrowRecordingLibraryError.storage("could not write journal") }
                    offset += count
                }
            }
            guard fsync(descriptor) == 0, close(descriptor) == 0 else {
                throw ScarecrowRecordingLibraryError.storage("could not sync journal")
            }
            openDescriptor = false
            guard Darwin.rename(temporaryURL.path, url.path) == 0 else {
                throw ScarecrowRecordingLibraryError.storage("could not replace journal")
            }
            let directoryDescriptor = open(directory.path, O_RDONLY | O_DIRECTORY)
            guard directoryDescriptor >= 0 else { throw ScarecrowRecordingLibraryError.storage("could not open library directory") }
            defer { close(directoryDescriptor) }
            guard fsync(directoryDescriptor) == 0 else {
                throw ScarecrowRecordingLibraryError.storage("could not sync library directory")
            }
        } catch {
            if openDescriptor { close(descriptor) }
            try? FileManager.default.removeItem(at: temporaryURL)
            throw error
        }
    }

    private static func transferState(for record: ScarecrowOutboxRecord) -> ScarecrowRecordingTransferState {
        switch record.state {
        case .queued, .staging: return .waiting
        case .publishing: return .sending
        case .published: return .awaitingReceipt
        case .acknowledged: return .sent
        case .failed: return .needsRetry
        }
    }

    private static func sha256(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }

    private static func cleaned(_ value: String?) -> String? {
        guard let value else { return nil }
        let cleaned = value.trimmingCharacters(in: .whitespacesAndNewlines)
        return cleaned.isEmpty ? nil : cleaned
    }
}
