import CloudKit
import Combine
import CryptoKit
import Darwin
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
    private let nearbySender: (any ScarecrowNearbySending)?
    private let recordingLibrary: ScarecrowRecordingLibrary?
    public let deliveryPolicy: ScarecrowDeliveryPolicy
    public let autoPublish: Bool

    private var records: [String: ScarecrowOutboxRecord] = [:]
    private var publishedResults: [String: ScarecrowUploadResult] = [:]
    public private(set) var status: ScarecrowOutboxStatus = .init()
    private var statusObserver: (@Sendable (ScarecrowOutboxStatus) -> Void)?
    private var connectivityCancellable: AnyCancellable?
    private let uploader: ScarecrowSessionUploader
    private var activeDeliveryLeases: Set<String> = []
    private var packageDirectories: [String: URL] = [:]
    // Test-only seam for simulating a process stop after the durable
    // acknowledgement journal commit and before package-file deletion.
    private var beforeAcknowledgedPackagePurge: (@Sendable (String) throws -> Void)?

    private var journalFileURL: URL {
        outboxDirectory.appendingPathComponent("outbox_journal.json")
    }

    public init(
        outboxDirectory: URL,
        transport: any ScarecrowCloudTransport,
        cursorStore: (any ScarecrowCursorStore)? = nil,
        connectivity: (any ScarecrowConnectivityProviding)? = nil,
        nearbySender: (any ScarecrowNearbySending)? = nil,
        recordingLibrary: ScarecrowRecordingLibrary? = nil,
        zoneID: CKRecordZone.ID = ScarecrowZoneConfig.defaultZoneID,
        deliveryPolicy: ScarecrowDeliveryPolicy = .nearbyOnly,
        autoPublish: Bool = true
    ) {
        self.outboxDirectory = outboxDirectory
        self.transport = transport
        self.cursorStore = cursorStore ?? ScarecrowFileCursorStore(directoryURL: outboxDirectory)
        let resolvedConnectivity = connectivity ?? ScarecrowSimpleConnectivityProvider(isConnected: true)
        self.connectivity = resolvedConnectivity
        self.nearbySender = nearbySender
        self.recordingLibrary = recordingLibrary
        self.zoneID = zoneID
        self.deliveryPolicy = deliveryPolicy
        self.autoPublish = autoPublish
        self.uploader = ScarecrowSessionUploader(database: transport)
    }

    public func setStatusObserver(_ observer: (@Sendable (ScarecrowOutboxStatus) -> Void)?) {
        self.statusObserver = observer
    }

    internal func setBeforeAcknowledgedPackagePurge(
        _ hook: (@Sendable (String) throws -> Void)?) {
        beforeAcknowledgedPackagePurge = hook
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
        audioSourceURL: URL
    ) async throws -> ScarecrowOutboxRecord {
        _ = try ScarecrowCanonicalSessionID.validate(sessionID)
        updateStatus(state: .journaling, message: "Journaling package \(sessionID)", activeSessionID: sessionID)

        // The durable library owns the user-visible asset. Commit it before
        // creating transport staging so delivery cleanup can never remove the
        // only local copy.
        let libraryRecord: ScarecrowRecordingLibraryRecord?
        if let recordingLibrary {
            _ = try await recordingLibrary.commitLocalRecording(
                sessionID: sessionID,
                createdAt: createdAt,
                audioSourceURL: audioSourceURL)
            libraryRecord = await recordingLibrary.record(for: sessionID)
        } else {
            libraryRecord = nil
        }

        try FileManager.default.createDirectory(at: outboxDirectory, withIntermediateDirectories: true)
        let packageDir = outboxDirectory.appendingPathComponent(sessionID, isDirectory: true)
        try FileManager.default.createDirectory(at: packageDir, withIntermediateDirectories: true)

        let incompleteSourceMarker = audioSourceURL.appendingPathExtension("incomplete")
        let isIncomplete = libraryRecord?.isIncomplete == true ||
            FileManager.default.fileExists(atPath: incompleteSourceMarker.path) ||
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

        if let recordingLibrary, let libraryRecord,
           let eventsSourceURL = try await recordingLibrary.validatedEventSidecarURL(for: sessionID) {
            guard libraryRecord.eventsFileName == "iphone_events.jsonl",
                  let expectedBytes = libraryRecord.eventsByteCount,
                  let expectedSHA256 = libraryRecord.eventsSHA256 else {
                throw ScarecrowOutboxError.corruptPackage("Library event sidecar metadata is invalid for \(sessionID)")
            }
            let targetEventsURL = packageDir.appendingPathComponent("iphone_events.jsonl")
            if eventsSourceURL != targetEventsURL {
                if FileManager.default.fileExists(atPath: targetEventsURL.path) {
                    try? FileManager.default.removeItem(at: targetEventsURL)
                }
                try FileManager.default.copyItem(at: eventsSourceURL, to: targetEventsURL)
            }
            let eventsData = try Data(contentsOf: targetEventsURL, options: .mappedIfSafe)
            let actualSHA256 = SHA256.hash(data: eventsData).map { String(format: "%02x", $0) }.joined()
            guard Int64(eventsData.count) == expectedBytes, actualSHA256 == expectedSHA256 else {
                throw ScarecrowOutboxError.corruptPackage("Library event sidecar changed while staging \(sessionID)")
            }
            eventsFileName = "iphone_events.jsonl"
            eventsByteCount = expectedBytes
            eventsSHA256 = expectedSHA256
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
        packageDirectories[sessionID] = packageDir
        try saveJournal()
        updateStatus(state: .idle, message: "Journaled package \(sessionID)")

        return record
    }

    /// Reconstruction shares the delivery lease so two retries cannot replace
    /// immutable staging while another attempt is reading it. A package whose
    /// last attempt ended in a phone-side `localFault` is restaged from the
    /// library copy, so a retry does not re-read the same bad staging bytes.
    public func restoreLibraryPackageIfNeeded(sessionID: String) async throws {
        try acquireDeliveryLease(sessionID)
        defer { releaseDeliveryLease(sessionID) }
        let previous = records[sessionID]
        guard previous == nil || previous?.failureDisposition == .localFault else { return }
        guard let recordingLibrary,
              let record = await recordingLibrary.record(for: sessionID) else {
            throw ScarecrowOutboxError.packageNotFound(sessionID)
        }
        let audioURL = try await recordingLibrary.validatedAssetURL(for: sessionID)
        _ = try await recordingLibrary.validatedEventSidecarURL(for: sessionID)
        let restaged = try await journalPackage(sessionID: sessionID,
            createdAt: record.createdAt, audioSourceURL: audioURL)
        if let previous {
            var carried = restaged
            carried.retryCount = previous.retryCount
            records[sessionID] = carried
            try saveJournal()
        }
    }

    // MARK: - Publishing

    public func publish(
        sessionID: String,
        onProgress: (@Sendable (ScarecrowProgress) -> Void)? = nil
    ) async throws -> ScarecrowUploadResult {
        if deliveryPolicy == .nearbyOnly {
            return try await deliver(sessionID: sessionID, onProgress: onProgress)
        }
        try acquireDeliveryLease(sessionID)
        defer { releaseDeliveryLease(sessionID) }
        if let record = records[sessionID],
           record.failureDisposition == .contentInvalid {
            throw ScarecrowNearbyError.terminalContentInvalid(
                record.lastError ?? "Package content was rejected by the paired Mac")
        }
        return try await publishCloudKit(sessionID: sessionID, onProgress: onProgress)
    }

    /// Attempts direct paired delivery first and falls back to CloudKit under
    /// the same exclusive lease. Package bytes remain journaled until an exact
    /// receipt validates, regardless of which transport returns it.
    public func deliver(
        sessionID: String,
        onProgress: (@Sendable (ScarecrowProgress) -> Void)? = nil
    ) async throws -> ScarecrowUploadResult {
        try acquireDeliveryLease(sessionID)
        defer { releaseDeliveryLease(sessionID) }
        guard let record = records[sessionID] else {
            throw ScarecrowOutboxError.packageNotFound(sessionID)
        }
        guard !record.isMarkedIncomplete else {
            throw ScarecrowOutboxError.incompletePackage(sessionID)
        }
        guard record.failureDisposition != .contentInvalid else {
            throw ScarecrowNearbyError.terminalContentInvalid(
                record.lastError ?? "Package content was rejected by the paired Mac")
        }
        if record.state == .acknowledged { return uploadResult(for: record) }
        let packageDirectory = try packageDirectory(for: sessionID)
        do {
            try verifyStagedPackage(record, in: packageDirectory)
        } catch {
            markPackageFailed(sessionID: sessionID, error: error)
            try? await recordingLibrary?.updateTransfer(
                sessionID: sessionID, state: .needsRetry, error: error.localizedDescription)
            throw error
        }
        if let nearbySender {
            let directStartedAt = DispatchTime.now().uptimeNanoseconds
            let directProgress = ScarecrowProgressTracker()
            updateStatus(
                state: .publishing,
                message: "Trying the paired Mac directly",
                activeSessionID: sessionID)
            let envelope: ScarecrowNearbyReceiptEnvelope
            do {
                envelope = try await nearbySender.send(
                    record: record,
                    packageDirectory: packageDirectory,
                    onProgress: { progress in
                        directProgress.observeAndForwardIfActive(
                            progress,
                            onProgress: onProgress)
                    })
            } catch let cancellation as CancellationError {
                throw cancellation
            } catch let error as ScarecrowNearbyError
                where error.failureDisposition == .contentInvalid {
                // Only the Mac's `.error` frame reaches this terminal branch.
                markPackageFailed(sessionID: sessionID, error: error)
                try? await recordingLibrary?.markTerminalDeliveryFailure(
                    sessionID: sessionID,
                    error: error.localizedDescription)
                updateStatus(
                    state: .error,
                    message: "Package content was rejected by the paired Mac",
                    activeSessionID: sessionID)
                throw error
            } catch {
                if deliveryPolicy == .nearbyOnly {
                    markPackageFailed(sessionID: sessionID, error: error)
                    try? await recordingLibrary?.updateTransfer(sessionID: sessionID,
                        state: .needsRetry, error: error.localizedDescription)
                    let message = Self.failureDisposition(for: error) == .localFault
                        ? "A delivery check failed on this iPhone. Retry to send again."
                        : "Mac unavailable. Retry when nearby."
                    updateStatus(state: .error, message: message, activeSessionID: sessionID)
                    throw error
                }
                let directFloor = directProgress.beginFallback()
                onProgress?(.init(
                    phase: .validating,
                    message: "Direct transfer unavailable; using iCloud",
                    fraction: directFloor))
                updateStatus(
                    state: .retrying,
                    message: "Direct transfer unavailable; using iCloud",
                    activeSessionID: sessionID)
                ScarecrowLog.shared.warning(
                    ScarecrowLogCategory.outbox,
                    "boundary=direct_fallback outcome=started elapsed_ms=\(Self.elapsedMilliseconds(since: directStartedAt))")
                let fallbackProgress: (@Sendable (ScarecrowProgress) -> Void)? = onProgress.map { forward in
                    { @Sendable progress in
                        forward(Self.raising(progress, above: directFloor))
                    }
                }
                return try await publishCloudKit(sessionID: sessionID, onProgress: fallbackProgress)
            }
            // Receipt validation, durable acknowledgement, and purge form the
            // direct-transfer commit. A failure after send returns a receipt
            // must remain visible and must not be mistaken for a transport
            // failure that can safely fall through to CloudKit.
            try await acceptExactReceipt(
                envelope.receipt,
                claimedDigest: envelope.receiptDigest,
                for: record)
            return uploadResult(for: record)
        }
        guard deliveryPolicy.allowsCloud else {
            throw ScarecrowOutboxError.storage("Pair a nearby Mac before sending")
        }
        return try await publishCloudKit(sessionID: sessionID, onProgress: onProgress)
    }

    private nonisolated static func elapsedMilliseconds(since startedAt: UInt64) -> UInt64 {
        (DispatchTime.now().uptimeNanoseconds - startedAt) / 1_000_000
    }

    /// Maps the iCloud path's own 0...1 progress onto the range above the
    /// highest fraction the direct attempt already reported. Without this the
    /// bar advances during the direct transfer, then restarts from zero once
    /// CloudKit begins, which reads as the upload having been thrown away.
    private nonisolated static func raising(
        _ progress: ScarecrowProgress,
        above floor: Double
    ) -> ScarecrowProgress {
        guard floor > 0 else { return progress }
        return .init(
            phase: progress.phase,
            message: progress.message,
            fraction: floor + (1 - floor) * progress.fraction)
    }

    private func publishCloudKit(
        sessionID: String,
        onProgress: (@Sendable (ScarecrowProgress) -> Void)?
    ) async throws -> ScarecrowUploadResult {
        guard deliveryPolicy.allowsCloud else {
            throw ScarecrowOutboxError.storage("Cloud delivery is disabled")
        }
        guard let record = records[sessionID] else {
            throw ScarecrowOutboxError.packageNotFound(sessionID)
        }

        let packageDir = try packageDirectory(for: sessionID)
        let incompleteMarker = packageDir.appendingPathComponent("audio.wav.incomplete")
        let hasIncompleteFile = FileManager.default.fileExists(atPath: incompleteMarker.path) ||
            FileManager.default.fileExists(atPath: packageDir.appendingPathComponent(".incomplete").path)

        if record.isMarkedIncomplete || hasIncompleteFile {
            updateRecordState(sessionID: sessionID, state: .failed, error: "Package is marked incomplete")
            throw ScarecrowOutboxError.incompletePackage(sessionID)
        }

        // Idempotent duplicate publication check: return same identity.
        //
        // Both early returns must still close the progress stream. A caller
        // that already reported a fallback floor -- deliver() announces one at
        // the highest fraction the direct attempt reached -- otherwise leaves
        // the indicator frozen there while returning success, which reads as a
        // hang. Emitting .complete is honest here: the session is published.
        if let existingResult = publishedResults[sessionID] {
            onProgress?(.init(phase: .complete, message: "Already uploaded", fraction: 1))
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
            onProgress?(.init(phase: .complete, message: "Already uploaded", fraction: 1))
            return result
        }

        guard connectivity.isConnected else {
            updateRecordState(sessionID: sessionID, state: .failed, error: "Offline")
            updateStatus(state: .offline, message: "Offline — upload queued for retry", activeSessionID: sessionID)
            throw ScarecrowOutboxError.offline
        }

        let staged: (audioURL: URL, eventsURL: URL?)
        do {
            staged = try verifyStagedPackage(record, in: packageDir)
        } catch {
            markPackageFailed(sessionID: sessionID, error: error)
            throw error
        }
        let manifestURL = packageDir.appendingPathComponent("manifest.json")
        let made = try SessionManifestDocument.make(
            sessionID: sessionID,
            chunkSHA256: record.audioSHA256,
            chunkBytes: record.audioByteCount,
            eventsSHA256: record.eventsSHA256,
            eventsBytes: record.eventsByteCount,
            createdAt: record.createdAt
        )
        guard made.manifestDigest == record.manifestDigest else {
            throw ScarecrowOutboxError.corruptPackage("Manifest identity differs from the journal for \(sessionID)")
        }
        let expectedManifestData = try made.document.canonicalData()
        if FileManager.default.fileExists(atPath: manifestURL.path) {
            guard try Data(contentsOf: manifestURL, options: .mappedIfSafe) == expectedManifestData else {
                throw ScarecrowOutboxError.corruptPackage("Manifest bytes differ from the journal for \(sessionID)")
            }
        } else {
            try expectedManifestData.write(to: manifestURL, options: .atomic)
        }

        updateRecordState(sessionID: sessionID, state: .publishing, error: nil)
        try? await recordingLibrary?.updateTransfer(sessionID: sessionID, state: .sending)
        updateStatus(state: .publishing, message: "Publishing package \(sessionID)", activeSessionID: sessionID)

        do {
            let result = try await uploader.upload(
                sessionID: sessionID,
                createdAt: record.createdAt,
                audioURL: staged.audioURL,
                manifestURL: manifestURL,
                byteCount: record.audioByteCount,
                audioSHA256: record.audioSHA256,
                eventsURL: staged.eventsURL,
                eventsSHA256: record.eventsSHA256,
                eventsByteCount: record.eventsByteCount,
                zoneID: zoneID,
                onProgress: { progress in
                    onProgress?(progress)
                }
            )

            try validateReturnedManifestDigest(result.manifestDigest, for: record)
            publishedResults[sessionID] = result
            var updated = record
            updated.state = .published
            updated.updatedAt = Date()
            records[sessionID] = updated
            try saveJournal()
            try? await recordingLibrary?.updateTransfer(sessionID: sessionID, state: .awaitingReceipt)

            updateStatus(state: .idle, message: "Published package \(sessionID)")
            return result
        } catch {
            var updated = record
            updated.state = .failed
            updated.lastError = error.localizedDescription
            updated.failureDisposition = .retryableIO
            updated.retryCount += 1
            updated.updatedAt = Date()
            records[sessionID] = updated
            try? saveJournal()
            try? await recordingLibrary?.updateTransfer(
                sessionID: sessionID,
                state: .needsRetry,
                error: error.localizedDescription)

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
            ($0.state == .queued || $0.state == .failed ||
                (deliveryPolicy == .nearbyOnly && $0.state == .published)) &&
                !$0.isMarkedIncomplete &&
                $0.failureDisposition != .contentInvalid
        }.sorted { $0.createdAt < $1.createdAt }

        var results: [ScarecrowUploadResult] = []
        for package in pending {
            do {
                let result = try await deliver(sessionID: package.sessionID, onProgress: onProgress)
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

        let matches = records.values.filter {
            $0.sessionID == sessionID || $0.originalSessionID == sessionID
        }
        guard matches.count == 1, let outboxRecord = matches.first else {
            throw ScarecrowOutboxError.packageNotFound(sessionID)
        }

        try await acceptExactReceipt(
            Data(contentsOf: receiptFileURL),
            claimedDigest: claimedReceiptDigest,
            for: outboxRecord,
            expectedSessionID: sessionID)
        return true
    }

    public func fetchAndProcessZoneReceipts() async throws -> [String] {
        guard deliveryPolicy.allowsCloud, connectivity.isConnected else { return [] }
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
        guard let packageDir = safeDiscoveredPackageDirectories()[sessionID] else { return false }
        return FileManager.default.fileExists(atPath: packageDir.appendingPathComponent("audio.wav").path)
    }

    public func package(for sessionID: String) -> ScarecrowOutboxRecord? {
        records[sessionID]
    }

    public func allPackages() -> [ScarecrowOutboxRecord] {
        Array(records.values).sorted { $0.createdAt < $1.createdAt }
    }

    public func pendingPackages() -> [ScarecrowOutboxRecord] {
        records.values.filter {
            ($0.state == .queued || $0.state == .failed ||
                (deliveryPolicy == .nearbyOnly && $0.state == .published)) &&
                !$0.isMarkedIncomplete &&
                $0.failureDisposition != .contentInvalid
        }.sorted { $0.createdAt < $1.createdAt }
    }

    // MARK: - Internal Helpers

    private func purgePackageFiles(for sessionID: String) throws {
        let packageDir = try packageDirectory(for: sessionID)
        try beforeAcknowledgedPackagePurge?(sessionID)
        let audioURL = packageDir.appendingPathComponent("audio.wav")
        let eventsURL = packageDir.appendingPathComponent("iphone_events.jsonl")
        let manifestURL = packageDir.appendingPathComponent("manifest.json")

        for fileURL in [audioURL, eventsURL, manifestURL] {
            guard FileManager.default.fileExists(atPath: fileURL.path) else { continue }
            do {
                try FileManager.default.removeItem(at: fileURL)
            } catch {
                throw ScarecrowOutboxError.storage(
                    "Could not purge acknowledged package \(sessionID): \(error.localizedDescription)")
            }
        }
    }

    private func acceptExactReceipt(
        _ receiptData: Data,
        claimedDigest: String,
        for record: ScarecrowOutboxRecord,
        expectedSessionID: String? = nil
    ) async throws {
        _ = try PhoneImportReceipt.validateExact(
            data: receiptData,
            claimedDigest: claimedDigest,
            record: record,
            expectedSessionID: expectedSessionID)
        var updated = record
        updated.state = .acknowledged
        updated.failureDisposition = nil
        updated.updatedAt = Date()
        records[record.sessionID] = updated
        try saveJournal()
        try await recordingLibrary?.acknowledgeMacPresence(sessionID: record.sessionID)
        try purgePackageFiles(for: record.sessionID)
        updateStatus(state: .idle, message: "Acknowledged and purged package \(record.sessionID)")
    }

    private func uploadResult(for record: ScarecrowOutboxRecord) -> ScarecrowUploadResult {
        let digest = record.manifestDigest ?? ""
        return .init(
            sessionID: record.sessionID,
            manifestDigest: digest,
            chunkRecordName: ScarecrowRecordNames.chunk(sessionID: record.sessionID, manifestDigest: digest),
            manifestRecordName: ScarecrowRecordNames.manifest(sessionID: record.sessionID),
            eventsRecordName: record.eventsFileName == nil ? nil : ScarecrowRecordNames.events(
                sessionID: record.sessionID,
                manifestDigest: digest))
    }

    /// Ensures transport cannot change the immutable manifest identity that was
    /// committed to the outbox journal before publication.
    func validateReturnedManifestDigest(
        _ actualDigest: String,
        for record: ScarecrowOutboxRecord
    ) throws {
        guard actualDigest == record.manifestDigest else {
            throw ScarecrowOutboxError.receiptMismatch(
                expected: record.manifestDigest ?? "",
                actual: actualDigest)
        }
    }

    /// Reject staged file loss or mutation using the immutable identity written
    /// to the outbox journal. This runs before either direct or CloudKit
    /// transport, so neither path can publish bytes that differ from the
    /// library-verified sidecar captured at journal time.
    private func verifyStagedPackage(
        _ record: ScarecrowOutboxRecord,
        in packageDir: URL
    ) throws -> (audioURL: URL, eventsURL: URL?) {
        guard record.audioFileName == "audio.wav" else {
            throw ScarecrowOutboxError.corruptPackage("Unexpected audio filename for \(record.sessionID)")
        }
        let audioURL = packageDir.appendingPathComponent(record.audioFileName)
        guard isRegularFileWithoutFollowingSymlinks(audioURL) else {
            throw ScarecrowOutboxError.corruptPackage("Audio file is missing for \(record.sessionID)")
        }
        let audioData = try Data(contentsOf: audioURL, options: .mappedIfSafe)
        let audioDigest = SHA256.hash(data: audioData).map { String(format: "%02x", $0) }.joined()
        guard Int64(audioData.count) == record.audioByteCount, audioDigest == record.audioSHA256 else {
            throw ScarecrowOutboxError.corruptPackage("Audio bytes differ from the journal for \(record.sessionID)")
        }

        switch (record.eventsFileName, record.eventsByteCount, record.eventsSHA256) {
        case (nil, nil, nil):
            return (audioURL, nil)
        case ("iphone_events.jsonl", let expectedBytes?, let expectedSHA256?):
            let eventsURL = packageDir.appendingPathComponent("iphone_events.jsonl")
            guard isRegularFileWithoutFollowingSymlinks(eventsURL) else {
                throw ScarecrowOutboxError.corruptPackage("Events file is missing for \(record.sessionID)")
            }
            let eventsData = try Data(contentsOf: eventsURL, options: .mappedIfSafe)
            let eventsDigest = SHA256.hash(data: eventsData).map { String(format: "%02x", $0) }.joined()
            guard Int64(eventsData.count) == expectedBytes, eventsDigest == expectedSHA256 else {
                throw ScarecrowOutboxError.corruptPackage("Events bytes differ from the journal for \(record.sessionID)")
            }
            return (audioURL, eventsURL)
        default:
            throw ScarecrowOutboxError.corruptPackage("Events metadata is incomplete for \(record.sessionID)")
        }
    }

    private func markPackageFailed(sessionID: String, error: Error) {
        guard var updated = records[sessionID] else { return }
        updated.state = .failed
        updated.lastError = error.localizedDescription
        updated.failureDisposition = Self.failureDisposition(for: error)
        updated.retryCount += 1
        updated.updatedAt = Date()
        records[sessionID] = updated
        try? saveJournal()
    }

    /// Classifies a delivery error. Only a Mac rejection is terminal.
    public nonisolated static func failureDisposition(for error: Error) -> ScarecrowTransferFailureDisposition {
        if let nearby = error as? ScarecrowNearbyError {
            return nearby.failureDisposition
        }
        if let outbox = error as? ScarecrowOutboxError {
            switch outbox {
            case .receiptMismatch, .receiptValidationFailed, .corruptPackage:
                return .localFault
            case .incompletePackage, .packageNotFound, .duplicatePublication, .invalidRecordType, .offline, .storage:
                return .retryableIO
            }
        }
        return .retryableIO
    }

    /// Keeps a Mac rejection terminal across relaunch. Earlier builds also
    /// recorded phone-side check failures as `contentInvalid`; only the Mac's
    /// `.error` frame produces the `terminalContentInvalid` description, so
    /// any other text is reclassified as a retryable local fault.
    static func reloadedDisposition(of record: ScarecrowOutboxRecord) -> ScarecrowTransferFailureDisposition? {
        guard record.failureDisposition == .contentInvalid else { return record.failureDisposition }
        let macRejection = ScarecrowNearbyError.terminalContentInvalid("").localizedDescription
        return record.lastError?.hasPrefix(macRejection) == true ? .contentInvalid : .localFault
    }

    private func acquireDeliveryLease(_ sessionID: String) throws {
        guard activeDeliveryLeases.insert(sessionID).inserted else {
            throw ScarecrowOutboxError.duplicatePublication(sessionID)
        }
    }

    private func releaseDeliveryLease(_ sessionID: String) {
        activeDeliveryLeases.remove(sessionID)
    }

    private func packageDirectory(for sessionID: String) throws -> URL {
        guard let directory = packageDirectories[sessionID] else {
            throw ScarecrowOutboxError.packageNotFound(sessionID)
        }
        return directory
    }

    private nonisolated func safeDiscoveredPackageDirectories() -> [String: URL] {
        (try? discoveredPackageDirectories()) ?? [:]
    }

    private nonisolated func discoveredPackageDirectories() throws -> [String: URL] {
        let root = outboxDirectory.standardizedFileURL
        let entries = try FileManager.default.contentsOfDirectory(
            at: root,
            includingPropertiesForKeys: [.isSymbolicLinkKey, .isDirectoryKey],
            options: [.skipsHiddenFiles])
        var result: [String: URL] = [:]
        for entry in entries {
            let standardized = entry.standardizedFileURL
            guard standardized.deletingLastPathComponent() == root,
                  !entry.lastPathComponent.hasSuffix(".json") else { continue }
            let values = try entry.resourceValues(forKeys: [.isSymbolicLinkKey, .isDirectoryKey])
            guard values.isSymbolicLink != true else { throw ScarecrowNearbyError.integrityMismatch }
            guard values.isDirectory == true else { continue }
            result[entry.lastPathComponent] = entry
        }
        return result
    }

    private nonisolated func isRegularFileWithoutFollowingSymlinks(_ url: URL) -> Bool {
        var info = stat()
        return lstat(url.path, &info) == 0 && (info.st_mode & S_IFMT) == S_IFREG
    }

    private nonisolated func isRecoverableLegacyDirectoryName(_ value: String) -> Bool {
        guard !value.isEmpty, value != ".", value != "..", value.utf8.count <= 255 else { return false }
        return value.unicodeScalars.allSatisfy { scalar in
            scalar.isASCII && (
                CharacterSet.alphanumerics.contains(scalar) ||
                scalar == "-" || scalar == "_" || scalar == ".")
        }
    }

    private nonisolated func migratedSessionID(for legacyID: String) -> String {
        var bytes = Array(SHA256.hash(data: Data(legacyID.utf8)).prefix(16))
        bytes[6] = (bytes[6] & 0x0f) | 0x50
        bytes[8] = (bytes[8] & 0x3f) | 0x80
        let hex = bytes.map { String(format: "%02x", $0) }.joined()
        return "\(hex.prefix(8))-\(hex.dropFirst(8).prefix(4))-\(hex.dropFirst(12).prefix(4))-\(hex.dropFirst(16).prefix(4))-\(hex.dropFirst(20))"
    }

    private func updateRecordState(sessionID: String, state: ScarecrowOutboxPackageState, error: String?) {
        guard var record = records[sessionID] else { return }
        record.state = state
        record.lastError = error
        if state != .failed { record.failureDisposition = nil }
        record.updatedAt = Date()
        records[sessionID] = record
        try? saveJournal()
    }

    private func updateStatus(
        state: ScarecrowOutboxStatus.State,
        message: String,
        activeSessionID: String? = nil
    ) {
        let pending = records.values.filter {
            ($0.state == .queued || $0.state == .failed ||
                (deliveryPolicy == .nearbyOnly && $0.state == .published)) &&
                !$0.isMarkedIncomplete &&
                $0.failureDisposition != .contentInvalid
        }.count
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
        try durableAtomicWrite(data, to: journalFileURL)
    }

    /// Commits the journal contents before any acknowledged package bytes are
    /// removed. `Data.write(options: .atomic)` provides replacement semantics,
    /// but does not make the file or its directory durable across a sudden
    /// power loss. Keep the temporary file private, sync it, replace the
    /// journal, then sync the containing directory.
    private func durableAtomicWrite(_ data: Data, to url: URL) throws {
        let directory = url.deletingLastPathComponent()
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let temporaryURL = directory.appendingPathComponent(
            ".\(url.lastPathComponent).\(UUID().uuidString).tmp")
        let descriptor = open(temporaryURL.path, O_WRONLY | O_CREAT | O_EXCL, S_IRUSR | S_IWUSR)
        guard descriptor >= 0 else {
            throw ScarecrowOutboxError.storage(
                "Could not create journal temporary file: \(String(cString: strerror(errno)))")
        }
        var descriptorIsOpen = true

        do {
            try data.withUnsafeBytes { bytes in
                var offset = 0
                while offset < bytes.count {
                    let written = Darwin.write(
                        descriptor,
                        bytes.baseAddress!.advanced(by: offset),
                        bytes.count - offset)
                    guard written > 0 else {
                        throw ScarecrowOutboxError.storage(
                            "Could not write journal: \(String(cString: strerror(errno)))")
                    }
                    offset += written
                }
            }
            guard fsync(descriptor) == 0 else {
                throw ScarecrowOutboxError.storage(
                    "Could not sync journal: \(String(cString: strerror(errno)))")
            }
            guard close(descriptor) == 0 else {
                throw ScarecrowOutboxError.storage(
                    "Could not close journal: \(String(cString: strerror(errno)))")
            }
            descriptorIsOpen = false
            guard rename(temporaryURL.path, url.path) == 0 else {
                throw ScarecrowOutboxError.storage(
                    "Could not replace journal: \(String(cString: strerror(errno)))")
            }
            let directoryDescriptor = open(directory.path, O_RDONLY | O_DIRECTORY)
            guard directoryDescriptor >= 0 else {
                throw ScarecrowOutboxError.storage(
                    "Could not open journal directory: \(String(cString: strerror(errno)))")
            }
            guard fsync(directoryDescriptor) == 0 else {
                close(directoryDescriptor)
                throw ScarecrowOutboxError.storage(
                    "Could not sync journal directory: \(String(cString: strerror(errno)))")
            }
            guard close(directoryDescriptor) == 0 else {
                throw ScarecrowOutboxError.storage(
                    "Could not close journal directory: \(String(cString: strerror(errno)))")
            }
        } catch {
            if descriptorIsOpen { close(descriptor) }
            try? FileManager.default.removeItem(at: temporaryURL)
            throw error
        }
    }

    private func loadJournalAndDiscoverPackages() async throws {
        records.removeAll()
        packageDirectories.removeAll()
        var aliases: [String: String] = [:]
        let rawContents = try FileManager.default.contentsOfDirectory(
            at: outboxDirectory,
            includingPropertiesForKeys: [.isSymbolicLinkKey],
            options: [.skipsHiddenFiles])
        for item in rawContents where !item.lastPathComponent.hasSuffix(".json") {
            if try item.resourceValues(forKeys: [.isSymbolicLinkKey]).isSymbolicLink == true {
                throw ScarecrowNearbyError.integrityMismatch
            }
        }
        var contents = Array(try discoveredPackageDirectories().values)

        // Legacy builds used arbitrary session labels as directory names. Recover
        // only directories obtained from the contained directory enumeration, then
        // migrate them to a deterministic canonical UUID before any later lookup.
        for item in contents {
            let legacyID = item.lastPathComponent
            if (try? ScarecrowCanonicalSessionID.validate(legacyID)) != nil { continue }
            guard isRecoverableLegacyDirectoryName(legacyID) else {
                throw ScarecrowNearbyError.invalidFrame("unsafe legacy session directory")
            }
            let canonicalID = migratedSessionID(for: legacyID)
            let destination = outboxDirectory.appendingPathComponent(canonicalID, isDirectory: true)
            guard destination.standardizedFileURL.deletingLastPathComponent() == outboxDirectory.standardizedFileURL,
                  !FileManager.default.fileExists(atPath: destination.path) else {
                throw ScarecrowOutboxError.corruptPackage("Legacy package migration collision")
            }
            try FileManager.default.moveItem(at: item, to: destination)
            aliases[legacyID] = canonicalID
        }
        contents = Array(try discoveredPackageDirectories().values)

        for item in contents {
            let sessionID = item.lastPathComponent
            _ = try ScarecrowCanonicalSessionID.validate(sessionID)

            let values = try item.resourceValues(forKeys: [.isSymbolicLinkKey, .isDirectoryKey])
            guard values.isSymbolicLink != true else { throw ScarecrowNearbyError.integrityMismatch }

            var isDir: ObjCBool = false
            guard FileManager.default.fileExists(atPath: item.path, isDirectory: &isDir), isDir.boolValue else {
                continue
            }

            let incompleteMarker = item.appendingPathComponent("audio.wav.incomplete")
            let dotIncompleteMarker = item.appendingPathComponent(".incomplete")
            let isIncomplete = FileManager.default.fileExists(atPath: incompleteMarker.path) ||
                FileManager.default.fileExists(atPath: dotIncompleteMarker.path)

            let audioURL = item.appendingPathComponent("audio.wav")
            guard isRegularFileWithoutFollowingSymlinks(audioURL) else {
                if FileManager.default.fileExists(atPath: audioURL.path) {
                    throw ScarecrowNearbyError.integrityMismatch
                }
                continue
            }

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
                let eventsURL = item.appendingPathComponent("iphone_events.jsonl")
                if FileManager.default.fileExists(atPath: eventsURL.path) {
                    guard isRegularFileWithoutFollowingSymlinks(eventsURL) else {
                        throw ScarecrowNearbyError.integrityMismatch
                    }
                    let eventsData = try Data(contentsOf: eventsURL, options: .mappedIfSafe)
                    eventsFileName = "iphone_events.jsonl"
                    eventsByteCount = Int64(eventsData.count)
                    eventsSHA256 = SHA256.hash(data: eventsData).map { String(format: "%02x", $0) }.joined()
                }

                let record = ScarecrowOutboxRecord(
                    id: sessionID,
                    sessionID: sessionID,
                    originalSessionID: aliases.first { $0.value == sessionID }?.key,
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

        if FileManager.default.fileExists(atPath: journalFileURL.path) {
            let data = try Data(contentsOf: journalFileURL)
            let decoder = JSONDecoder()
            decoder.dateDecodingStrategy = .iso8601
            let loadedRecords = try decoder.decode([ScarecrowOutboxRecord].self, from: data)
            for loaded in loadedRecords {
                let sessionID: String
                let originalSessionID: String?
                if let canonical = try? ScarecrowCanonicalSessionID.validate(loaded.sessionID) {
                    sessionID = canonical
                    originalSessionID = loaded.originalSessionID
                } else {
                    sessionID = aliases[loaded.sessionID] ?? migratedSessionID(for: loaded.sessionID)
                    originalSessionID = loaded.originalSessionID ?? loaded.sessionID
                }
                guard var discovered = records[sessionID] else {
                    // Exact receipts purge package bytes, but the journal row is
                    // the durable recording catalog. Keep acknowledged history
                    // across relaunch even though there is no audio to discover.
                    if loaded.state == .acknowledged {
                        records[sessionID] = ScarecrowOutboxRecord(
                            id: sessionID,
                            sessionID: sessionID,
                            originalSessionID: originalSessionID,
                            createdAt: loaded.createdAt,
                            audioFileName: loaded.audioFileName,
                            audioByteCount: loaded.audioByteCount,
                            audioSHA256: loaded.audioSHA256,
                            eventsFileName: loaded.eventsFileName,
                            eventsByteCount: loaded.eventsByteCount,
                            eventsSHA256: loaded.eventsSHA256,
                            manifestDigest: loaded.manifestDigest,
                            state: .acknowledged,
                            lastError: nil,
                            retryCount: loaded.retryCount,
                            updatedAt: loaded.updatedAt,
                            isMarkedIncomplete: false)
                    }
                    continue
                }
                discovered = ScarecrowOutboxRecord(
                    id: sessionID,
                    sessionID: sessionID,
                    originalSessionID: originalSessionID ?? discovered.originalSessionID,
                    createdAt: loaded.createdAt,
                    // The journal is the identity authority. Filesystem
                    // discovery establishes only that a package exists; it
                    // must never rewrite the identity a prior process staged.
                    audioFileName: loaded.audioFileName,
                    audioByteCount: loaded.audioByteCount,
                    audioSHA256: loaded.audioSHA256,
                    eventsFileName: loaded.eventsFileName,
                    eventsByteCount: loaded.eventsByteCount,
                    eventsSHA256: loaded.eventsSHA256,
                    manifestDigest: loaded.manifestDigest,
                    state: loaded.state,
                    lastError: loaded.lastError,
                    retryCount: loaded.retryCount,
                    updatedAt: loaded.updatedAt,
                    isMarkedIncomplete: discovered.isMarkedIncomplete,
                    failureDisposition: Self.reloadedDisposition(of: loaded))
                records[sessionID] = discovered
            }
        }
        packageDirectories = try discoveredPackageDirectories()
        // A process can stop after the acknowledgement journal is durably
        // committed but before the package bytes are removed. Retry that
        // cleanup on relaunch, and only for records already marked acknowledged.
        for record in records.values where record.state == .acknowledged {
            if let recordingLibrary {
                try await recordingLibrary.acknowledgeMacPresence(sessionID: record.sessionID)
            }
            try purgePackageFiles(for: record.sessionID)
        }
        try saveJournal()
    }
}
