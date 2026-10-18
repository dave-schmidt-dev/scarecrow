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
    case cannotSend = "Can't send"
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
    /// The library-owned canonical event sidecar. A nil triplet is a legacy
    /// audio-only row; a non-nil triplet is an asset delivery must verify.
    public var eventsFileName: String?
    public var eventsByteCount: Int64?
    public var eventsSHA256: String?
    public var displayTitle: String?
    public var details: String?
    public var hasVerifiedIPhoneAsset: Bool
    public var hasVerifiedMacAsset: Bool
    public var transferState: ScarecrowRecordingTransferState
    public var lastTransferError: String?
    public var isIncomplete: Bool
    public var isQuarantined: Bool
    /// A transient filesystem condition, distinct from a permanent content or
    /// metadata conflict in `isQuarantined`.
    public var isEventSidecarUnavailable: Bool
    public var updatedAt: Date

    public init(
        sessionID: String,
        createdAt: Date,
        audioFileName: String = "audio.wav",
        audioByteCount: Int64,
        audioSHA256: String,
        eventsFileName: String? = nil,
        eventsByteCount: Int64? = nil,
        eventsSHA256: String? = nil,
        displayTitle: String? = nil,
        details: String? = nil,
        hasVerifiedIPhoneAsset: Bool,
        hasVerifiedMacAsset: Bool = false,
        transferState: ScarecrowRecordingTransferState = .waiting,
        lastTransferError: String? = nil,
        isIncomplete: Bool = false,
        isQuarantined: Bool = false,
        isEventSidecarUnavailable: Bool = false,
        updatedAt: Date = Date()
    ) {
        id = sessionID
        self.sessionID = sessionID
        self.createdAt = createdAt
        self.audioFileName = audioFileName
        self.audioByteCount = audioByteCount
        self.audioSHA256 = audioSHA256
        self.eventsFileName = eventsFileName
        self.eventsByteCount = eventsByteCount
        self.eventsSHA256 = eventsSHA256
        self.displayTitle = displayTitle
        self.details = details
        self.hasVerifiedIPhoneAsset = hasVerifiedIPhoneAsset
        self.hasVerifiedMacAsset = hasVerifiedMacAsset
        self.transferState = transferState
        self.lastTransferError = lastTransferError
        self.isIncomplete = isIncomplete
        self.isQuarantined = isQuarantined
        self.isEventSidecarUnavailable = isEventSidecarUnavailable
        self.updatedAt = updatedAt
    }

    private enum CodingKeys: String, CodingKey {
        case id, sessionID, createdAt, audioFileName, audioByteCount, audioSHA256
        case eventsFileName, eventsByteCount, eventsSHA256
        case displayTitle, details, hasVerifiedIPhoneAsset, hasVerifiedMacAsset
        case transferState, lastTransferError, isIncomplete, isQuarantined
        case isEventSidecarUnavailable, updatedAt
    }

    public init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        id = try container.decode(String.self, forKey: .id)
        sessionID = try container.decode(String.self, forKey: .sessionID)
        createdAt = try container.decode(Date.self, forKey: .createdAt)
        audioFileName = try container.decode(String.self, forKey: .audioFileName)
        audioByteCount = try container.decode(Int64.self, forKey: .audioByteCount)
        audioSHA256 = try container.decode(String.self, forKey: .audioSHA256)
        eventsFileName = try container.decodeIfPresent(String.self, forKey: .eventsFileName)
        eventsByteCount = try container.decodeIfPresent(Int64.self, forKey: .eventsByteCount)
        eventsSHA256 = try container.decodeIfPresent(String.self, forKey: .eventsSHA256)
        displayTitle = try container.decodeIfPresent(String.self, forKey: .displayTitle)
        details = try container.decodeIfPresent(String.self, forKey: .details)
        hasVerifiedIPhoneAsset = try container.decode(Bool.self, forKey: .hasVerifiedIPhoneAsset)
        hasVerifiedMacAsset = try container.decode(Bool.self, forKey: .hasVerifiedMacAsset)
        transferState = try container.decode(ScarecrowRecordingTransferState.self, forKey: .transferState)
        lastTransferError = try container.decodeIfPresent(String.self, forKey: .lastTransferError)
        isIncomplete = try container.decode(Bool.self, forKey: .isIncomplete)
        isQuarantined = try container.decode(Bool.self, forKey: .isQuarantined)
        isEventSidecarUnavailable = try container.decodeIfPresent(Bool.self, forKey: .isEventSidecarUnavailable) ?? false
        updatedAt = try container.decode(Date.self, forKey: .updatedAt)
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
        case .needsRetry: transferBadge = record.isQuarantined && !record.hasVerifiedMacAsset
            ? .cannotSend : .needsRetry
        }

        // A quarantined row cannot be delivered, but its verified local audio
        // can still be shared and its metadata edited.
        let isShareableLocalAsset = record.audioFileName == "audio.wav" &&
            record.hasVerifiedIPhoneAsset && !record.isIncomplete
        let isDeliveryEligible = isShareableLocalAsset && !record.isQuarantined &&
            !record.isEventSidecarUnavailable && !record.hasVerifiedMacAsset
        var actions: Set<ScarecrowRecordingAction> = []
        if !record.isIncomplete {
            actions.formUnion([.rename, .editDetails])
        }
        if isShareableLocalAsset {
            actions.insert(.shareAudio)
        }
        if isDeliveryEligible {
            switch record.transferState {
            case .waiting: actions.insert(.sendToMac)
            case .needsRetry, .awaitingReceipt, .sending: actions.insert(.retryToMac)
            case .sent: actions.insert(.retryToMac)
            }
        }
        return .init(location: location, transferBadge: transferBadge, enabledActions: actions)
    }
}

