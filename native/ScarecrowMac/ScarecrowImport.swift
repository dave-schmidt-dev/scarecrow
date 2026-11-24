import CryptoKit
import Darwin
import Foundation
import ScarecrowShared

public enum ScarecrowMacImportDisposition: String, Codable, Equatable, Sendable {
    case imported
    case duplicate
    case quarantined
}

struct ScarecrowMacImportIndexEntry: Codable, Equatable {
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

struct ScarecrowMacImportIndex {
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

func decodeMacImportIndex(_ data: Data) throws -> ScarecrowMacImportIndex {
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

/// Flushes import bytes and directory metadata before durable publication.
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
    public let pairID: String?

    public init(
        disposition: ScarecrowMacImportDisposition,
        receipt: PhoneImportReceipt?,
        receiptURL: URL?,
        pairID: String? = nil
    ) {
        self.disposition = disposition
        self.receipt = receipt
        self.receiptURL = receiptURL
        self.pairID = pairID
    }
}

/// Transport-neutral durable commit. It performs no network operation and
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
        try ScarecrowPrivateFiles.createDirectory(at: recordingsDirectory)
        guard isDirectoryWithoutFollowingSymlinks(recordingsDirectory) else {
            throw ScarecrowNearbyError.integrityMismatch
        }
        let root = recordingsDirectory.appendingPathComponent(".nearby-transfer-staging", isDirectory: true)
        if FileManager.default.fileExists(atPath: root.path) {
            guard isDirectoryWithoutFollowingSymlinks(root) else {
                throw ScarecrowNearbyError.integrityMismatch
            }
        } else {
            try ScarecrowPrivateFiles.createDirectory(at: root, withIntermediateDirectories: false)
        }
        let stage = root.appendingPathComponent(UUID().uuidString.lowercased(), isDirectory: true)
        try ScarecrowPrivateFiles.createDirectory(at: stage, withIntermediateDirectories: false)
        guard isDirectoryWithoutFollowingSymlinks(stage) else {
            throw ScarecrowNearbyError.integrityMismatch
        }
        return stage
    }

    /// Removes nearby transfer stages a crash left behind. Only real
    /// directories named by `createNearbyStagingDirectory` qualify, and only
    /// when neither the stage nor any direct child changed within `age`, so a
    /// live transfer is never touched. Returns how many stages were removed.
    @discardableResult
    public func sweepStaleNearbyStaging(olderThan age: TimeInterval = 3600, now: Date = Date()) -> Int {
        let root = recordingsDirectory.appendingPathComponent(".nearby-transfer-staging", isDirectory: true)
        guard isDirectoryWithoutFollowingSymlinks(root),
              let names = try? FileManager.default.contentsOfDirectory(atPath: root.path)
        else { return 0 }
        var removed = 0
        for name in names {
            guard let uuid = UUID(uuidString: name), uuid.uuidString.lowercased() == name else { continue }
            let stage = root.appendingPathComponent(name, isDirectory: true)
            guard isDirectoryWithoutFollowingSymlinks(stage),
                  let children = try? FileManager.default.contentsOfDirectory(atPath: stage.path)
            else { continue }
            let paths = [stage.path] + children.map { stage.appendingPathComponent($0).path }
            let fresh = paths.contains { path in
                var info = stat()
                guard lstat(path, &info) == 0 else { return true }
                let modified = Date(timeIntervalSince1970: TimeInterval(info.st_mtimespec.tv_sec))
                return now.timeIntervalSince(modified) < age
            }
            if fresh { continue }
            do {
                try FileManager.default.removeItem(at: stage)
                removed += 1
            } catch {
                ScarecrowLog.shared.warning(
                    ScarecrowLogCategory.importer,
                    "could not remove stale nearby stage \(name): \(error.localizedDescription)")
            }
        }
        return removed
    }

