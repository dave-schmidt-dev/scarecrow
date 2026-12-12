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
    let durability: ScarecrowRecordingDurability

    var records: [String: ScarecrowOutboxRecord] = [:]
    public private(set) var status: ScarecrowOutboxStatus = .init()
    private var statusObserver: (@Sendable (ScarecrowOutboxStatus) -> Void)?
    private var connectivityCancellable: AnyCancellable?
    private var activeDeliveryLeases: Set<String> = []
    private var activeResultQueries: Set<String> = []
    private var resultConnectivityObserver: AnyCancellable?
    var packageDirectories: [String: URL] = [:]
    var unresolvedJournalSnapshot: [String: ScarecrowOutboxRecord]?
    var durableJournalSnapshot: [String: ScarecrowOutboxRecord] = [:]
    var durableJournalData: Data?
    // Test-only seam for simulating a process stop after the durable
    // acknowledgement journal commit and before package-file deletion.
    var beforeAcknowledgedPackagePurge: (@Sendable (String) throws -> Void)?

    public init(
        outboxDirectory: URL,
        connectivity: (any ScarecrowConnectivityProviding)? = nil,
        nearbySender: (any ScarecrowNearbySending)? = nil,
        recordingLibrary: ScarecrowRecordingLibrary? = nil,
        durability: ScarecrowRecordingDurability = .init(),
        autoPublish: Bool = true
    ) {
        self.outboxDirectory = outboxDirectory
        let resolvedConnectivity = connectivity ?? ScarecrowSimpleConnectivityProvider(isConnected: true)
        self.connectivity = resolvedConnectivity
        self.nearbySender = nearbySender
        self.recordingLibrary = recordingLibrary
        self.durability = durability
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
        try resolveUncertainJournalWrite()
        try acquireDeliveryLease(sessionID)
        defer {
            releaseDeliveryLease(sessionID)
            // A cancelled sender has no failure to publish. Count its
            // retained row only after it is eligible to be tried again.
            if status.state == .publishing, status.activeSessionID == sessionID {
                updateStatus(state: .idle, message: "Transfer stopped. Recording retained.")
            }
        }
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
        if record.state == .acknowledged {
            try await finishAcknowledgement(for: record)
            return uploadResult(for: record)
        }
        guard let nearbySender else { throw ScarecrowOutboxError.pairingRequired }
        let selectedPairID = try validatedDestinationPairID(for: record, sender: nearbySender)
        let packageDirectory = try packageDirectory(for: sessionID)
        do {
            _ = try verifyStagedPackage(record, in: packageDirectory)
        } catch {
            await reportDeliveryFailure(sessionID: sessionID, error: error)
            throw error
        }
        let verifiedPairID = try validatedDestinationPairID(for: record, sender: nearbySender)
        guard verifiedPairID == selectedPairID else {
            throw ScarecrowOutboxError.destinationPairChanged
        }
        let requiresFirstSendProof = record.destinationPairID == nil || record.deliveryAttempted == false
        if requiresFirstSendProof, let recordingLibrary,
           !(await recordingLibrary.hasFirstSendEligibility(for: sessionID)) {
            throw ScarecrowOutboxError.ambiguousLegacyPackage
        }
        let deliveryRecord = try prepareDeliveryRecord(record, destinationPairID: selectedPairID)
        if let recordingLibrary {
            let consumed = try await recordingLibrary.consumeFirstSendEligibility(for: sessionID)
            if requiresFirstSendProof && !consumed {
                throw ScarecrowOutboxError.ambiguousLegacyPackage
            }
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
            // The durable row already holds its original binding and retry state.
            throw cancellation
        } catch let error as ScarecrowOutboxError where error == .destinationPairChanged {
            updateStatus(state: .error, message: error.localizedDescription, activeSessionID: sessionID)
            throw error
        } catch {
            await reportDeliveryFailure(sessionID: sessionID, error: error)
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

        let pending = pendingPackages()

        var results: [ScarecrowUploadResult] = []
        for package in pending {
            do {
                try await restoreLibraryPackageIfNeeded(sessionID: package.sessionID)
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
        eligiblePackages().sorted { $0.createdAt < $1.createdAt }
    }

    private func eligiblePackages() -> [ScarecrowOutboxRecord] {
        let activePairID = selectedDestinationPairID()
        return records.values.filter {
            ($0.state == .queued || $0.state == .failed || $0.state == .published) &&
                !activeDeliveryLeases.contains($0.sessionID) &&
                !$0.isMarkedIncomplete &&
                $0.failureDisposition != .contentInvalid &&
                localOnlyReason(for: $0, activePairID: activePairID) == nil
        }
    }

    /// Reasons are projected onto library rows without changing their durable
    /// transfer state or the paired Mac's rejection classification.
    public func localOnlyReasons() async -> [String: String] {
        let libraryRows = await recordingLibrary?.records ?? [:]
        let activePairID = selectedDestinationPairID()
        var reasons: [String: String] = [:]
        for record in records.values {
            reasons[record.sessionID] = localOnlyReason(for: record, activePairID: activePairID)
        }
        for saved in libraryRows.values where records[saved.sessionID] == nil &&
            saved.hasVerifiedIPhoneAsset && !saved.hasVerifiedMacAsset && !saved.isIncomplete &&
            !saved.isQuarantined && !saved.firstSendEligible {
            reasons[saved.sessionID] = ScarecrowOutboxError.ambiguousLegacyPackage.localizedDescription
        }
        return reasons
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

    /// Update each failure record independently so a second write failure
    /// cannot hide the integrity error, transport failure, or Mac rejection.
    private func reportDeliveryFailure(sessionID: String, error: Error) async {
        guard var updated = records[sessionID] else { return }
        let disposition = Self.failureDisposition(for: error)
        updated.state = .failed
        updated.lastError = error.localizedDescription
        updated.failureDisposition = disposition
        updated.retryCount += 1
        updated.updatedAt = Date()
        var proposed = records
        proposed[sessionID] = updated
        do {
            try saveJournal(proposedRecords: proposed)
        } catch {
            // Keep known bad staging out of use even if the journal rolled
            // back. Local faults can be rebuilt only from the verified library.
            if disposition != .retryableIO { records[sessionID] = updated }
        }
        let message: String
        if disposition == .contentInvalid {
            // Only the Mac's error frame is terminal.
            try? await recordingLibrary?.markTerminalDeliveryFailure(
                sessionID: sessionID, error: error.localizedDescription)
            message = "Package content was rejected by the paired Mac"
        } else {
            try? await recordingLibrary?.updateTransfer(
                sessionID: sessionID, state: .needsRetry, error: error.localizedDescription)
            message = disposition == .localFault
                ? "A delivery check failed on this iPhone. Retry to send again."
                : "Mac unavailable. Retry when nearby."
        }
        updateStatus(state: .error, message: message, activeSessionID: sessionID)
    }

    /// A Mac rejection can reach the library even when the outbox was full.
    /// Its quarantine only restricts future delivery, never authorizes cleanup.
    func applyMacRejection(from saved: ScarecrowRecordingLibraryRecord) {
        guard saved.quarantineReason == .macRejected,
              var row = records[saved.sessionID],
              row.state != .acknowledged, row.failureDisposition != .contentInvalid else { return }
        row.state = .failed
        row.failureDisposition = .contentInvalid
        row.lastError = saved.lastTransferError ??
            ScarecrowNearbyError.terminalContentInvalid("Package rejected").localizedDescription
        row.updatedAt = saved.updatedAt
        records[saved.sessionID] = row
    }

    private func validatedDestinationPairID(
        for record: ScarecrowOutboxRecord,
        sender: any ScarecrowNearbySending
    ) throws -> String {
        let selectedPairID = try sender.destinationPairID()
        if let destinationPairID = record.destinationPairID {
            guard selectedPairID == destinationPairID else {
                throw ScarecrowOutboxError.destinationPairChanged
            }
            return destinationPairID
        } else {
            guard record.deliveryAttempted == false else {
                throw ScarecrowOutboxError.ambiguousLegacyPackage
            }
            guard let selectedPairID else { throw ScarecrowOutboxError.pairingRequired }
            return selectedPairID
        }
    }

    private func prepareDeliveryRecord(
        _ record: ScarecrowOutboxRecord,
        destinationPairID: String
    ) throws -> ScarecrowOutboxRecord {
        guard record.destinationPairID == nil else { return record }
        var bound = record
        bound.destinationPairID = destinationPairID
        bound.deliveryAttempted = true
        bound.state = .queued
        bound.lastError = nil
        bound.failureDisposition = nil
        bound.updatedAt = Date()
        var proposed = records
        proposed[record.sessionID] = bound
        try saveJournal(proposedRecords: proposed)
        var inFlight = bound
        inFlight.state = .publishing
        return inFlight
    }

    private func selectedDestinationPairID() -> Result<String?, Error> {
        guard records.values.contains(where: {
            $0.destinationPairID != nil && $0.state != .acknowledged && $0.failureDisposition != .contentInvalid
        }) else { return .success(nil) }
        return Result { try nearbySender?.destinationPairID() }
    }

    private func localOnlyReason(
        for record: ScarecrowOutboxRecord,
        activePairID: Result<String?, Error>
    ) -> String? {
        guard record.state != .acknowledged,
              !record.isMarkedIncomplete,
              record.failureDisposition != .contentInvalid else { return nil }
        if let destinationPairID = record.destinationPairID {
            // A temporary lookup failure proves nothing about ownership.
            // Delivery always requires a fresh, successful selection check.
            guard case .success(let selected) = activePairID else { return nil }
            guard selected == destinationPairID else {
                return ScarecrowOutboxError.destinationPairChanged.localizedDescription
            }
            return nil
        }
        guard record.deliveryAttempted == false else {
            return ScarecrowOutboxError.ambiguousLegacyPackage.localizedDescription
        }
        return nil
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
            case .destinationPairChanged, .ambiguousLegacyPackage:
                return .localFault
            case .incompletePackage, .packageNotFound, .duplicatePublication, .invalidRecordType,
                 .offline, .pairingRequired, .storage:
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
        let pending = eligiblePackages().count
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
