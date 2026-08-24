import CloudKit
import Combine
import CryptoKit
import Foundation
import Network
import ScarecrowShared

public enum ScarecrowOutboxError: Error, Equatable, LocalizedError, Sendable {
    case incompletePackage(String)
    case packageNotFound(String)
    case duplicatePublication(String)
    case receiptMismatch(expected: String, actual: String)
    case receiptValidationFailed(String)
    case invalidRecordType(String)
    case corruptPackage(String)
    case offline
    case storage(String)

    public var errorDescription: String? {
        switch self {
        case .incompletePackage(let id): return "Package \(id) is marked incomplete and cannot be published."
        case .packageNotFound(let id): return "Package \(id) was not found in the outbox."
        case .duplicatePublication(let id): return "Package \(id) is already published."
        case .receiptMismatch(let expected, let actual): return "Receipt mismatch (expected \(expected), got \(actual))."
        case .receiptValidationFailed(let message): return "Receipt validation failed: \(message)"
        case .invalidRecordType(let type): return "Ignored record of type \(type)."
        case .corruptPackage(let message): return "Corrupt package: \(message)"
        case .offline: return "Cannot publish while offline."
        case .storage(let message): return "Outbox storage error: \(message)"
        }
    }
}

public protocol ScarecrowConnectivityProviding: Sendable {
    var isConnected: Bool { get }
    func addObserver(_ observer: @Sendable @escaping (Bool) -> Void) -> AnyCancellable
}

public final class ScarecrowSimpleConnectivityProvider: ScarecrowConnectivityProviding, @unchecked Sendable {
    private let lock = NSLock()
    private var _isConnected: Bool
    private let subject: CurrentValueSubject<Bool, Never>

    public init(isConnected: Bool = true) {
        self._isConnected = isConnected
        self.subject = CurrentValueSubject(isConnected)
    }

    public var isConnected: Bool {
        lock.withLock { _isConnected }
    }

    public func setConnected(_ value: Bool) {
        lock.withLock { _isConnected = value }
        subject.send(value)
    }

    public func addObserver(_ observer: @Sendable @escaping (Bool) -> Void) -> AnyCancellable {
        subject.sink(receiveValue: observer)
    }
}

public final class ScarecrowNetworkConnectivityProvider: ScarecrowConnectivityProviding, @unchecked Sendable {
    private let lock = NSLock()
    private let monitor = NWPathMonitor()
    private let monitorQueue = DispatchQueue(label: "com.zerodelta.scarecrow.connectivity")
    private let subject = CurrentValueSubject<Bool, Never>(false)
    private var connected = false

    public init() {
        monitor.pathUpdateHandler = { [weak self] path in
            guard let self else { return }
            let value = path.status == .satisfied
            lock.withLock { connected = value }
            subject.send(value)
        }
        monitor.start(queue: monitorQueue)
    }

    deinit { monitor.cancel() }

    public var isConnected: Bool { lock.withLock { connected } }

    public func addObserver(_ observer: @Sendable @escaping (Bool) -> Void) -> AnyCancellable {
        subject.removeDuplicates().sink(receiveValue: observer)
    }
}

public struct ScarecrowOutboxStatus: Equatable, Sendable {
    public enum State: String, Equatable, Sendable {
        case idle
        case journaling
        case publishing
        case retrying
        case syncingReceipts
        case offline
        case error
    }

    public let state: State
    public let message: String
    public let pendingCount: Int
    public let publishedCount: Int
    public let acknowledgedCount: Int
    public let activeSessionID: String?

    public init(
        state: State = .idle,
        message: String = "Idle",
        pendingCount: Int = 0,
        publishedCount: Int = 0,
        acknowledgedCount: Int = 0,
        activeSessionID: String? = nil
    ) {
        self.state = state
        self.message = message
        self.pendingCount = pendingCount
        self.publishedCount = publishedCount
        self.acknowledgedCount = acknowledgedCount
        self.activeSessionID = activeSessionID
    }
}