    public func commit(
        _ package: ScarecrowMacCanonicalPackage,
        pairID: String? = nil,
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) throws -> ScarecrowMacCanonicalCommitResult {
        let transferStage = recordingsDirectory.appendingPathComponent(".native-import-staging", isDirectory: true)
            .appendingPathComponent("data-\(UUID().uuidString)", isDirectory: true)
        try ScarecrowPrivateFiles.createDirectory(at: transferStage)
        let audioURL = transferStage.appendingPathComponent("audio.wav")
        let eventsURL = transferStage.appendingPathComponent("iphone_events.jsonl")
        do {
            try package.audioData.writeOwnerOnly(to: audioURL)
            if let data = package.eventsData { try data.writeOwnerOnly(to: eventsURL) }
            let result = try commitStaged(
                .init(
                    document: package.document,
                    manifestDigest: package.manifestDigest,
                    audioURL: audioURL,
                    eventsURL: package.eventsData == nil ? nil : eventsURL),
                pairID: pairID,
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
        pairID: String? = nil,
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

        try ScarecrowPrivateFiles.createDirectory(at: recordingsDirectory)
        let indexURL = recordingsDirectory.appendingPathComponent(".native-import-index.json")
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.dateFormat = "yyyy-MM-dd_HH-mm-ss'_phone'"
        let initialIndex = try readIndex(indexURL)
        let indexedEntry = initialIndex[document.sessionID]
        let address = indexedEntry?.directory ?? formatter.string(from: document.createdAt)
        if let indexedEntry {
            guard indexedEntry.matches(document: document, manifestDigest: package.manifestDigest),
                  address == indexedEntry.directory,
                  address == URL(fileURLWithPath: address).lastPathComponent,
                  !address.hasPrefix(".") else {
                throw ScarecrowCloudError.invalidRecord("Import index does not bind this canonical session")
            }
        }
        if indexedEntry != nil,
           let receipt = try tombstoneReceipt(address: address, package: package) { // layout-ok: inside: address is bound by the verified canonical import index
            return .init(
                disposition: .duplicate,
                receipt: receipt,
                receiptURL: nil,
                pairID: ScarecrowPhoneProcessingAdmissionDocument.load(
                    from: recordingsDirectory.appendingPathComponent(address, isDirectory: true) // layout-ok: inside: address is bound by the verified canonical import index
                )?.pairID)
        }
        let permit = try ScarecrowRecordingArchiveOperations.beginRead(
            root: recordingsDirectory, recordingID: address)
        defer { permit.close() }
        let lockURL = recordingsDirectory.appendingPathComponent(".native-import.lock")
        let descriptor = Darwin.open(lockURL.path, O_CREAT | O_RDWR | O_NOFOLLOW | O_CLOEXEC, 0o600)
        guard descriptor >= 0 else { throw POSIXError(.EIO) }
        defer { Darwin.close(descriptor) }
        guard flock(descriptor, LOCK_EX) == 0 else { throw POSIXError(.EIO) }
        defer { flock(descriptor, LOCK_UN) }
        var index = try readIndex(indexURL)
        guard (index[document.sessionID]?.directory ?? formatter.string(from: document.createdAt)) == address else {
            throw ScarecrowCloudError.invalidRecord("Import address changed; retry delivery")
        }
        try permit.checkCurrent()
        if let prior = index[document.sessionID] {
            guard prior.matches(document: document, manifestDigest: package.manifestDigest) else {
                return .init(disposition: .quarantined, receipt: nil, receiptURL: nil)
            }
            let directory = recordingsDirectory.appendingPathComponent(prior.directory, isDirectory: true) // layout-ok: indexed phone-import directory under the library root
            guard let receipt = try verifiedReceipt(
                directory: directory,
                document: document,
                manifestDigest: package.manifestDigest) else {
                return .init(disposition: .quarantined, receipt: nil, receiptURL: nil)
            }
            try permit.checkCurrent()
            try synchronizeCanonicalDirectory(directory)
            try durability.synchronizeFile(at: indexURL)
            try durability.synchronizeDirectory(at: recordingsDirectory)
            ScarecrowImportMarkerRecovery(recordingsDirectory: recordingsDirectory, durability: durability)
                .clearCompletedMarker(in: directory)
            return .init(
                disposition: .duplicate,
                receipt: receipt,
                receiptURL: directory.appendingPathComponent("phone_import.json"),
                pairID: ScarecrowPhoneProcessingAdmissionDocument.load(from: directory)?.pairID)
        }

        let destination = recordingsDirectory.appendingPathComponent( // layout-ok: formatted phone-import directory under the library root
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
                try permit.checkCurrent()
                try writeIndexDurably(index, to: indexURL)
                ScarecrowImportMarkerRecovery(recordingsDirectory: recordingsDirectory, durability: durability)
                    .clearCompletedMarker(in: destination)
                return .init(
                    disposition: .duplicate,
                    receipt: receipt,
                    receiptURL: destination.appendingPathComponent("phone_import.json"),
                    pairID: ScarecrowPhoneProcessingAdmissionDocument.load(from: destination)?.pairID)
            }
            try quarantineIncomingCollision(package)
            return .init(disposition: .quarantined, receipt: nil, receiptURL: nil)
        }

        onProgress(.init(phase: .importingPackage, message: "Committing phone recording", fraction: 0.72))
        let stagingRoot = recordingsDirectory.appendingPathComponent(".native-import-staging", isDirectory: true)
        try ScarecrowPrivateFiles.createDirectory(at: stagingRoot)
        let stage = stagingRoot.appendingPathComponent("\(document.sessionID)-\(UUID().uuidString)", isDirectory: true)
        try ScarecrowPrivateFiles.createDirectory(at: stage)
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
                    .writeOwnerOnly(to: stage.appendingPathComponent("transcript.jsonl"))
            } else {
                try Data().writeOwnerOnly(to: stage.appendingPathComponent("iphone_events.jsonl"))
                try ScarecrowEventsAsset(events: []).legacyTranscriptJSONL(
                    sessionDirectory: destination.lastPathComponent)
                    .writeOwnerOnly(to: stage.appendingPathComponent("transcript.jsonl"))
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
            try receipt.canonicalData().writeOwnerOnly(to: stage.appendingPathComponent("phone_import.json"))
            var boundPairID = pairID
            if let pairID {
                let admission = try ScarecrowPhoneProcessingAdmissionSupport.makeAdmission(
                    pairID: pairID, receipt: receipt, directory: destination.lastPathComponent)
                try ScarecrowPhoneProcessingAdmissionSupport.writePrepublicationIntent(
                    recordingsDirectory: recordingsDirectory,
                    admission: admission,
                    durability: durability)
                try admission.canonicalData().writeOwnerOnly(
                    to: stage.appendingPathComponent(ScarecrowPhoneProcessingAdmissionDocument.filename))
            }
            let marker = try ScarecrowNativeImportMarker.make()
            try marker.data.writeOwnerOnly(to: stage.appendingPathComponent(".active"))
            try synchronizeCanonicalDirectory(stage)
            try permit.checkCurrent()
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
            ScarecrowImportMarkerRecovery(recordingsDirectory: recordingsDirectory, durability: durability)
                .clearCompletedMarker(in: destination, ownedToken: marker.token)
            if boundPairID != nil {
                ScarecrowPhoneProcessingAdmissionSupport.clearPrepublicationIntent(
                    recordingsDirectory: recordingsDirectory, sessionID: document.sessionID)
            }
            return .init(
                disposition: .imported,
                receipt: receipt,
                receiptURL: destination.appendingPathComponent("phone_import.json"),
                pairID: boundPairID)
        } catch {
            if FileManager.default.fileExists(atPath: stage.path) {
                try? quarantine(stage: stage, sessionID: document.sessionID, digest: package.manifestDigest)
            }
            throw error
        }
    }

