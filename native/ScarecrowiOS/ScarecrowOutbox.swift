import Combine
import CryptoKit
import Darwin
import Foundation
import Network
import ScarecrowShared

/// Durable nearby-only Outbox for iOS.
///
/// 1. Journals closed packages before publishing.
/// 2. Automatically publishes immutable assets after close or relaunch.
/// 3. Retries visibly on connectivity changes.
/// 4. Retains audio and event bytes until the exact Mac receipt passes validation.
/// 5. Duplicate publication returns identical package identity and never deletes unacknowledged bytes.
/// 6. Outbox rejects publication for any package carrying `.incomplete` and retains its bytes.
public actor ScarecrowOutbox {
    public let outboxDirectory: URL
    let connectivity: any ScarecrowConnectivityProviding
    private let nearbySender: (any ScarecrowNearbySending)?
    let recordingLibrary: ScarecrowRecordingLibrary?
    public let autoPublish: Bool

    var records: [String: ScarecrowOutboxRecord] = [:]
    public private(set) var status: ScarecrowOutboxStatus = .init()
    private var statusObserver: (@Sendable (ScarecrowOutboxStatus) -> Void)?
    private var connectivityCancellable: AnyCancellable?
    private var activeDeliveryLeases: Set<String> = []
    private var activeResultQueries: Set<String> = []
    private var resultConnectivityObserver: AnyCancellable?
    var packageDirectories: [String: URL] = [:]
    // Test-only seam for simulating a process stop after the durable
    // acknowledgement journal commit and before package-file deletion.
    var beforeAcknowledgedPackagePurge: (@Sendable (String) throws -> Void)?

    public init(
        outboxDirectory: URL,
        connectivity: (any ScarecrowConnectivityProviding)? = nil,
        nearbySender: (any ScarecrowNearbySending)? = nil,
        recordingLibrary: ScarecrowRecordingLibrary? = nil,
        autoPublish: Bool = true
    ) {
        self.outboxDirectory = outboxDirectory
        let resolvedConnectivity = connectivity ?? ScarecrowSimpleConnectivityProvider(isConnected: true)
        self.connectivity = resolvedConnectivity
        self.nearbySender = nearbySender
        self.recordingLibrary = recordingLibrary
        self.autoPublish = autoPublish
    }

    public func setStatusObserver(_ observer: (@Sendable (ScarecrowOutboxStatus) -> Void)?) {
        self.statusObserver = observer
    }

    public func setResultConnectivityObserver(_ observer: (@Sendable (Bool) -> Void)?) {
        resultConnectivityObserver?.cancel()
        resultConnectivityObserver = observer.map(connectivity.addObserver)
        if let observer { observer(connectivity.isConnected) }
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
        }
    }

    // MARK: - Publishing

    public func publish(
        sessionID: String,
        onProgress: (@Sendable (ScarecrowProgress) -> Void)? = nil
    ) async throws -> ScarecrowUploadResult {
        try await deliver(sessionID: sessionID, onProgress: onProgress)
    }

    /// Sends the journaled package directly to the paired Mac. Package bytes
    /// remain journaled until an exact receipt validates.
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
        guard let nearbySender else {
            throw ScarecrowOutboxError.storage("Pair a nearby Mac before sending")
        }
        // The authenticated destination is durable before the first upload
        // byte. A lost receipt followed by a re-pair can never rebind it.
        let deliveryRecord: ScarecrowOutboxRecord
        if record.destinationPairID == nil, let pairID = try nearbySender.destinationPairID() {
            var bound = record
            bound.destinationPairID = pairID
            records[sessionID] = bound
            try saveJournal()
            deliveryRecord = bound
        } else {
            deliveryRecord = record
        }
        updateStatus(
            state: .publishing,
            message: "Trying the paired Mac directly",
            activeSessionID: sessionID)
        let envelope: ScarecrowNearbyReceiptEnvelope
        do {
            envelope = try await nearbySender.send(
                record: deliveryRecord,
                packageDirectory: packageDirectory,
                onProgress: { progress in onProgress?(progress) })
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
            markPackageFailed(sessionID: sessionID, error: error)
            try? await recordingLibrary?.updateTransfer(sessionID: sessionID,
                state: .needsRetry, error: error.localizedDescription)
            let message = Self.failureDisposition(for: error) == .localFault
                ? "A delivery check failed on this iPhone. Retry to send again."
                : "Mac unavailable. Retry when nearby."
            updateStatus(state: .error, message: message, activeSessionID: sessionID)
            throw error
        }
        // Receipt validation, durable acknowledgement, and purge form the
        // direct-transfer commit. A failure after send returns a receipt
        // must remain visible and must not be mistaken for a transport failure.
        try await acceptExactReceipt(
            envelope.receipt,
            claimedDigest: envelope.receiptDigest,
            for: deliveryRecord)
        return uploadResult(for: record)
    }

    public func publishAllPending(
        onProgress: (@Sendable (ScarecrowProgress) -> Void)? = nil
    ) async throws -> [ScarecrowUploadResult] {
        guard connectivity.isConnected else {
            updateStatus(state: .offline, message: "Offline — pending uploads retained")
            return []
        }

        let pending = records.values.filter {
            ($0.state == .queued || $0.state == .failed || $0.state == .published) &&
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

    // MARK: - Connectivity

    public func connectivityChanged(isConnected: Bool) async {
        if isConnected {
            updateStatus(state: .retrying, message: "Connection restored. Retrying pending uploads...")
            if autoPublish {
                _ = try? await publishAllPending()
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
            ($0.state == .queued || $0.state == .failed || $0.state == .published) &&
                !$0.isMarkedIncomplete &&
                $0.failureDisposition != .contentInvalid
        }.sorted { $0.createdAt < $1.createdAt }
    }

    // MARK: - Saved results

    /// Ask the Mac that received this recording for its current versioned
    /// result. The original pair binding is mandatory; a re-paired phone keeps
    /// its last good result instead of claiming another Mac's answer.
    public func queryResults(
        sessionID: String,
        onProgress: (@Sendable (ScarecrowProgress) -> Void)? = nil
    ) async throws -> ScarecrowNearbyResultSnapshot {
        guard let record = records[sessionID] else {
            throw ScarecrowOutboxError.packageNotFound(sessionID)
        }
        guard !record.isMarkedIncomplete else {
            throw ScarecrowOutboxError.incompletePackage(sessionID)
        }
        guard record.failureDisposition != .contentInvalid else {
            throw ScarecrowNearbyResultError.notFound
        }
        guard let destinationPairID = record.destinationPairID else {
            throw ScarecrowNearbyResultError.notFound
        }
        guard let manifestDigest = record.manifestDigest,
              let querying = nearbySender as? any ScarecrowNearbyResultQuerying else {
            throw ScarecrowNearbyResultError.unsupported
        }
        guard record.state == .acknowledged,
              pendingPackages().isEmpty,
              activeDeliveryLeases.isEmpty else {
            throw ScarecrowNearbyResultError.busy
        }
        guard try querying.destinationPairID() == destinationPairID else {
            throw ScarecrowNearbyResultError.notFound
        }
        let source = try ScarecrowNearbyResultSource(
            pairID: destinationPairID,
            sessionID: sessionID,
            manifestDigest: manifestDigest)
        guard activeResultQueries.isEmpty,
              activeResultQueries.insert(sessionID).inserted else {
            throw ScarecrowNearbyResultError.busy
        }
        defer { activeResultQueries.remove(sessionID) }

        let incoming = try await querying.queryResult(
            source: source,
            onProgress: { progress in onProgress?(progress) })
        guard incoming.content.source == source else {
            throw ScarecrowNearbyResultError.invalidResult("result source changed")
        }
        guard record.destinationPairID == destinationPairID else {
            throw ScarecrowNearbyResultError.notFound
        }
        let stored = try storedResult(for: sessionID)
        if let stored {
            guard stored.content.source == source else {
                throw ScarecrowNearbyResultError.notFound
            }
            switch try ScarecrowNearbyResultRevisionPolicy.decide(
                storedRevision: stored.revision,
                storedContentDigest: stored.contentDigest,
                incoming: incoming) {
            case .stale, .duplicate:
                return stored
            case .accept:
                break
            }
        }
        // The live pairing generation is checked again at the atomic commit.
        guard try querying.destinationPairID() == destinationPairID,
              records[sessionID]?.destinationPairID == destinationPairID else {
            throw ScarecrowNearbyResultError.notFound
        }
        try persistResult(incoming, source: source, destinationPairID: destinationPairID)
        return incoming
    }

    public func storedResults(
        sessionID: String
    ) throws -> ScarecrowNearbyResultSnapshot? {
        guard let snapshot = try storedResult(for: sessionID) else { return nil }
        guard let record = records[sessionID],
              let destinationPairID = record.destinationPairID,
              let manifestDigest = record.manifestDigest,
              snapshot.content.source.pairID == destinationPairID,
              snapshot.content.source.sessionID == sessionID,
              snapshot.content.source.manifestDigest == manifestDigest else {
            return nil
        }
        return snapshot
    }

    // MARK: - Internal Helpers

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

    func acquireDeliveryLease(_ sessionID: String) throws {
        guard activeDeliveryLeases.insert(sessionID).inserted else {
            throw ScarecrowOutboxError.duplicatePublication(sessionID)
        }
    }

    func releaseDeliveryLease(_ sessionID: String) {
        activeDeliveryLeases.remove(sessionID)
    }

    func packageDirectory(for sessionID: String) throws -> URL {
        guard let directory = packageDirectories[sessionID] else {
            throw ScarecrowOutboxError.packageNotFound(sessionID)
        }
        return directory
    }

    func updateStatus(
        state: ScarecrowOutboxStatus.State,
        message: String,
        activeSessionID: String? = nil
    ) {
        let pending = records.values.filter {
            ($0.state == .queued || $0.state == .failed || $0.state == .published) &&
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
}