public actor ScarecrowRecordingLibrary {
    public let libraryDirectory: URL
    private let outboxDirectory: URL?
    private let durability: ScarecrowRecordingDurability
    private var records: [String: ScarecrowRecordingLibraryRecord] = [:]

    private var assetsDirectory: URL { libraryDirectory.appendingPathComponent("Assets", isDirectory: true) }
    private var journalURL: URL { libraryDirectory.appendingPathComponent("recording_library.json") }

    public init(libraryDirectory: URL, migratingOutboxDirectory outboxDirectory: URL? = nil,
                durability: ScarecrowRecordingDurability = .init()) {
        self.libraryDirectory = libraryDirectory
        self.outboxDirectory = outboxDirectory
        self.durability = durability
    }

    public func start() throws {
        try FileManager.default.createDirectory(at: assetsDirectory, withIntermediateDirectories: true)
        try loadJournal()
        if let outboxDirectory { try migrateOutboxJournal(at: outboxDirectory) }
        releaseLegacyPhoneSideQuarantines()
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
        isQuarantined: Bool = false,
        eventsAsset: ScarecrowEventsAsset? = nil
    ) throws -> ScarecrowRecordingLibraryRecord {
        _ = try ScarecrowCanonicalSessionID.validate(sessionID)
        let data = try Data(contentsOf: audioSourceURL, options: .mappedIfSafe)
        guard !data.isEmpty else { throw ScarecrowRecordingLibraryError.corruptAsset(sessionID) }
        let digest = Self.sha256(data)
        let recordDirectory = assetsDirectory.appendingPathComponent(sessionID, isDirectory: true)
        try FileManager.default.createDirectory(at: recordDirectory, withIntermediateDirectories: true)
        let targetURL = recordDirectory.appendingPathComponent("audio.wav")
        let eventData = try eventsAsset?.canonicalJSONLData()
        let eventDigest = eventData.map(Self.sha256)

        let previousRecord = records[sessionID]
        if var existing = records[sessionID] {
            guard existing.audioSHA256 == digest, existing.audioByteCount == Int64(data.count) else {
                throw ScarecrowRecordingLibraryError.corruptAsset(sessionID)
            }
            if !FileManager.default.fileExists(atPath: targetURL.path) {
                try durability.write(data, to: targetURL)
            }
            if let eventData, let eventDigest {
                try attachEventSidecar(
                    data: eventData,
                    digest: eventDigest,
                    to: &existing,
                    sessionID: sessionID,
                    directory: recordDirectory)
                records[sessionID] = existing
                do { try saveJournal() } catch {
                    records[sessionID] = previousRecord
                    throw error
                }
            } else {
                try saveJournal()
            }
            return existing
        }

        try durability.write(data, to: targetURL)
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
        if let eventData, let eventDigest {
            try attachEventSidecar(
                data: eventData,
                digest: eventDigest,
                to: &record,
                sessionID: sessionID,
                directory: recordDirectory)
        }
        record.updatedAt = Date()
        records[sessionID] = record
        do { try saveJournal() } catch {
            records[sessionID] = previousRecord
            throw error
        }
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

    /// Preserve local bytes but remove every delivery retry route after the
    /// paired Mac has durably classified the package content as invalid.
    public func markTerminalDeliveryFailure(sessionID: String, error: String) throws {
        guard var record = records[sessionID] else {
            throw ScarecrowRecordingLibraryError.recordingNotFound(sessionID)
        }
        record.transferState = .needsRetry
        record.lastTransferError = error
        record.isQuarantined = true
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

    /// The delivery and enrollment asset. Quarantined rows are refused.
    public func validatedAssetURL(for sessionID: String) throws -> URL {
        try verifiedAudioURL(for: sessionID, allowsQuarantined: false)
    }

    /// The share-sheet asset. A quarantined row's audio is still byte-checked
    /// against the journal; only the delivery block is ignored.
    public func shareableAssetURL(for sessionID: String) throws -> URL {
        try verifiedAudioURL(for: sessionID, allowsQuarantined: true)
    }

    private func verifiedAudioURL(for sessionID: String, allowsQuarantined: Bool) throws -> URL {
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
        guard !record.isIncomplete, allowsQuarantined || !record.isQuarantined else {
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

    /// Returns the exact library-owned sidecar when this row expects one. A
    /// legacy audio-only row returns nil and remains readable. The outbox must
    /// stage this URL as-is; it must not re-materialize event bytes.
    public func validatedEventSidecarURL(for sessionID: String) throws -> URL? {
        guard var record = records[sessionID] else {
            throw ScarecrowRecordingLibraryError.recordingNotFound(sessionID)
        }
        guard !record.isQuarantined else {
            throw ScarecrowRecordingLibraryError.assetUnavailable(sessionID)
        }
        guard record.hasExpectedEventSidecar else { return nil }
        guard record.hasValidEventSidecarMetadata else {
            record.isQuarantined = true
            record.isEventSidecarUnavailable = false
            records[sessionID] = record
            try saveJournal()
            throw ScarecrowRecordingLibraryError.assetUnavailable(sessionID)
        }
        let url = eventSidecarURL(for: sessionID)
        guard Self.matchesExpectedEventSidecar(dataAt: url, record: record) else {
            record.isEventSidecarUnavailable = true
            records[sessionID] = record
            try saveJournal()
            throw ScarecrowRecordingLibraryError.assetUnavailable(sessionID)
        }
        if record.isEventSidecarUnavailable {
            record.isEventSidecarUnavailable = false
            records[sessionID] = record
            try saveJournal()
        }
        return url
    }

    /// Rechecks only rows previously marked temporarily unavailable. File IO is
    /// performed in a detached task so catalog refresh never blocks this actor,
    /// and it deliberately does not touch audio assets.
    public func refreshUnavailableEventSidecars() async throws {
        let candidates = records.values.compactMap { record -> EventSidecarCheck? in
            guard record.isEventSidecarUnavailable, !record.isQuarantined,
                  record.hasValidEventSidecarMetadata else { return nil }
            return .init(sessionID: record.sessionID, url: eventSidecarURL(for: record.sessionID), record: record)
        }
        guard !candidates.isEmpty else { return }
        let results = await Task.detached(priority: .utility) {
            candidates.map { check in
                (check.sessionID, Self.matchesExpectedEventSidecar(dataAt: check.url, record: check.record))
            }
        }.value
        var changed = false
        for (sessionID, isVerified) in results where isVerified {
            guard var record = records[sessionID], record.isEventSidecarUnavailable else { continue }
            record.isEventSidecarUnavailable = false
            record.updatedAt = Date()
            records[sessionID] = record
            changed = true
        }
        if changed { try saveJournal() }
    }

    /// Earlier builds quarantined a row when a phone-side integrity or receipt
    /// check failed, although the Mac never rejected it. Those rows are
    /// recognizable only by the persisted error text, which comes from the same
    /// error descriptions. Asset and sidecar checks still run after this.
    private func releaseLegacyPhoneSideQuarantines() {
        let integrity = ScarecrowNearbyError.integrityMismatch.localizedDescription
        let receipt = ScarecrowNearbyError.receiptInvalid("").localizedDescription
        for (sessionID, record) in records where record.isQuarantined &&
            !record.hasVerifiedMacAsset && record.transferState == .needsRetry {
            guard let error = record.lastTransferError,
                  error == integrity || error.hasPrefix(receipt) else { continue }
            var released = record
            released.isQuarantined = false
            released.updatedAt = Date()
            records[sessionID] = released
        }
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
        for source in outboxRecords {
            if let existing = records[source.sessionID] {
                try adoptVerifiedOutboxEventSidecar(source, existing: existing, from: directory)
                continue
            }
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
                    isIncomplete: source.isMarkedIncomplete,
                    eventsAsset: nil)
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
            if let created = records[source.sessionID] {
                try adoptVerifiedOutboxEventSidecar(source, existing: created, from: directory)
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
            if record.hasExpectedEventSidecar {
                if record.hasValidEventSidecarMetadata {
                    record.isEventSidecarUnavailable = !Self.matchesExpectedEventSidecar(
                        dataAt: eventSidecarURL(for: sessionID), record: record)
                } else {
                    record.isQuarantined = true
                    record.isEventSidecarUnavailable = false
                }
            } else {
                record.isEventSidecarUnavailable = false
            }
            records[sessionID] = record
        }
    }

    private struct EventSidecarCheck: Sendable {
        let sessionID: String
        let url: URL
        let record: ScarecrowRecordingLibraryRecord
    }

    private func eventSidecarURL(for sessionID: String) -> URL {
        assetsDirectory.appendingPathComponent(sessionID, isDirectory: true)
            .appendingPathComponent("iphone_events.jsonl")
    }

    private func attachEventSidecar(
        data: Data,
        digest: String,
        to record: inout ScarecrowRecordingLibraryRecord,
        sessionID: String,
        directory: URL
    ) throws {
        let expectedCount = Int64(data.count)
        if record.hasExpectedEventSidecar {
            guard record.hasValidEventSidecarMetadata,
                  record.eventsByteCount == expectedCount,
                  record.eventsSHA256 == digest else {
                throw ScarecrowRecordingLibraryError.corruptAsset(sessionID)
            }
            let existingURL = directory.appendingPathComponent("iphone_events.jsonl")
            guard Self.matchesExpectedEventSidecar(dataAt: existingURL, record: record) else {
                record.isEventSidecarUnavailable = true
                throw ScarecrowRecordingLibraryError.assetUnavailable(sessionID)
            }
            return
        }
        let targetURL = directory.appendingPathComponent("iphone_events.jsonl")
        try durability.write(data, to: targetURL)
        record.eventsFileName = "iphone_events.jsonl"
        record.eventsByteCount = expectedCount
        record.eventsSHA256 = digest
        guard Self.matchesExpectedEventSidecar(dataAt: targetURL, record: record) else {
            record.eventsFileName = nil
            record.eventsByteCount = nil
            record.eventsSHA256 = nil
            throw ScarecrowRecordingLibraryError.corruptAsset(sessionID)
        }
        record.isEventSidecarUnavailable = false
    }

    /// Adds raw legacy outbox bytes only when the library row is absent of
    /// sidecar metadata and its independent audio identity agrees. A populated
    /// library sidecar is authoritative and is never replaced by staging.
    private func adoptVerifiedOutboxEventSidecar(
        _ source: ScarecrowOutboxRecord,
        existing: ScarecrowRecordingLibraryRecord,
        from directory: URL
    ) throws {
        guard !existing.isQuarantined,
              source.eventsFileName == "iphone_events.jsonl",
              let expectedCount = source.eventsByteCount,
              let expectedDigest = source.eventsSHA256,
              existing.audioByteCount == source.audioByteCount,
              existing.audioSHA256 == source.audioSHA256 else { return }
        let sourceURL = directory.appendingPathComponent(source.sessionID, isDirectory: true)
            .appendingPathComponent("iphone_events.jsonl")
        guard let bytes = try? Data(contentsOf: sourceURL, options: .mappedIfSafe),
              Self.matches(data: bytes, byteCount: expectedCount, sha256: expectedDigest) else { return }
        if existing.hasExpectedEventSidecar {
            guard existing.eventsByteCount == expectedCount,
                  existing.eventsSHA256 == expectedDigest else {
                var quarantined = existing
                quarantined.isQuarantined = true
                quarantined.isEventSidecarUnavailable = false
                quarantined.updatedAt = Date()
                records[source.sessionID] = quarantined
                return
            }
            return
        }
        let targetURL = eventSidecarURL(for: source.sessionID)
        try FileManager.default.createDirectory(at: targetURL.deletingLastPathComponent(), withIntermediateDirectories: true)
        guard !FileManager.default.fileExists(atPath: targetURL.path) else { return }
        try durability.write(bytes, to: targetURL)
        var adopted = existing
        adopted.eventsFileName = "iphone_events.jsonl"
        adopted.eventsByteCount = expectedCount
        adopted.eventsSHA256 = expectedDigest
        adopted.isEventSidecarUnavailable = false
        adopted.updatedAt = Date()
        records[source.sessionID] = adopted
    }

    private func saveJournal() throws {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        encoder.dateEncodingStrategy = .iso8601
        let data = try encoder.encode(allRecords())
        try durability.write(data, to: journalURL)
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

    private static func matchesExpectedEventSidecar(
        dataAt url: URL,
        record: ScarecrowRecordingLibraryRecord
    ) -> Bool {
        guard let byteCount = record.eventsByteCount, let digest = record.eventsSHA256,
              let data = try? Data(contentsOf: url, options: .mappedIfSafe) else { return false }
        return matches(data: data, byteCount: byteCount, sha256: digest)
    }

    private static func matches(data: Data, byteCount: Int64, sha256: String) -> Bool {
        Int64(data.count) == byteCount && Self.sha256(data) == sha256
    }

    private static func cleaned(_ value: String?) -> String? {
        guard let value else { return nil }
        let cleaned = value.trimmingCharacters(in: .whitespacesAndNewlines)
        return cleaned.isEmpty ? nil : cleaned
    }
}

private extension ScarecrowRecordingLibraryRecord {
    var hasExpectedEventSidecar: Bool {
        eventsFileName != nil || eventsByteCount != nil || eventsSHA256 != nil
    }

    var hasValidEventSidecarMetadata: Bool {
        eventsFileName == "iphone_events.jsonl" &&
            eventsByteCount != nil &&
            eventsByteCount! >= 0 &&
            eventsSHA256?.count == 64 &&
            eventsSHA256?.allSatisfy(\.isHexDigit) == true
    }
}
