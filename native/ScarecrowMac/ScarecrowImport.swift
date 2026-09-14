import CloudKit
import CryptoKit
import Darwin
import Foundation
import ScarecrowShared

public enum ScarecrowMacImportDisposition: String, Codable, Equatable, Sendable {
    case imported
    case duplicate
    case quarantined
    case ignoredAcknowledgement
    case notedDeletion
    case ignoredUnknown

    public var isTerminal: Bool { true }
}

public enum ScarecrowMacZoneChange: Sendable {
    case package(CKRecord)
    case acknowledgement(CKRecord)
    case deletion(CKRecord.ID)
    case unknown(CKRecord)

    public var recordName: String {
        switch self {
        case .package(let record), .acknowledgement(let record), .unknown(let record):
            return record.recordID.recordName
        case .deletion(let recordID):
            return recordID.recordName
        }
    }

    public static func classify(record: CKRecord) -> Self {
        switch record.recordType {
        case ScarecrowRecordType.sessionManifest.rawValue,
             ScarecrowRecordType.sessionChunk.rawValue,
             ScarecrowRecordType.sessionEvents.rawValue:
            return .package(record)
        case ScarecrowRecordType.sessionAck.rawValue:
            return .acknowledgement(record)
        default:
            return .unknown(record)
        }
    }
}

public protocol ScarecrowMacImportReceiving: Sendable {
    /// Returns a terminal disposition for every package record supplied.
    func receive(
        packageRecords: [CKRecord],
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws -> [String: ScarecrowMacImportDisposition]
}

public protocol ScarecrowMacDispositionStoring: Sendable {
    func save(_ disposition: ScarecrowMacImportDisposition, recordName: String) async throws
}

public actor ScarecrowMacFileDispositionStore: ScarecrowMacDispositionStoring {
    private let fileURL: URL
    private var values: [String: ScarecrowMacImportDisposition]

    public init(fileURL: URL) {
        self.fileURL = fileURL
        self.values = (try? Data(contentsOf: fileURL))
            .flatMap { try? JSONDecoder().decode([String: ScarecrowMacImportDisposition].self, from: $0) }
            ?? [:]
    }

    public func save(
        _ disposition: ScarecrowMacImportDisposition,
        recordName: String
    ) async throws {
        values[recordName] = disposition
        try FileManager.default.createDirectory(
            at: fileURL.deletingLastPathComponent(),
            withIntermediateDirectories: true
        )
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        try encoder.encode(values).write(to: fileURL, options: .atomic)
    }
}

/// Token-driven zone consumer. The cursor is saved last, after every returned
/// changed/deleted record has a durable terminal disposition.
public struct ScarecrowMacZoneSync: Sendable {
    private let transport: any ScarecrowCloudTransport
    private let cursorStore: any ScarecrowCursorStore
    private let receiver: any ScarecrowMacImportReceiving
    private let dispositions: any ScarecrowMacDispositionStoring
    private let zoneID: CKRecordZone.ID

    public init(
        transport: any ScarecrowCloudTransport,
        cursorStore: any ScarecrowCursorStore,
        receiver: any ScarecrowMacImportReceiving,
        dispositions: any ScarecrowMacDispositionStoring,
        zoneID: CKRecordZone.ID = ScarecrowZoneConfig.defaultZoneID
    ) {
        self.transport = transport
        self.cursorStore = cursorStore
        self.receiver = receiver
        self.dispositions = dispositions
        self.zoneID = zoneID
    }

