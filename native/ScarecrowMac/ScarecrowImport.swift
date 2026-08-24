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

    func matches(document: SessionManifestDocument, manifestDigest: String) -> Bool {
        self.manifestDigest == manifestDigest
            && audioSHA256 == document.chunkSHA256
            && audioBytes == document.chunkBytes
            && eventsSHA256 == document.eventsSHA256
            && eventsBytes == document.eventsBytes
    }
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

/// Production receiver: validates immutable assets, exposes one canonical
/// timestamp-named directory atomically, writes the exact phone receipt, then
/// acknowledges the package. It never imports SessionAck records.
public actor ScarecrowMacCanonicalPackageReceiver: ScarecrowMacImportReceiving {
    private let transport: any ScarecrowCloudTransport
    private let recordingsDirectory: URL
    private let zoneID: CKRecordZone.ID
    private let durability: any ScarecrowMacImportDurability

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
            eventCounts = try ScarecrowEventsAsset.decodeCanonicalJSONL(data).eventCounts()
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
                try eventsData.write(to: stage.appendingPathComponent("transcript.jsonl"), options: .atomic)
            } else {
                try Data().write(to: stage.appendingPathComponent("transcript.jsonl"), options: .atomic)
            }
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
            try canonicalMarker().write(to: stage.appendingPathComponent(".active"), options: .atomic)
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

    private func readIndex(_ url: URL) throws -> [String: ScarecrowMacImportIndexEntry] {
        guard FileManager.default.fileExists(atPath: url.path) else { return [:] }
        return try JSONDecoder().decode(
            [String: ScarecrowMacImportIndexEntry].self,
            from: Data(contentsOf: url)
        )
    }

    private func writeIndexDurably(
        _ index: [String: ScarecrowMacImportIndexEntry],
        to indexURL: URL
    ) throws {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        try encoder.encode(index).write(to: indexURL, options: .atomic)
        try durability.synchronizeFile(at: indexURL)
        try durability.synchronizeDirectory(at: recordingsDirectory)
    }

    private func synchronizeCanonicalDirectory(_ directory: URL) throws {
        for name in ["audio.wav", "transcript.jsonl", "phone_import.json", ".active"] {
            let url = directory.appendingPathComponent(name)
            if FileManager.default.fileExists(atPath: url.path) {
                try durability.synchronizeFile(at: url)
            }
        }
        try durability.synchronizeDirectory(at: directory)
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
            let transcriptURL = directory.appendingPathComponent("transcript.jsonl")
            let transcript = try Data(contentsOf: transcriptURL, options: .mappedIfSafe)
            if let eventsBytes = document.eventsBytes,
               let eventsSHA256 = document.eventsSHA256 {
                try validate(data: transcript, bytes: eventsBytes, digest: eventsSHA256)
            } else if !transcript.isEmpty {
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

    private func canonicalMarker() throws -> Data {
        var marker: [String: Any] = [
            "owner": "native-import-supervisor",
            "phase": "native-import-processing",
            "pid": ProcessInfo.processInfo.processIdentifier,
            "start": ISO8601DateFormatter().string(from: Date()),
        ]
        if let createTime = processCreateTime() {
            marker["create_time"] = createTime
        }
        return try JSONSerialization.data(
            withJSONObject: marker,
            options: [.sortedKeys, .withoutEscapingSlashes]
        )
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