/// Durable CloudKit Outbox for iOS.
///
/// Implements INV-10 guarantees:
/// 1. Journals closed packages before publishing.
/// 2. Automatically publishes immutable assets after close or relaunch.
/// 3. Retries visibly on connectivity changes.
/// 4. Retains audio and event bytes until exact Mac receipt passes validation.
/// 5. Duplicate publication returns identical package identity and never deletes unacknowledged bytes.
/// 6. Receipt consumer accepts only exact Mac acknowledgement records and ignores non-ack / unknown records without publication loops.
/// 7. Outbox rejects publication for any package carrying `.incomplete` and retains its bytes.
public actor ScarecrowOutbox {
    public let outboxDirectory: URL
    private let transport: any ScarecrowCloudTransport
    private let cursorStore: any ScarecrowCursorStore
    private let connectivity: any ScarecrowConnectivityProviding
    private let zoneID: CKRecordZone.ID
    public let autoPublish: Bool

    private var records: [String: ScarecrowOutboxRecord] = [:]
    private var publishedResults: [String: ScarecrowUploadResult] = [:]
    public private(set) var status: ScarecrowOutboxStatus = .init()
    private var statusObserver: (@Sendable (ScarecrowOutboxStatus) -> Void)?
    private var connectivityCancellable: AnyCancellable?
    private let uploader: ScarecrowSessionUploader

    private var journalFileURL: URL {
        outboxDirectory.appendingPathComponent("outbox_journal.json")
    }

    public init(
        outboxDirectory: URL,
        transport: any ScarecrowCloudTransport,
        cursorStore: (any ScarecrowCursorStore)? = nil,
        connectivity: (any ScarecrowConnectivityProviding)? = nil,
        zoneID: CKRecordZone.ID = ScarecrowZoneConfig.defaultZoneID,
        autoPublish: Bool = true
    ) {
        self.outboxDirectory = outboxDirectory
        self.transport = transport
        self.cursorStore = cursorStore ?? ScarecrowFileCursorStore(directoryURL: outboxDirectory)
        let resolvedConnectivity = connectivity ?? ScarecrowSimpleConnectivityProvider(isConnected: true)
        self.connectivity = resolvedConnectivity
        self.zoneID = zoneID
        self.autoPublish = autoPublish
        self.uploader = ScarecrowSessionUploader(database: transport)
    }

    public func setStatusObserver(_ observer: (@Sendable (ScarecrowOutboxStatus) -> Void)?) {
        self.statusObserver = observer
    }

    public func start() async throws {
        try FileManager.default.createDirectory(at: outboxDirectory, withIntermediateDirectories: true)
        try await loadJournalAndDiscoverPackages()

        connectivityCancellable = connectivity.addObserver { [weak self] isConnected in
            Task { [weak self] in
                await self?.connectivityChanged(isConnected: isConnected)
            }
        }

        if autoPublish && connectivity.isConnected {
            _ = try? await publishAllPending()
            _ = try? await fetchAndProcessZoneReceipts()
        }
    }

    // MARK: - Package Journaling

    public func journalPackage(
        sessionID: String,
        createdAt: Date,
        audioSourceURL: URL,
        eventsAsset: ScarecrowEventsAsset? = nil,
        eventsSourceURL: URL? = nil
    ) async throws -> ScarecrowOutboxRecord {
        updateStatus(state: .journaling, message: "Journaling package \(sessionID)", activeSessionID: sessionID)

        try FileManager.default.createDirectory(at: outboxDirectory, withIntermediateDirectories: true)
        let packageDir = outboxDirectory.appendingPathComponent(sessionID, isDirectory: true)
        try FileManager.default.createDirectory(at: packageDir, withIntermediateDirectories: true)

        let incompleteSourceMarker = audioSourceURL.appendingPathExtension("incomplete")
        let isIncomplete = FileManager.default.fileExists(atPath: incompleteSourceMarker.path) ||
            FileManager.default.fileExists(atPath: packageDir.appendingPathComponent("audio.wav.incomplete").path) ||
            FileManager.default.fileExists(atPath: packageDir.appendingPathComponent(".incomplete").path)

        let targetAudioURL = packageDir.appendingPathComponent("audio.wav")
        if audioSourceURL != targetAudioURL && FileManager.default.fileExists(atPath: audioSourceURL.path) {
            if FileManager.default.fileExists(atPath: targetAudioURL.path) {
                try? FileManager.default.removeItem(at: targetAudioURL)
            }
            try FileManager.default.copyItem(at: audioSourceURL, to: targetAudioURL)
        }

        if isIncomplete {
            let incompleteMarker = packageDir.appendingPathComponent("audio.wav.incomplete")
            if !FileManager.default.fileExists(atPath: incompleteMarker.path) {
                try? Data("incomplete\n".utf8).write(to: incompleteMarker)
            }
        }

        guard FileManager.default.fileExists(atPath: targetAudioURL.path) else {
            throw ScarecrowOutboxError.corruptPackage("Audio file missing for \(sessionID)")
        }

        let audioData = try Data(contentsOf: targetAudioURL, options: .mappedIfSafe)
        let audioByteCount = Int64(audioData.count)
        let audioSHA256 = SHA256.hash(data: audioData).map { String(format: "%02x", $0) }.joined()

        var eventsFileName: String? = nil
        var eventsByteCount: Int64? = nil
        var eventsSHA256: String? = nil

        if let eventsAsset {
            let eventsData = try eventsAsset.canonicalJSONLData()
            let targetEventsURL = packageDir.appendingPathComponent("events.jsonl")
            try eventsData.write(to: targetEventsURL, options: .atomic)
            eventsFileName = "events.jsonl"
            eventsByteCount = Int64(eventsData.count)
            eventsSHA256 = try eventsAsset.sha256()
        } else if let eventsSourceURL, FileManager.default.fileExists(atPath: eventsSourceURL.path) {
            let targetEventsURL = packageDir.appendingPathComponent("events.jsonl")
            if eventsSourceURL != targetEventsURL {
                if FileManager.default.fileExists(atPath: targetEventsURL.path) {
                    try? FileManager.default.removeItem(at: targetEventsURL)
                }
                try FileManager.default.copyItem(at: eventsSourceURL, to: targetEventsURL)
            }
            let eventsData = try Data(contentsOf: targetEventsURL, options: .mappedIfSafe)
            eventsFileName = "events.jsonl"
            eventsByteCount = Int64(eventsData.count)
            eventsSHA256 = SHA256.hash(data: eventsData).map { String(format: "%02x", $0) }.joined()
        }

        var manifestDigest: String? = nil
        if !isIncomplete && audioByteCount > 0 {
            let made = try SessionManifestDocument.make(
                sessionID: sessionID,
                chunkSHA256: audioSHA256,
                chunkBytes: audioByteCount,
                eventsSHA256: eventsSHA256,
                eventsBytes: eventsByteCount,
                createdAt: createdAt
            )
            manifestDigest = made.manifestDigest
            let manifestURL = packageDir.appendingPathComponent("manifest.json")
            try made.document.canonicalData().write(to: manifestURL, options: .atomic)
        }

        let record = ScarecrowOutboxRecord(
            id: sessionID,
            sessionID: sessionID,
            createdAt: createdAt,
            audioFileName: "audio.wav",
            audioByteCount: audioByteCount,
            audioSHA256: audioSHA256,
            eventsFileName: eventsFileName,
            eventsByteCount: eventsByteCount,
            eventsSHA256: eventsSHA256,
            manifestDigest: manifestDigest,
            state: isIncomplete ? .failed : .queued,
            lastError: isIncomplete ? "Package is marked incomplete" : nil,
            retryCount: 0,
            updatedAt: Date(),
            isMarkedIncomplete: isIncomplete
        )

        records[sessionID] = record
        try saveJournal()
        updateStatus(state: .idle, message: "Journaled package \(sessionID)")

        return record
    }

    // MARK: - Publishing

    public func publish(
        sessionID: String,
        onProgress: (@Sendable (ScarecrowProgress) -> Void)? = nil
    ) async throws -> ScarecrowUploadResult {
        guard let record = records[sessionID] else {
            throw ScarecrowOutboxError.packageNotFound(sessionID)
        }

        let packageDir = outboxDirectory.appendingPathComponent(sessionID, isDirectory: true)
        let incompleteMarker = packageDir.appendingPathComponent("audio.wav.incomplete")
        let hasIncompleteFile = FileManager.default.fileExists(atPath: incompleteMarker.path) ||
            FileManager.default.fileExists(atPath: packageDir.appendingPathComponent(".incomplete").path)

        if record.isMarkedIncomplete || hasIncompleteFile {
            updateRecordState(sessionID: sessionID, state: .failed, error: "Package is marked incomplete")
            throw ScarecrowOutboxError.incompletePackage(sessionID)
        }

        // Idempotent duplicate publication check: return same identity
        if let existingResult = publishedResults[sessionID] {
            return existingResult
        }
        if record.state == .published || record.state == .acknowledged {
            let digest = record.manifestDigest ?? ""
            let result = ScarecrowUploadResult(
                sessionID: sessionID,
                manifestDigest: digest,
                chunkRecordName: ScarecrowRecordNames.chunk(sessionID: sessionID, manifestDigest: digest),
                manifestRecordName: ScarecrowRecordNames.manifest(sessionID: sessionID),
                eventsRecordName: record.eventsFileName != nil ? ScarecrowRecordNames.events(sessionID: sessionID, manifestDigest: digest) : nil
            )
            publishedResults[sessionID] = result
            return result
        }

        guard connectivity.isConnected else {
            updateRecordState(sessionID: sessionID, state: .failed, error: "Offline")
            updateStatus(state: .offline, message: "Offline — upload queued for retry", activeSessionID: sessionID)
            throw ScarecrowOutboxError.offline
        }

        let audioURL = packageDir.appendingPathComponent(record.audioFileName)
        guard FileManager.default.fileExists(atPath: audioURL.path) else {
            throw ScarecrowOutboxError.corruptPackage("Audio file not found at \(audioURL.path)")
        }

        var eventsURL: URL? = nil
        if let eventsFileName = record.eventsFileName {
            let url = packageDir.appendingPathComponent(eventsFileName)
            if FileManager.default.fileExists(atPath: url.path) {
                eventsURL = url
            }
        }
        let manifestURL = packageDir.appendingPathComponent("manifest.json")
        if !FileManager.default.fileExists(atPath: manifestURL.path) {
            let made = try SessionManifestDocument.make(
                sessionID: sessionID,
                chunkSHA256: record.audioSHA256,
                chunkBytes: record.audioByteCount,
                eventsSHA256: record.eventsSHA256,
                eventsBytes: record.eventsByteCount,
                createdAt: record.createdAt
            )
            try made.document.canonicalData().write(to: manifestURL, options: .atomic)
        }

        updateRecordState(sessionID: sessionID, state: .publishing, error: nil)
        updateStatus(state: .publishing, message: "Publishing package \(sessionID)", activeSessionID: sessionID)

        do {
            let result = try await uploader.upload(
                sessionID: sessionID,
                createdAt: record.createdAt,
                audioURL: audioURL,
                manifestURL: manifestURL,
                byteCount: record.audioByteCount,
                audioSHA256: record.audioSHA256,
                eventsURL: eventsURL,
                eventsSHA256: record.eventsSHA256,
                eventsByteCount: record.eventsByteCount,
                zoneID: zoneID,
                onProgress: { progress in
                    onProgress?(progress)
                }
            )

            publishedResults[sessionID] = result
            var updated = record
            updated.state = .published
            updated.manifestDigest = result.manifestDigest
            updated.updatedAt = Date()
            records[sessionID] = updated
            try saveJournal()

            updateStatus(state: .idle, message: "Published package \(sessionID)")
            return result
        } catch {
            var updated = record
            updated.state = .failed
            updated.lastError = error.localizedDescription
            updated.retryCount += 1
            updated.updatedAt = Date()
            records[sessionID] = updated
            try? saveJournal()

            updateStatus(state: .error, message: "Failed to publish \(sessionID): \(error.localizedDescription)")
            throw error
        }
    }

    public func publishAllPending(
        onProgress: (@Sendable (ScarecrowProgress) -> Void)? = nil
    ) async throws -> [ScarecrowUploadResult] {
        guard connectivity.isConnected else {
            updateStatus(state: .offline, message: "Offline — pending uploads retained")
            return []
        }

        let pending = records.values.filter {
            ($0.state == .queued || $0.state == .failed) && !$0.isMarkedIncomplete
        }.sorted { $0.createdAt < $1.createdAt }

        var results: [ScarecrowUploadResult] = []
        for package in pending {
            do {
                let result = try await publish(sessionID: package.sessionID, onProgress: onProgress)
                results.append(result)
            } catch {
                // Continue with remaining packages
                continue
            }
        }
        return results
    }

    // MARK: - Relaunch / Recovery

    public func relaunch() async throws -> [ScarecrowUploadResult] {
        try await loadJournalAndDiscoverPackages()

        // Reset any stuck .publishing states back to .queued
        for (id, record) in records where record.state == .publishing {
            var r = record
            r.state = .queued
            records[id] = r
        }
        try saveJournal()

        updateStatus(state: .idle, message: "Relaunch complete. Discovered \(pendingPackages().count) pending packages.")

        if connectivity.isConnected {
            return try await publishAllPending()
        }
        return []
    }

    // MARK: - Receipt Processing

    /// Validates and processes a CloudKit record.
    ///
    /// Accepts ONLY exact SessionAck records. Ignores SessionManifest, SessionChunk,
    /// SessionEvents, and unknown record types without entering publication loops.
    public func processReceiptRecord(_ record: CKRecord) async throws -> Bool {
        guard record.recordType == ScarecrowRecordType.sessionAck.rawValue else {
            // Requirement: ignore package or unknown record types without publication loops.
            return false
        }

        guard let sessionID = record["session_id"] as? String,
              let claimedReceiptDigest = record["receipt_digest"] as? String,
              let receiptAsset = record["receipt"] as? CKAsset,
              let receiptFileURL = receiptAsset.fileURL else {
            throw ScarecrowOutboxError.receiptValidationFailed("SessionAck record is missing required fields")
        }

        guard let outboxRecord = records[sessionID] else {
            throw ScarecrowOutboxError.packageNotFound(sessionID)
        }

        let receiptData = try Data(contentsOf: receiptFileURL)
        let receipt = try PhoneImportReceipt.decodeCanonical(receiptData)
        let actualReceiptDigest = try receipt.receiptDigest()

        guard actualReceiptDigest == claimedReceiptDigest else {
            throw ScarecrowOutboxError.receiptMismatch(
                expected: claimedReceiptDigest,
                actual: actualReceiptDigest
            )
        }

        guard let expectedManifestDigest = outboxRecord.manifestDigest else {
            throw ScarecrowOutboxError.receiptValidationFailed("Outbox record \(sessionID) has no manifest digest")
        }

        // Validate receipt fields against the journaled outbox package
        try receipt.validate(
            expectedSessionID: sessionID,
            expectedManifestDigest: expectedManifestDigest,
            expectedAudioSHA256: outboxRecord.audioSHA256,
            expectedAudioByteCount: outboxRecord.audioByteCount,
            expectedEventsSHA256: outboxRecord.eventsSHA256,
            expectedEventsByteCount: outboxRecord.eventsByteCount
        )

        // Exact Mac receipt validated! Safely purge local unacknowledged bytes.
        var updated = outboxRecord
        updated.state = .acknowledged
        updated.updatedAt = Date()
        records[sessionID] = updated
        try saveJournal()

        try purgePackageFiles(for: sessionID)
        updateStatus(state: .idle, message: "Acknowledged and purged package \(sessionID)")
        return true
    }

    public func fetchAndProcessZoneReceipts() async throws -> [String] {
        guard connectivity.isConnected else { return [] }
        updateStatus(state: .syncingReceipts, message: "Syncing receipts from CloudKit")

        var currentToken = try await cursorStore.loadToken(for: zoneID)
        var allRecords: [CKRecord] = []
        var finalToken: ScarecrowServerChangeToken?
        var moreComing = true

        while moreComing {
            let result: ScarecrowZoneChangesResult
            do {
                result = try await transport.fetchZoneChanges(zoneID: zoneID, since: currentToken)
            } catch ScarecrowCloudError.changeTokenExpired {
                try await cursorStore.resetToken(for: zoneID)
                currentToken = nil
                result = try await transport.fetchZoneChanges(zoneID: zoneID, since: nil)
            }
            allRecords.append(contentsOf: result.changedRecords)
            currentToken = result.serverChangeToken
            finalToken = result.serverChangeToken
            moreComing = result.moreComing
        }

        var acknowledgedSessions: [String] = []
        var receiptFailure: Error?
        for record in allRecords {
            if record.recordType == ScarecrowRecordType.sessionAck.rawValue {
                do {
                    if try await processReceiptRecord(record) {
                        if let sid = record["session_id"] as? String {
                            acknowledgedSessions.append(sid)
                        }
                    }
                } catch {
                    // Retain bytes on receipt validation failure
                    receiptFailure = error
                    break
                }
            }
            // Other record types are silently ignored without publication loops
        }

        if let receiptFailure {
            updateStatus(state: .error, message: "Receipt sync failed; retry is pending")
            throw receiptFailure
        }

        if let finalToken {
            try await cursorStore.saveToken(finalToken, for: zoneID)
        }

        updateStatus(state: .idle, message: "Receipt sync complete. Acknowledged \(acknowledgedSessions.count) packages.")
        return acknowledgedSessions
    }

    // MARK: - Connectivity

    public func connectivityChanged(isConnected: Bool) async {
        if isConnected {
            updateStatus(state: .retrying, message: "Connection restored. Retrying pending uploads...")
            if autoPublish {
                _ = try? await publishAllPending()
                _ = try? await fetchAndProcessZoneReceipts()
            }
        } else {
            updateStatus(state: .offline, message: "Offline — uploads paused")
        }
    }

    // MARK: - Retention and Queries

    nonisolated public func hasRetainedBytes(for sessionID: String) -> Bool {
        let packageDir = outboxDirectory.appendingPathComponent(sessionID, isDirectory: true)
        let audioURL = packageDir.appendingPathComponent("audio.wav")
        return FileManager.default.fileExists(atPath: audioURL.path)
    }

    public func package(for sessionID: String) -> ScarecrowOutboxRecord? {
        records[sessionID]
    }

    public func allPackages() -> [ScarecrowOutboxRecord] {
        Array(records.values).sorted { $0.createdAt < $1.createdAt }
    }

    public func pendingPackages() -> [ScarecrowOutboxRecord] {
        records.values.filter {
            ($0.state == .queued || $0.state == .failed) && !$0.isMarkedIncomplete
        }.sorted { $0.createdAt < $1.createdAt }
    }

    // MARK: - Internal Helpers

    private func purgePackageFiles(for sessionID: String) throws {
        let packageDir = outboxDirectory.appendingPathComponent(sessionID, isDirectory: true)
        let audioURL = packageDir.appendingPathComponent("audio.wav")
        let eventsURL = packageDir.appendingPathComponent("events.jsonl")
        let manifestURL = packageDir.appendingPathComponent("manifest.json")

        try? FileManager.default.removeItem(at: audioURL)
        try? FileManager.default.removeItem(at: eventsURL)
        try? FileManager.default.removeItem(at: manifestURL)
    }

    private func updateRecordState(sessionID: String, state: ScarecrowOutboxPackageState, error: String?) {
        guard var record = records[sessionID] else { return }
        record.state = state
        record.lastError = error
        record.updatedAt = Date()
        records[sessionID] = record
        try? saveJournal()
    }

    private func updateStatus(
        state: ScarecrowOutboxStatus.State,
        message: String,
        activeSessionID: String? = nil
    ) {
        let pending = records.values.filter { ($0.state == .queued || $0.state == .failed) && !$0.isMarkedIncomplete }.count
        let published = records.values.filter { $0.state == .published }.count
        let acknowledged = records.values.filter { $0.state == .acknowledged }.count

        let newStatus = ScarecrowOutboxStatus(
            state: state,
            message: message,
            pendingCount: pending,
            publishedCount: published,
            acknowledgedCount: acknowledged,
            activeSessionID: activeSessionID
        )
        self.status = newStatus
        statusObserver?(newStatus)
    }

    private func saveJournal() throws {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        encoder.dateEncodingStrategy = .iso8601
        let data = try encoder.encode(Array(records.values))
        try data.write(to: journalFileURL, options: .atomic)
    }

    private func loadJournalAndDiscoverPackages() async throws {
        if FileManager.default.fileExists(atPath: journalFileURL.path) {
            let data = try Data(contentsOf: journalFileURL)
            let decoder = JSONDecoder()
            decoder.dateDecodingStrategy = .iso8601
            let loadedRecords = try decoder.decode([ScarecrowOutboxRecord].self, from: data)
            for rec in loadedRecords {
                records[rec.sessionID] = rec
            }
        }

        // Scan outbox directory for any folders not yet in journal or with updated .incomplete state
        let contents = (try? FileManager.default.contentsOfDirectory(
            at: outboxDirectory,
            includingPropertiesForKeys: [.isDirectoryKey],
            options: [.skipsHiddenFiles]
        )) ?? []

        for item in contents {
            let sessionID = item.lastPathComponent
            if sessionID.hasSuffix(".json") { continue }

            var isDir: ObjCBool = false
            guard FileManager.default.fileExists(atPath: item.path, isDirectory: &isDir), isDir.boolValue else {
                continue
            }

            let incompleteMarker = item.appendingPathComponent("audio.wav.incomplete")
            let dotIncompleteMarker = item.appendingPathComponent(".incomplete")
            let isIncomplete = FileManager.default.fileExists(atPath: incompleteMarker.path) ||
                FileManager.default.fileExists(atPath: dotIncompleteMarker.path)

            let audioURL = item.appendingPathComponent("audio.wav")
            guard FileManager.default.fileExists(atPath: audioURL.path) else { continue }

            if var existing = records[sessionID] {
                if isIncomplete && !existing.isMarkedIncomplete {
                    existing.isMarkedIncomplete = true
                    existing.state = .failed
                    existing.lastError = "Package is marked incomplete"
                    records[sessionID] = existing
                }
            } else {
                let audioData = try Data(contentsOf: audioURL, options: .mappedIfSafe)
                let audioSHA = SHA256.hash(data: audioData).map { String(format: "%02x", $0) }.joined()

                var eventsFileName: String? = nil
                var eventsByteCount: Int64? = nil
                var eventsSHA256: String? = nil
                let eventsURL = item.appendingPathComponent("events.jsonl")
                if FileManager.default.fileExists(atPath: eventsURL.path) {
                    let eventsData = try Data(contentsOf: eventsURL, options: .mappedIfSafe)
                    eventsFileName = "events.jsonl"
                    eventsByteCount = Int64(eventsData.count)
                    eventsSHA256 = SHA256.hash(data: eventsData).map { String(format: "%02x", $0) }.joined()
                }

                let record = ScarecrowOutboxRecord(
                    id: sessionID,
                    sessionID: sessionID,
                    createdAt: Date(),
                    audioFileName: "audio.wav",
                    audioByteCount: Int64(audioData.count),
                    audioSHA256: audioSHA,
                    eventsFileName: eventsFileName,
                    eventsByteCount: eventsByteCount,
                    eventsSHA256: eventsSHA256,
                    state: isIncomplete ? .failed : .queued,
                    lastError: isIncomplete ? "Package is marked incomplete" : nil,
                    isMarkedIncomplete: isIncomplete
                )
                records[sessionID] = record
            }
        }
        try saveJournal()
    }
}