    private func tombstoneReceipt(
        address: String, package: ScarecrowMacCanonicalStagedPackage
    ) throws -> PhoneImportReceipt? {
        guard let record = try ScarecrowRecordingArchiveOperations.readLedger(
            root: recordingsDirectory, recordingID: address), // layout-ok: inside: address came from a verified canonical import index
            !["current", "cancelled", "failed", "restored"].contains(record["state"] as? String ?? "")
        else { return nil }
        guard let retained = record["phone_receipt"] as? [String: Any],
              recordingWireInteger(retained["schema"]) == 1,
              retained["address"] as? String == address,
              let intent = record["intent_id"] as? String,
              retained["intent_id"] as? String == intent,
              let source = record["source_digest"] as? String,
              retained["source_digest"] as? String == source,
              let encoded = retained["receipt_data"] as? String, encoded.utf8.count <= 21848,
              let raw = Data(base64Encoded: encoded), raw.count <= 16384,
              SHA256.hash(data: raw).map({ String(format: "%02x", $0) }).joined()
                == retained["receipt_sha256"] as? String,
              let receipt = try? PhoneImportReceipt.decodeCanonical(raw),
              receipt.version == 1, receipt.status == "imported",
              try receipt.canonicalData() == raw
        else { throw ScarecrowCloudError.invalidRecord("Retained import receipt is unavailable") }
        let document = package.document
        guard receipt.sessionID == document.sessionID,
              receipt.manifestDigest == package.manifestDigest,
              receipt.audioSHA256 == document.chunkSHA256,
              receipt.audioByteCount == document.chunkBytes,
              receipt.eventsSHA256 == document.eventsSHA256,
              receipt.eventsByteCount == document.eventsBytes else {
            throw ScarecrowNearbyError.integrityMismatch
        }
        // Incoming staged bytes were independently verified before this lookup.
        // No canonical directory is opened or republished by receipt-only replay.
        return receipt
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
        ).writeOwnerOnly(to: url)
        try durability.synchronizeFile(at: url)
        try durability.synchronizeDirectory(at: recordingsDirectory)
    }

    private func synchronizeCanonicalDirectory(_ directory: URL) throws {
        for name in [
            "audio.wav", "iphone_events.jsonl", "transcript.jsonl", "phone_import.json",
            ScarecrowPhoneProcessingAdmissionDocument.filename, ".active",
        ] {
            let url = directory.appendingPathComponent(name)
            if FileManager.default.fileExists(atPath: url.path) { try durability.synchronizeFile(at: url) }
        }
        try durability.synchronizeDirectory(at: directory)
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
                let eventsURL = directory.appendingPathComponent("iphone_events.jsonl")
                var info = stat()
                if lstat(eventsURL.path, &info) == 0 {
                    try validateFile(eventsURL, bytes: 0,
                        digest: SHA256.hash(data: Data()).map { String(format: "%02x", $0) }.joined())
                } else if errno != ENOENT {
                    return nil
                }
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

    private func quarantine(stage: URL, sessionID: String, digest: String) throws {
        let root = recordingsDirectory.appendingPathComponent(".native-import-quarantine", isDirectory: true)
        try ScarecrowPrivateFiles.createDirectory(at: root)
        try FileManager.default.moveItem(
            at: stage,
            to: root.appendingPathComponent("\(sessionID)-\(digest.prefix(16))-\(UUID().uuidString)"))
    }

    private func quarantineIncomingCollision(_ package: ScarecrowMacCanonicalStagedPackage) throws {
        let stagingRoot = recordingsDirectory.appendingPathComponent(".native-import-staging", isDirectory: true)
        try ScarecrowPrivateFiles.createDirectory(at: stagingRoot)
        let stage = stagingRoot.appendingPathComponent(
            "\(package.document.sessionID)-\(UUID().uuidString)",
            isDirectory: true)
        try ScarecrowPrivateFiles.createDirectory(at: stage)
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
            try package.document.canonicalData().writeOwnerOnly(to: manifestURL)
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