    public func consumeUnseenChanges(
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws -> [String: ScarecrowMacImportDisposition] {
        onProgress(.init(phase: .fetchingChanges, message: "Checking iCloud for recordings", fraction: 0.05))
        var token = try await cursorStore.loadToken(for: zoneID)
        var records: [CKRecord] = []
        var deletions: [CKRecord.ID] = []
        var finalToken = token
        var moreComing = true

        while moreComing {
            let result: ScarecrowZoneChangesResult
            do {
                result = try await transport.fetchZoneChanges(zoneID: zoneID, since: token)
            } catch ScarecrowCloudError.changeTokenExpired {
                try await cursorStore.resetToken(for: zoneID)
                token = nil
                records.removeAll()
                deletions.removeAll()
                result = try await transport.fetchZoneChanges(zoneID: zoneID, since: nil)
            }
            records.append(contentsOf: result.changedRecords)
            deletions.append(contentsOf: result.deletedRecordIDs)
            token = result.serverChangeToken
            finalToken = result.serverChangeToken
            moreComing = result.moreComing
        }

        let changes = records.map(ScarecrowMacZoneChange.classify)
            + deletions.map(ScarecrowMacZoneChange.deletion)
        let packageRecords = changes.compactMap { change -> CKRecord? in
            if case .package(let record) = change { return record }
            return nil
        }
        let imported = try await receiver.receive(
            packageRecords: packageRecords,
            onProgress: onProgress
        )

        var terminal: [String: ScarecrowMacImportDisposition] = [:]
        for change in changes {
            let disposition: ScarecrowMacImportDisposition
            switch change {
            case .package:
                guard let received = imported[change.recordName], received.isTerminal else {
                    throw ScarecrowCloudError.invalidRecord(
                        "package change lacks durable terminal disposition: \(change.recordName)"
                    )
                }
                disposition = received
            case .acknowledgement:
                disposition = .ignoredAcknowledgement
            case .deletion:
                disposition = .notedDeletion
            case .unknown:
                disposition = .ignoredUnknown
            }
            try await dispositions.save(disposition, recordName: change.recordName)
            terminal[change.recordName] = disposition
        }

        // Cursor commit is deliberately last. A thrown receiver or disposition
        // write replays this page instead of losing a package.
        try await cursorStore.saveToken(finalToken, for: zoneID)
        onProgress(.init(phase: .complete, message: "iCloud recordings are current", fraction: 1))
        return terminal
    }
}

public actor ScarecrowMacImportScheduler {
    public typealias Now = @Sendable () -> Date
    private let sync: ScarecrowMacZoneSync
    private let foregroundInterval: TimeInterval
    private let now: Now
    private var lastForegroundSync: Date?
    private var running = false

    public init(
        sync: ScarecrowMacZoneSync,
        foregroundInterval: TimeInterval = 30,
        now: @escaping Now = Date.init
    ) {
        self.sync = sync
        self.foregroundInterval = max(1, foregroundInterval)
        self.now = now
    }

    public func launch(
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws {
        try await run(onProgress: onProgress)
    }

    public func cloudKitNotification(
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws {
        try await run(onProgress: onProgress)
    }

    public func foregroundRefresh(
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws {
        let current = now()
        if let lastForegroundSync,
           current.timeIntervalSince(lastForegroundSync) < foregroundInterval {
            return
        }
        lastForegroundSync = current
        try await run(onProgress: onProgress)
    }

    private func run(
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws {
        guard !running else { return }
        running = true
        defer { running = false }
        _ = try await sync.consumeUnseenChanges(onProgress: onProgress)
    }
}

private struct ScarecrowMacImportIndexEntry: Codable, Equatable {
    let audioSHA256: String
    let audioBytes: Int64
    let directory: String
    let eventsSHA256: String?
    let eventsBytes: Int64?
    let manifestDigest: String

    private enum CodingKeys: String, CodingKey {
        case audioSHA256 = "audio_sha256"
        case audioBytes = "audio_bytes"
        case directory
        case eventsSHA256 = "events_sha256"
        case eventsBytes = "events_bytes"
        case manifestDigest = "manifest_digest"
    }

    private enum LegacyCodingKeys: String, CodingKey {
        case audioSHA256
        case audioBytes
        case directory
        case eventsSHA256
        case eventsBytes
        case manifestDigest
    }

    init(
        audioSHA256: String,
        audioBytes: Int64,
        directory: String,
        eventsSHA256: String?,
        eventsBytes: Int64?,
        manifestDigest: String
    ) {
        self.audioSHA256 = audioSHA256
        self.audioBytes = audioBytes
        self.directory = directory
        self.eventsSHA256 = eventsSHA256
        self.eventsBytes = eventsBytes
        self.manifestDigest = manifestDigest
    }

    init(from decoder: Decoder) throws {
        if let canonical = try? decoder.container(keyedBy: CodingKeys.self),
           let audioSHA256 = try? canonical.decode(String.self, forKey: .audioSHA256),
           let audioBytes = try? canonical.decode(Int64.self, forKey: .audioBytes),
           let directory = try? canonical.decode(String.self, forKey: .directory),
           let manifestDigest = try? canonical.decode(String.self, forKey: .manifestDigest) {
            self.init(
                audioSHA256: audioSHA256,
                audioBytes: audioBytes,
                directory: directory,
                eventsSHA256: try canonical.decodeIfPresent(String.self, forKey: .eventsSHA256),
                eventsBytes: try canonical.decodeIfPresent(Int64.self, forKey: .eventsBytes),
                manifestDigest: manifestDigest)
            return
        }

        let legacy = try decoder.container(keyedBy: LegacyCodingKeys.self)
        self.init(
            audioSHA256: try legacy.decode(String.self, forKey: .audioSHA256),
            audioBytes: try legacy.decode(Int64.self, forKey: .audioBytes),
            directory: try legacy.decode(String.self, forKey: .directory),
            eventsSHA256: try legacy.decodeIfPresent(String.self, forKey: .eventsSHA256),
            eventsBytes: try legacy.decodeIfPresent(Int64.self, forKey: .eventsBytes),
            manifestDigest: try legacy.decode(String.self, forKey: .manifestDigest))
    }

    func matches(document: SessionManifestDocument, manifestDigest: String) -> Bool {
        self.manifestDigest == manifestDigest
            && audioSHA256 == document.chunkSHA256
            && audioBytes == document.chunkBytes
            && eventsSHA256 == document.eventsSHA256
            && eventsBytes == document.eventsBytes
    }
}

private struct ScarecrowMacImportIndex {
    var entries: [String: ScarecrowMacImportIndexEntry]
    /// JSON objects that could not be decoded into the typed index entry.
    /// They remain durable across a read-modify-write so a bad row is never
    /// silently erased while another recording is imported.
    var preservedValues: [String: Data]

    subscript(sessionID: String) -> ScarecrowMacImportIndexEntry? {
        get { entries[sessionID] }
        set { entries[sessionID] = newValue }
    }
}

private func decodeMacImportIndex(_ data: Data) throws -> ScarecrowMacImportIndex {
    guard let object = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
        throw ScarecrowCloudError.invalidRecord("native import index root is not an object")
    }
    let decoder = JSONDecoder()
    var decoded: [String: ScarecrowMacImportIndexEntry] = [:]
    var preservedValues: [String: Data] = [:]
    for (sessionID, value) in object {
        do {
            let entryData = try JSONSerialization.data(withJSONObject: value)
            decoded[sessionID] = try decoder.decode(ScarecrowMacImportIndexEntry.self, from: entryData)
        } catch {
            if let entryData = try? JSONSerialization.data(
                withJSONObject: value,
                options: [.sortedKeys, .withoutEscapingSlashes]) {
                preservedValues[sessionID] = entryData
            }
            ScarecrowLog.shared.warning(
                ScarecrowLogCategory.importer,
                "Skipping unreadable native import index entry for \(sessionID)")
        }
    }
    return .init(entries: decoded, preservedValues: preservedValues)
}

private struct ScarecrowNativeImportMarker {
    let data: Data
    let token: String
}

/// Flushes import bytes and directory metadata before CloudKit acknowledgement.
public protocol ScarecrowMacImportDurability: Sendable {
    func synchronizeFile(at url: URL) throws
    func synchronizeDirectory(at url: URL) throws
}

public struct ScarecrowMacPOSIXImportDurability: ScarecrowMacImportDurability {
    public init() {}

    public func synchronizeFile(at url: URL) throws {
        try synchronize(at: url)
    }

    public func synchronizeDirectory(at url: URL) throws {
        try synchronize(at: url)
    }

    private func synchronize(at url: URL) throws {
        let descriptor = Darwin.open(url.path, O_RDONLY | O_CLOEXEC)
        guard descriptor >= 0 else { throw posixError(for: url) }
        defer { Darwin.close(descriptor) }
        guard Darwin.fsync(descriptor) == 0 else { throw posixError(for: url) }
    }

    private func posixError(for url: URL) -> NSError {
        NSError(
            domain: NSPOSIXErrorDomain,
            code: Int(errno),
            userInfo: [NSFilePathErrorKey: url.path]
        )
    }
}

public struct ScarecrowMacCanonicalPackage: Sendable {
    public let document: SessionManifestDocument
    public let manifestDigest: String
    public let audioData: Data
    public let eventsData: Data?

    public init(
        document: SessionManifestDocument,
        manifestDigest: String,
        audioData: Data,
        eventsData: Data?
    ) {
        self.document = document
        self.manifestDigest = manifestDigest
        self.audioData = audioData
        self.eventsData = eventsData
    }
}

public struct ScarecrowMacCanonicalStagedPackage: Sendable {
    public let document: SessionManifestDocument
    public let manifestDigest: String
    public let audioURL: URL
    public let eventsURL: URL?

    public init(document: SessionManifestDocument, manifestDigest: String, audioURL: URL, eventsURL: URL?) {
        self.document = document
        self.manifestDigest = manifestDigest
        self.audioURL = audioURL
        self.eventsURL = eventsURL
    }
}

public struct ScarecrowMacCanonicalCommitResult: Sendable {
    public let disposition: ScarecrowMacImportDisposition
    public let receipt: PhoneImportReceipt?
    public let receiptURL: URL?
}

/// Transport-neutral durable commit. It performs no CloudKit operation and
/// returns the stored exact receipt for duplicate package delivery.
public actor ScarecrowMacCanonicalCommitter {
    private let recordingsDirectory: URL
    private let durability: any ScarecrowMacImportDurability
    private let testingBeforeVerifiedCopy: (@Sendable () throws -> Void)?

    public init(
        recordingsDirectory: URL,
        durability: any ScarecrowMacImportDurability = ScarecrowMacPOSIXImportDurability()
    ) {
        self.recordingsDirectory = recordingsDirectory
        self.durability = durability
        self.testingBeforeVerifiedCopy = nil
    }

    @_spi(Testing) public init(
        recordingsDirectory: URL,
        durability: any ScarecrowMacImportDurability = ScarecrowMacPOSIXImportDurability(),
        _testingBeforeVerifiedCopy: @escaping @Sendable () throws -> Void
    ) {
        self.recordingsDirectory = recordingsDirectory
        self.durability = durability
        self.testingBeforeVerifiedCopy = _testingBeforeVerifiedCopy
    }

    public func createNearbyStagingDirectory() throws -> URL {
        try FileManager.default.createDirectory(at: recordingsDirectory, withIntermediateDirectories: true)
        guard isDirectoryWithoutFollowingSymlinks(recordingsDirectory) else {
            throw ScarecrowNearbyError.integrityMismatch
        }
        let root = recordingsDirectory.appendingPathComponent(".nearby-transfer-staging", isDirectory: true)
        if FileManager.default.fileExists(atPath: root.path) {
            guard isDirectoryWithoutFollowingSymlinks(root) else {
                throw ScarecrowNearbyError.integrityMismatch
            }
        } else {
            try FileManager.default.createDirectory(at: root, withIntermediateDirectories: false)
        }
        let stage = root.appendingPathComponent(UUID().uuidString.lowercased(), isDirectory: true)
        try FileManager.default.createDirectory(at: stage, withIntermediateDirectories: false)
        guard isDirectoryWithoutFollowingSymlinks(stage) else {
            throw ScarecrowNearbyError.integrityMismatch
        }
        return stage
    }

    public func commit(
        _ package: ScarecrowMacCanonicalPackage,
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) throws -> ScarecrowMacCanonicalCommitResult {
        let transferStage = recordingsDirectory.appendingPathComponent(".native-import-staging", isDirectory: true)
            .appendingPathComponent("data-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: transferStage, withIntermediateDirectories: true)
        let audioURL = transferStage.appendingPathComponent("audio.wav")
        let eventsURL = transferStage.appendingPathComponent("iphone_events.jsonl")
        do {
            try package.audioData.write(to: audioURL, options: .atomic)
            if let data = package.eventsData { try data.write(to: eventsURL, options: .atomic) }
            let result = try commitStaged(
                .init(
                    document: package.document,
                    manifestDigest: package.manifestDigest,
                    audioURL: audioURL,
                    eventsURL: package.eventsData == nil ? nil : eventsURL),
                onProgress: onProgress)
            try? FileManager.default.removeItem(at: transferStage)
            return result
        } catch {
            try? FileManager.default.removeItem(at: transferStage)
            throw error
        }
    }

    public func commitStaged(
        _ package: ScarecrowMacCanonicalStagedPackage,
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) throws -> ScarecrowMacCanonicalCommitResult {
        let document = package.document
        _ = try ScarecrowCanonicalSessionID.validate(document.sessionID)
        guard try document.validatedManifestDigest() == package.manifestDigest else {
            throw ScarecrowNearbyError.integrityMismatch
        }
        try validateFile(package.audioURL, bytes: document.chunkBytes, digest: document.chunkSHA256)
        var eventCounts: [String: Int] = [:]
        if let expectedBytes = document.eventsBytes, let expectedDigest = document.eventsSHA256 {
            guard expectedBytes <= ScarecrowNearbyConstants.maximumEventsBytes,
                  let eventsURL = package.eventsURL else { throw ScarecrowNearbyError.integrityMismatch }
            try validateFile(eventsURL, bytes: expectedBytes, digest: expectedDigest)
            let eventsData = try Data(contentsOf: eventsURL, options: .mappedIfSafe)
            eventCounts = try ScarecrowEventsAsset.decodeCanonicalJSONL(eventsData).eventCounts()
        } else if package.eventsURL != nil {
            throw ScarecrowNearbyError.integrityMismatch
        }

        try FileManager.default.createDirectory(at: recordingsDirectory, withIntermediateDirectories: true)
        let indexURL = recordingsDirectory.appendingPathComponent(".native-import-index.json")
        var index = try readIndex(indexURL)
        if let prior = index[document.sessionID] {
            guard prior.matches(document: document, manifestDigest: package.manifestDigest) else {
                return .init(disposition: .quarantined, receipt: nil, receiptURL: nil)
            }
            let directory = recordingsDirectory.appendingPathComponent(prior.directory, isDirectory: true)
            guard let receipt = try verifiedReceipt(
                directory: directory,
                document: document,
                manifestDigest: package.manifestDigest) else {
                return .init(disposition: .quarantined, receipt: nil, receiptURL: nil)
            }
            try synchronizeCanonicalDirectory(directory)
            try durability.synchronizeFile(at: indexURL)
            try durability.synchronizeDirectory(at: recordingsDirectory)
            return .init(
                disposition: .duplicate,
                receipt: receipt,
                receiptURL: directory.appendingPathComponent("phone_import.json"))
        }

        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.dateFormat = "yyyy-MM-dd_HH-mm-ss'_phone'"
        let destination = recordingsDirectory.appendingPathComponent(
            formatter.string(from: document.createdAt), isDirectory: true)
        if FileManager.default.fileExists(atPath: destination.path) {
            if let receipt = try verifiedReceipt(
                directory: destination,
                document: document,
                manifestDigest: package.manifestDigest
            ) {
                index[document.sessionID] = .init(
                    audioSHA256: document.chunkSHA256,
                    audioBytes: document.chunkBytes,
                    directory: destination.lastPathComponent,
                    eventsSHA256: document.eventsSHA256,
                    eventsBytes: document.eventsBytes,
                    manifestDigest: package.manifestDigest)
                try synchronizeCanonicalDirectory(destination)
                try writeIndexDurably(index, to: indexURL)
                return .init(
                    disposition: .duplicate,
                    receipt: receipt,
                    receiptURL: destination.appendingPathComponent("phone_import.json"))
            }
            try quarantineIncomingCollision(package)
            return .init(disposition: .quarantined, receipt: nil, receiptURL: nil)
        }

        onProgress(.init(phase: .importingPackage, message: "Committing phone recording", fraction: 0.72))
        let stagingRoot = recordingsDirectory.appendingPathComponent(".native-import-staging", isDirectory: true)
        try FileManager.default.createDirectory(at: stagingRoot, withIntermediateDirectories: true)
        let stage = stagingRoot.appendingPathComponent("\(document.sessionID)-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: stage, withIntermediateDirectories: true)
        do {
            try testingBeforeVerifiedCopy?()
            try copyVerifiedFile(
                package.audioURL,
                to: stage.appendingPathComponent("audio.wav"),
                bytes: document.chunkBytes,
                digest: document.chunkSHA256)
            if let eventsURL = package.eventsURL {
                try copyVerifiedFile(
                    eventsURL,
                    to: stage.appendingPathComponent("iphone_events.jsonl"),
                    bytes: document.eventsBytes!,
                    digest: document.eventsSHA256!)
                let events = try ScarecrowEventsAsset.decodeCanonicalJSONL(
                    Data(contentsOf: stage.appendingPathComponent("iphone_events.jsonl"), options: .mappedIfSafe))
                try events.legacyTranscriptJSONL(sessionDirectory: destination.lastPathComponent)
                    .write(to: stage.appendingPathComponent("transcript.jsonl"), options: .atomic)
            } else {
                try Data().write(to: stage.appendingPathComponent("iphone_events.jsonl"), options: .atomic)
                try ScarecrowEventsAsset(events: []).legacyTranscriptJSONL(
                    sessionDirectory: destination.lastPathComponent)
                    .write(to: stage.appendingPathComponent("transcript.jsonl"), options: .atomic)
            }
            let receipt = PhoneImportReceipt(
                sessionID: document.sessionID,
                manifestDigest: package.manifestDigest,
                audioSHA256: document.chunkSHA256,
                eventsSHA256: document.eventsSHA256,
                audioByteCount: document.chunkBytes,
                eventsByteCount: document.eventsBytes,
                importedAt: Date(),
                eventCounts: eventCounts)
            try receipt.canonicalData().write(
                to: stage.appendingPathComponent("phone_import.json"), options: .atomic)
            let marker = try canonicalMarker()
            try marker.data.write(to: stage.appendingPathComponent(".active"), options: .atomic)
            try synchronizeCanonicalDirectory(stage)
            try FileManager.default.moveItem(at: stage, to: destination)
            try durability.synchronizeDirectory(at: destination)
            try durability.synchronizeDirectory(at: recordingsDirectory)

            index[document.sessionID] = .init(
                audioSHA256: document.chunkSHA256,
                audioBytes: document.chunkBytes,
                directory: destination.lastPathComponent,
                eventsSHA256: document.eventsSHA256,
                eventsBytes: document.eventsBytes,
                manifestDigest: package.manifestDigest)
            try writeIndexDurably(index, to: indexURL)
            clearCompletedNativeImportMarker(in: destination, ownedToken: marker.token)
            return .init(
                disposition: .imported,
                receipt: receipt,
                receiptURL: destination.appendingPathComponent("phone_import.json"))
        } catch {
            if FileManager.default.fileExists(atPath: stage.path) {
                try? quarantine(stage: stage, sessionID: document.sessionID, digest: package.manifestDigest)
            }
            throw error
        }
    }

    private func readIndex(_ url: URL) throws -> ScarecrowMacImportIndex {
        guard FileManager.default.fileExists(atPath: url.path) else {
            return .init(entries: [:], preservedValues: [:])
        }
        return try decodeMacImportIndex(Data(contentsOf: url))
    }

    private func writeIndexDurably(_ index: ScarecrowMacImportIndex, to url: URL) throws {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        var object: [String: Any] = [:]
        for (sessionID, data) in index.preservedValues where index.entries[sessionID] == nil {
            if let value = try? JSONSerialization.jsonObject(with: data) {
                object[sessionID] = value
            }
        }
        for (sessionID, entry) in index.entries {
            let data = try encoder.encode(entry)
            object[sessionID] = try JSONSerialization.jsonObject(with: data)
        }
        try JSONSerialization.data(
            withJSONObject: object,
            options: [.sortedKeys, .withoutEscapingSlashes]
        ).write(to: url, options: .atomic)
        try durability.synchronizeFile(at: url)
        try durability.synchronizeDirectory(at: recordingsDirectory)
    }

    private func synchronizeCanonicalDirectory(_ directory: URL) throws {
        for name in ["audio.wav", "iphone_events.jsonl", "transcript.jsonl", "phone_import.json", ".active"] {
            let url = directory.appendingPathComponent(name)
            if FileManager.default.fileExists(atPath: url.path) { try durability.synchronizeFile(at: url) }
        }
        try durability.synchronizeDirectory(at: directory)
    }

    private func clearCompletedNativeImportMarker(in directory: URL, ownedToken: String) {
        let markerURL = directory.appendingPathComponent(".active")
        guard FileManager.default.fileExists(atPath: markerURL.path) else { return }
        var info = stat()
        guard lstat(markerURL.path, &info) == 0, (info.st_mode & S_IFMT) == S_IFREG else {
            ScarecrowLog.shared.warning(
                ScarecrowLogCategory.importer,
                "Preserving non-regular active marker after durable import")
            return
        }
        guard let marker = try? JSONSerialization.jsonObject(with: Data(contentsOf: markerURL)) as? [String: Any],
              marker["owner"] as? String == "native-import-supervisor",
              marker["phase"] as? String == "native-import-processing",
              marker["token"] as? String == ownedToken else {
            ScarecrowLog.shared.warning(
                ScarecrowLogCategory.importer,
                "Preserving foreign or unreadable active marker after durable import")
            return
        }
        do {
            try FileManager.default.removeItem(at: markerURL)
            try? durability.synchronizeDirectory(at: directory)
        } catch {
            ScarecrowLog.shared.warning(
                ScarecrowLogCategory.importer,
                "Could not clear completed native active marker: \(error.localizedDescription)")
        }
    }

    private func verifiedReceipt(
        directory: URL,
        document: SessionManifestDocument,
        manifestDigest: String
    ) throws -> PhoneImportReceipt? {
        guard isDirectoryWithoutFollowingSymlinks(directory) else { return nil }
        let receiptURL = directory.appendingPathComponent("phone_import.json")
        guard let data = try? readBoundedRegularFile(receiptURL, maximumBytes: 256 * 1_024),
              let receipt = try? PhoneImportReceipt.decodeCanonical(data),
              receipt.sessionID == document.sessionID,
              receipt.manifestDigest == manifestDigest,
              receipt.audioSHA256 == document.chunkSHA256,
              receipt.audioByteCount == document.chunkBytes,
              receipt.eventsSHA256 == document.eventsSHA256,
              receipt.eventsByteCount == document.eventsBytes else { return nil }
        do {
            try validateFile(
                directory.appendingPathComponent("audio.wav"),
                bytes: document.chunkBytes,
                digest: document.chunkSHA256)
            if let bytes = document.eventsBytes, let digest = document.eventsSHA256 {
                try validateFile(
                    directory.appendingPathComponent("iphone_events.jsonl"),
                    bytes: bytes,
                    digest: digest)
            } else {
                try validateFile(
                    directory.appendingPathComponent("iphone_events.jsonl"),
                    bytes: 0,
                    digest: SHA256.hash(data: Data()).map { String(format: "%02x", $0) }.joined())
            }
            return receipt
        } catch { return nil }
    }

    private func validate(data: Data, bytes: Int64, digest: String) throws {
        let actual = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
        guard data.count == bytes, actual == digest else {
            throw ScarecrowCloudError.integrityMismatch(expected: digest, actual: actual)
        }
    }

    private func validateFile(_ url: URL, bytes: Int64, digest: String) throws {
        guard bytes >= 0, bytes <= ScarecrowNearbyConstants.maximumPackageBytes else {
            throw ScarecrowNearbyError.integrityMismatch
        }
        let descriptor = open(url.path, O_RDONLY | O_NOFOLLOW)
        guard descriptor >= 0 else { throw ScarecrowNearbyError.integrityMismatch }
        defer { close(descriptor) }
        var info = stat()
        guard fstat(descriptor, &info) == 0, (info.st_mode & S_IFMT) == S_IFREG,
              Int64(info.st_size) == bytes else { throw ScarecrowNearbyError.integrityMismatch }
        let handle = FileHandle(fileDescriptor: descriptor, closeOnDealloc: false)
        var hasher = SHA256()
        var count: Int64 = 0
        while let chunk = try handle.read(upToCount: 256 * 1_024), !chunk.isEmpty {
            count += Int64(chunk.count)
            guard count <= bytes else { throw ScarecrowNearbyError.integrityMismatch }
            hasher.update(data: chunk)
        }
        let actual = hasher.finalize().map { String(format: "%02x", $0) }.joined()
        guard count == bytes, actual == digest else { throw ScarecrowNearbyError.integrityMismatch }
    }

    private func copyVerifiedFile(
        _ source: URL,
        to destination: URL,
        bytes expectedBytes: Int64,
        digest expectedDigest: String
    ) throws {
        guard expectedBytes >= 0, expectedBytes <= ScarecrowNearbyConstants.maximumPackageBytes else {
            throw ScarecrowNearbyError.integrityMismatch
        }
        let sourceDescriptor = open(source.path, O_RDONLY | O_NOFOLLOW)
        guard sourceDescriptor >= 0 else { throw ScarecrowNearbyError.integrityMismatch }
        defer { close(sourceDescriptor) }
        var sourceInfo = stat()
        guard fstat(sourceDescriptor, &sourceInfo) == 0,
              (sourceInfo.st_mode & S_IFMT) == S_IFREG,
              Int64(sourceInfo.st_size) == expectedBytes else {
            throw ScarecrowNearbyError.integrityMismatch
        }

        let destinationDescriptor = open(
            destination.path,
            O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW,
            mode_t(0o600))
        guard destinationDescriptor >= 0 else { throw ScarecrowNearbyError.integrityMismatch }
        var succeeded = false
        defer {
            close(destinationDescriptor)
            if !succeeded { try? FileManager.default.removeItem(at: destination) }
        }

        var hasher = SHA256()
        var copied: Int64 = 0
        var buffer = [UInt8](repeating: 0, count: 256 * 1_024)
        while true {
            let count = buffer.withUnsafeMutableBytes {
                Darwin.read(sourceDescriptor, $0.baseAddress, $0.count)
            }
            guard count >= 0 else { throw ScarecrowNearbyError.integrityMismatch }
            if count == 0 { break }
            copied += Int64(count)
            guard copied <= expectedBytes else { throw ScarecrowNearbyError.integrityMismatch }
            let chunk = Data(buffer[0..<count])
            hasher.update(data: chunk)
            var written = 0
            while written < count {
                let result = chunk.withUnsafeBytes { rawBuffer in
                    Darwin.write(
                        destinationDescriptor,
                        rawBuffer.baseAddress!.advanced(by: written),
                        count - written)
                }
                guard result > 0 else { throw ScarecrowNearbyError.integrityMismatch }
                written += result
            }
        }
        let actualDigest = hasher.finalize().map { String(format: "%02x", $0) }.joined()
        guard copied == expectedBytes, actualDigest == expectedDigest,
              fsync(destinationDescriptor) == 0 else {
            throw ScarecrowNearbyError.integrityMismatch
        }
        succeeded = true
    }

    private func readBoundedRegularFile(_ url: URL, maximumBytes: Int) throws -> Data {
        let descriptor = open(url.path, O_RDONLY | O_NOFOLLOW)
        guard descriptor >= 0 else { throw ScarecrowNearbyError.integrityMismatch }
        defer { close(descriptor) }
        var info = stat()
        guard fstat(descriptor, &info) == 0, (info.st_mode & S_IFMT) == S_IFREG,
              info.st_size >= 0, info.st_size <= maximumBytes else {
            throw ScarecrowNearbyError.integrityMismatch
        }
        return try FileHandle(fileDescriptor: descriptor, closeOnDealloc: false).readToEnd() ?? Data()
    }

    private func isDirectoryWithoutFollowingSymlinks(_ url: URL) -> Bool {
        var info = stat()
        return lstat(url.path, &info) == 0 && (info.st_mode & S_IFMT) == S_IFDIR
    }

    private func canonicalMarker() throws -> ScarecrowNativeImportMarker {
        let token = UUID().uuidString.lowercased()
        var marker: [String: Any] = [
            "owner": "native-import-supervisor",
            "phase": "native-import-processing",
            "token": token,
            "pid": ProcessInfo.processInfo.processIdentifier,
            "start": ISO8601DateFormatter().string(from: Date()),
        ]
        var mib = [CTL_KERN, KERN_PROC, KERN_PROC_PID, getpid()]
        var process = kinfo_proc()
        var size = MemoryLayout<kinfo_proc>.stride
        if sysctl(&mib, u_int(mib.count), &process, &size, nil, 0) == 0 {
            let started = process.kp_proc.p_starttime
            marker["create_time"] = TimeInterval(started.tv_sec) + TimeInterval(started.tv_usec) / 1_000_000
        }
        let data = try JSONSerialization.data(withJSONObject: marker, options: [.sortedKeys, .withoutEscapingSlashes])
        return .init(data: data, token: token)
    }

    private func quarantine(stage: URL, sessionID: String, digest: String) throws {
        let root = recordingsDirectory.appendingPathComponent(".native-import-quarantine", isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        try FileManager.default.moveItem(
            at: stage,
            to: root.appendingPathComponent("\(sessionID)-\(digest.prefix(16))-\(UUID().uuidString)"))
    }

    private func quarantineIncomingCollision(_ package: ScarecrowMacCanonicalStagedPackage) throws {
        let stagingRoot = recordingsDirectory.appendingPathComponent(".native-import-staging", isDirectory: true)
        try FileManager.default.createDirectory(at: stagingRoot, withIntermediateDirectories: true)
        let stage = stagingRoot.appendingPathComponent(
            "\(package.document.sessionID)-\(UUID().uuidString)",
            isDirectory: true)
        try FileManager.default.createDirectory(at: stage, withIntermediateDirectories: true)
        do {
            try copyVerifiedFile(
                package.audioURL,
                to: stage.appendingPathComponent("audio.wav"),
                bytes: package.document.chunkBytes,
                digest: package.document.chunkSHA256)
            if let eventsURL = package.eventsURL,
               let eventsBytes = package.document.eventsBytes,
               let eventsDigest = package.document.eventsSHA256 {
                try copyVerifiedFile(
                    eventsURL,
                    to: stage.appendingPathComponent("iphone_events.jsonl"),
                    bytes: eventsBytes,
                    digest: eventsDigest)
            }
            let manifestURL = stage.appendingPathComponent("manifest.json")
            try package.document.canonicalData().write(to: manifestURL, options: .atomic)
            try durability.synchronizeFile(at: manifestURL)
            try durability.synchronizeDirectory(at: stage)
            try quarantine(
                stage: stage,
                sessionID: package.document.sessionID,
                digest: package.manifestDigest)
        } catch {
            if FileManager.default.fileExists(atPath: stage.path) {
                try? quarantine(
                    stage: stage,
                    sessionID: package.document.sessionID,
                    digest: package.manifestDigest)
            }
            throw error
        }
    }
}

/// Production receiver: validates immutable assets, exposes one canonical
/// timestamp-named directory atomically, writes the exact phone receipt, then
/// acknowledges the package. It never imports SessionAck records.
public actor ScarecrowMacCanonicalPackageReceiver: ScarecrowMacImportReceiving {
    private let transport: any ScarecrowCloudTransport
    private let recordingsDirectory: URL
    private let zoneID: CKRecordZone.ID
    private let durability: any ScarecrowMacImportDurability
    private let committer: ScarecrowMacCanonicalCommitter

    public init(
        transport: any ScarecrowCloudTransport,
        recordingsDirectory: URL,
        zoneID: CKRecordZone.ID = ScarecrowZoneConfig.defaultZoneID,
        durability: any ScarecrowMacImportDurability = ScarecrowMacPOSIXImportDurability()
    ) {
        self.transport = transport
        self.recordingsDirectory = recordingsDirectory
        self.zoneID = zoneID
        self.durability = durability
        self.committer = ScarecrowMacCanonicalCommitter(
            recordingsDirectory: recordingsDirectory,
            durability: durability)
    }

    public func receive(
        packageRecords: [CKRecord],
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws -> [String: ScarecrowMacImportDisposition] {
        var bySession: [String: [CKRecord]] = [:]
        for record in packageRecords {
            guard let sessionID = record["session_id"] as? String else {
                throw ScarecrowCloudError.invalidRecord("package record has no session_id")
            }
            _ = try ScarecrowCanonicalSessionID.validate(sessionID)
            bySession[sessionID, default: []].append(record)
        }

        var outcomes: [String: ScarecrowMacImportDisposition] = [:]
        for sessionID in bySession.keys.sorted() {
            let records = bySession[sessionID] ?? []
            let disposition = try await commit(
                sessionID: sessionID,
                records: records,
                onProgress: onProgress
            )
            for record in records { outcomes[record.recordID.recordName] = disposition }
        }
        return outcomes
    }

    private func commit(
        sessionID: String,
        records: [CKRecord],
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws -> ScarecrowMacImportDisposition {
        onProgress(.init(phase: .importingPackage, message: "Validating phone recording", fraction: 0.35))
        guard let manifestRecord = records.first(where: {
            $0.recordType == ScarecrowRecordType.sessionManifest.rawValue
        }), let manifestAsset = manifestRecord["manifest"] as? CKAsset,
           let manifestURL = manifestAsset.fileURL,
           let claimedDigest = manifestRecord["manifest_digest"] as? String else {
            throw ScarecrowCloudError.recordNotFound("SessionManifest for \(sessionID)")
        }
        let manifestData = try Data(contentsOf: manifestURL, options: .mappedIfSafe)
        let document = try SessionManifestDocument.decodeCanonical(manifestData)
        let manifestDigest = try document.validatedManifestDigest()
        guard document.sessionID == sessionID, manifestDigest == claimedDigest else {
            throw ScarecrowCloudError.digestConflict(expected: claimedDigest, actual: manifestDigest)
        }
        guard let chunk = records.first(where: {
            $0.recordType == ScarecrowRecordType.sessionChunk.rawValue
                && $0.recordID.recordName == document.chunkRecordName
        }), let chunkAsset = chunk["bytes"] as? CKAsset,
           let chunkURL = chunkAsset.fileURL else {
            throw ScarecrowCloudError.recordNotFound(document.chunkRecordName)
        }
        let audioData = try Data(contentsOf: chunkURL, options: .mappedIfSafe)
        var eventsData: Data?
        var decodedEvents: ScarecrowEventsAsset?
        if let eventsName = document.eventsRecordName {
            guard let events = records.first(where: {
                $0.recordType == ScarecrowRecordType.sessionEvents.rawValue
                    && $0.recordID.recordName == eventsName
            }), let asset = events["events"] as? CKAsset,
               let url = asset.fileURL else {
                throw ScarecrowCloudError.recordNotFound(eventsName)
            }
            eventsData = try Data(contentsOf: url, options: .mappedIfSafe)
        }
        let committed = try await committer.commit(
            .init(
                document: document,
                manifestDigest: manifestDigest,
                audioData: audioData,
                eventsData: eventsData),
            onProgress: onProgress)
        guard committed.disposition != .quarantined else { return .quarantined }
        guard let receipt = committed.receipt, let receiptURL = committed.receiptURL else {
            throw ScarecrowCloudError.invalidRecord("canonical commit returned no receipt")
        }
        onProgress(.init(phase: .acknowledging, message: "Acknowledging phone recording", fraction: 0.9))
        try await acknowledge(receipt: receipt, receiptURL: receiptURL)
        return committed.disposition
    }

    private func legacyCommit(
        sessionID: String,
        records: [CKRecord],
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws -> ScarecrowMacImportDisposition {
        onProgress(.init(phase: .importingPackage, message: "Importing phone recording", fraction: 0.35))
        guard let manifestRecord = records.first(where: {
            $0.recordType == ScarecrowRecordType.sessionManifest.rawValue
        }), let manifestAsset = manifestRecord["manifest"] as? CKAsset,
           let manifestURL = manifestAsset.fileURL,
           let claimedDigest = manifestRecord["manifest_digest"] as? String else {
            throw ScarecrowCloudError.recordNotFound("SessionManifest for \(sessionID)")
        }
        let manifestData = try Data(contentsOf: manifestURL, options: .mappedIfSafe)
        let document = try SessionManifestDocument.decodeCanonical(manifestData)
        let manifestDigest = try document.validatedManifestDigest()
        guard document.sessionID == sessionID, manifestDigest == claimedDigest else {
            throw ScarecrowCloudError.digestConflict(expected: claimedDigest, actual: manifestDigest)
        }

        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.dateFormat = "yyyy-MM-dd_HH-mm-ss'_phone'"
        let destination = recordingsDirectory.appendingPathComponent(
            formatter.string(from: document.createdAt), isDirectory: true
        )

        let indexURL = recordingsDirectory.appendingPathComponent(".native-import-index.json")
        var index = try readIndex(indexURL)
        if let prior = index[sessionID] {
            guard prior.matches(document: document, manifestDigest: manifestDigest) else {
                return .quarantined
            }
            // The canonical commit/index precede CloudKit acknowledgement.
            // If the process lost connectivity in that narrow window, replay
            // must re-save the exact receipt instead of advancing as a silent
            // duplicate and leaving the phone unable to purge its outbox.
            let directory = recordingsDirectory.appendingPathComponent(
                prior.directory, isDirectory: true
            )
            let receiptURL = directory.appendingPathComponent("phone_import.json")
            guard let receipt = try verifiedReceipt(
                directory: directory,
                document: document,
                manifestDigest: manifestDigest
            ) else {
                return .quarantined
            }
            try synchronizeCanonicalDirectory(directory)
            try durability.synchronizeFile(at: indexURL)
            try durability.synchronizeDirectory(at: recordingsDirectory)
            try await acknowledge(receipt: receipt, receiptURL: receiptURL)
            return .duplicate
        }
        if FileManager.default.fileExists(atPath: destination.path) {
            let receiptURL = destination.appendingPathComponent("phone_import.json")
            if let receipt = try verifiedReceipt(
                directory: destination,
                document: document,
                manifestDigest: manifestDigest
            ) {
                index[sessionID] = .init(
                    audioSHA256: document.chunkSHA256,
                    audioBytes: document.chunkBytes,
                    directory: destination.lastPathComponent,
                    eventsSHA256: document.eventsSHA256,
                    eventsBytes: document.eventsBytes,
                    manifestDigest: manifestDigest
                )
                try synchronizeCanonicalDirectory(destination)
                try writeIndexDurably(index, to: indexURL)
                try await acknowledge(receipt: receipt, receiptURL: receiptURL)
                return .duplicate
            }
        }

        guard let chunk = records.first(where: {
            $0.recordType == ScarecrowRecordType.sessionChunk.rawValue
                && $0.recordID.recordName == document.chunkRecordName
        }), let chunkAsset = chunk["bytes"] as? CKAsset,
           let chunkURL = chunkAsset.fileURL else {
            throw ScarecrowCloudError.recordNotFound(document.chunkRecordName)
        }
        let audioData = try Data(contentsOf: chunkURL, options: .mappedIfSafe)
        try validate(data: audioData, bytes: document.chunkBytes, digest: document.chunkSHA256)

        var eventsData: Data?
        var decodedEvents: ScarecrowEventsAsset?
        var eventCounts: [String: Int] = [:]
        if let eventsName = document.eventsRecordName,
           let eventsBytes = document.eventsBytes,
           let eventsDigest = document.eventsSHA256 {
            guard let events = records.first(where: {
                $0.recordType == ScarecrowRecordType.sessionEvents.rawValue
                    && $0.recordID.recordName == eventsName
            }), let asset = events["events"] as? CKAsset, let url = asset.fileURL else {
                throw ScarecrowCloudError.recordNotFound(eventsName)
            }
            let data = try Data(contentsOf: url, options: .mappedIfSafe)
            try validate(data: data, bytes: eventsBytes, digest: eventsDigest)
            let decoded = try ScarecrowEventsAsset.decodeCanonicalJSONL(data)
            eventCounts = decoded.eventCounts()
            decodedEvents = decoded
            eventsData = data
        }

        try FileManager.default.createDirectory(at: recordingsDirectory, withIntermediateDirectories: true)
        let stagingRoot = recordingsDirectory.appendingPathComponent(".native-import-staging", isDirectory: true)
        try FileManager.default.createDirectory(at: stagingRoot, withIntermediateDirectories: true)
        let stage = stagingRoot.appendingPathComponent("\(sessionID)-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: stage, withIntermediateDirectories: true)
        do {
            try audioData.write(to: stage.appendingPathComponent("audio.wav"), options: .atomic)
            if let eventsData {
                try eventsData.write(to: stage.appendingPathComponent("iphone_events.jsonl"), options: .atomic)
            } else {
                try Data().write(to: stage.appendingPathComponent("iphone_events.jsonl"), options: .atomic)
            }
            try (decodedEvents ?? .init(events: []))
                .legacyTranscriptJSONL(sessionDirectory: destination.lastPathComponent)
                .write(to: stage.appendingPathComponent("transcript.jsonl"), options: .atomic)
            let receipt = PhoneImportReceipt(
                sessionID: sessionID,
                manifestDigest: manifestDigest,
                audioSHA256: document.chunkSHA256,
                eventsSHA256: document.eventsSHA256,
                audioByteCount: document.chunkBytes,
                eventsByteCount: document.eventsBytes,
                importedAt: Date(),
                eventCounts: eventCounts
            )
            let receiptURL = stage.appendingPathComponent("phone_import.json")
            try receipt.canonicalData().write(to: receiptURL, options: .atomic)
            let marker = try canonicalMarker()
            try marker.data.write(to: stage.appendingPathComponent(".active"), options: .atomic)
            try synchronizeCanonicalDirectory(stage)

            guard !FileManager.default.fileExists(atPath: destination.path) else {
                try quarantine(stage: stage, sessionID: sessionID, digest: manifestDigest)
                return .quarantined
            }
            try FileManager.default.moveItem(at: stage, to: destination)
            try durability.synchronizeDirectory(at: destination)
            try durability.synchronizeDirectory(at: recordingsDirectory)

            index[sessionID] = .init(
                audioSHA256: document.chunkSHA256,
                audioBytes: document.chunkBytes,
                directory: destination.lastPathComponent,
                eventsSHA256: document.eventsSHA256,
                eventsBytes: document.eventsBytes,
                manifestDigest: manifestDigest
            )
            try writeIndexDurably(index, to: indexURL)
            clearCompletedNativeImportMarker(in: destination, ownedToken: marker.token)

            onProgress(.init(phase: .acknowledging, message: "Acknowledging phone recording", fraction: 0.9))
            try await acknowledge(
                receipt: receipt,
                receiptURL: destination.appendingPathComponent("phone_import.json")
            )
            return .imported
        } catch {
            if FileManager.default.fileExists(atPath: stage.path) {
                try? quarantine(stage: stage, sessionID: sessionID, digest: manifestDigest)
            }
            throw error
        }
    }

    private func readIndex(_ url: URL) throws -> ScarecrowMacImportIndex {
        guard FileManager.default.fileExists(atPath: url.path) else {
            return .init(entries: [:], preservedValues: [:])
        }
        return try decodeMacImportIndex(Data(contentsOf: url))
    }

    private func writeIndexDurably(
        _ index: ScarecrowMacImportIndex,
        to indexURL: URL
    ) throws {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        var object: [String: Any] = [:]
        for (sessionID, data) in index.preservedValues where index.entries[sessionID] == nil {
            if let value = try? JSONSerialization.jsonObject(with: data) {
                object[sessionID] = value
            }
        }
        for (sessionID, entry) in index.entries {
            let data = try encoder.encode(entry)
            object[sessionID] = try JSONSerialization.jsonObject(with: data)
        }
        try JSONSerialization.data(
            withJSONObject: object,
            options: [.sortedKeys, .withoutEscapingSlashes]
        ).write(to: indexURL, options: .atomic)
        try durability.synchronizeFile(at: indexURL)
        try durability.synchronizeDirectory(at: recordingsDirectory)
    }

    private func synchronizeCanonicalDirectory(_ directory: URL) throws {
        for name in ["audio.wav", "iphone_events.jsonl", "transcript.jsonl", "phone_import.json", ".active"] {
            let url = directory.appendingPathComponent(name)
            if FileManager.default.fileExists(atPath: url.path) {
                try durability.synchronizeFile(at: url)
            }
        }
        try durability.synchronizeDirectory(at: directory)
    }

    private func clearCompletedNativeImportMarker(in directory: URL, ownedToken: String) {
        let markerURL = directory.appendingPathComponent(".active")
        guard FileManager.default.fileExists(atPath: markerURL.path) else { return }
        var info = stat()
        guard lstat(markerURL.path, &info) == 0, (info.st_mode & S_IFMT) == S_IFREG else {
            ScarecrowLog.shared.warning(
                ScarecrowLogCategory.importer,
                "Preserving non-regular active marker after durable import")
            return
        }
        guard let marker = try? JSONSerialization.jsonObject(with: Data(contentsOf: markerURL)) as? [String: Any],
              marker["owner"] as? String == "native-import-supervisor",
              marker["phase"] as? String == "native-import-processing",
              marker["token"] as? String == ownedToken else {
            ScarecrowLog.shared.warning(
                ScarecrowLogCategory.importer,
                "Preserving foreign or unreadable active marker after durable import")
            return
        }
        do {
            try FileManager.default.removeItem(at: markerURL)
            try? durability.synchronizeDirectory(at: directory)
        } catch {
            ScarecrowLog.shared.warning(
                ScarecrowLogCategory.importer,
                "Could not clear completed native active marker: \(error.localizedDescription)")
        }
    }

    private func acknowledge(receipt: PhoneImportReceipt, receiptURL: URL) async throws {
        let ack = try SessionAckRecord(
            sessionID: receipt.sessionID,
            receiptDigest: try receipt.receiptDigest(),
            receipt: CKAsset(fileURL: receiptURL),
            acknowledgedAt: receipt.importedAt,
            zoneID: zoneID
        ).record()
        _ = try await transport.save(ack)
    }

    private func verifiedReceipt(
        directory: URL,
        document: SessionManifestDocument,
        manifestDigest: String
    ) throws -> PhoneImportReceipt? {
        let receiptURL = directory.appendingPathComponent("phone_import.json")
        guard let receiptData = try? Data(contentsOf: receiptURL),
              let receipt = try? PhoneImportReceipt.decodeCanonical(receiptData),
              receipt.sessionID == document.sessionID,
              receipt.manifestDigest == manifestDigest,
              receipt.audioSHA256 == document.chunkSHA256,
              receipt.audioByteCount == document.chunkBytes,
              receipt.eventsSHA256 == document.eventsSHA256,
              receipt.eventsByteCount == document.eventsBytes,
              let audioData = try? Data(
                contentsOf: directory.appendingPathComponent("audio.wav"),
                options: .mappedIfSafe
              ) else {
            return nil
        }
        do {
            try validate(
                data: audioData,
                bytes: document.chunkBytes,
                digest: document.chunkSHA256
            )
            let canonicalEventsURL = directory.appendingPathComponent("iphone_events.jsonl")
            let canonicalEvents = try Data(contentsOf: canonicalEventsURL, options: .mappedIfSafe)
            if let eventsBytes = document.eventsBytes,
               let eventsSHA256 = document.eventsSHA256 {
                try validate(data: canonicalEvents, bytes: eventsBytes, digest: eventsSHA256)
            } else if !canonicalEvents.isEmpty {
                return nil
            }
            return receipt
        } catch {
            return nil
        }
    }

    private func validate(data: Data, bytes: Int64, digest: String) throws {
        let actual = SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
        guard data.count == bytes, actual == digest else {
            throw ScarecrowCloudError.integrityMismatch(expected: digest, actual: actual)
        }
    }

    private func canonicalMarker() throws -> ScarecrowNativeImportMarker {
        let token = UUID().uuidString.lowercased()
        var marker: [String: Any] = [
            "owner": "native-import-supervisor",
            "phase": "native-import-processing",
            "token": token,
            "pid": ProcessInfo.processInfo.processIdentifier,
            "start": ISO8601DateFormatter().string(from: Date()),
        ]
        if let createTime = processCreateTime() {
            marker["create_time"] = createTime
        }
        let data = try JSONSerialization.data(
            withJSONObject: marker,
            options: [.sortedKeys, .withoutEscapingSlashes]
        )
        return .init(data: data, token: token)
    }

    private func processCreateTime() -> TimeInterval? {
        var mib = [CTL_KERN, KERN_PROC, KERN_PROC_PID, getpid()]
        var process = kinfo_proc()
        var size = MemoryLayout<kinfo_proc>.stride
        guard sysctl(&mib, u_int(mib.count), &process, &size, nil, 0) == 0 else {
            return nil
        }
        let started = process.kp_proc.p_starttime
        return TimeInterval(started.tv_sec) + TimeInterval(started.tv_usec) / 1_000_000
    }

    private func quarantine(stage: URL, sessionID: String, digest: String) throws {
        let root = recordingsDirectory.appendingPathComponent(".native-import-quarantine", isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        let target = root.appendingPathComponent("\(sessionID)-\(digest.prefix(16))-\(UUID().uuidString)")
        try FileManager.default.moveItem(at: stage, to: target)
    }
}
