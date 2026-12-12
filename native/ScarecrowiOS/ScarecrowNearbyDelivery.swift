import Combine
import CryptoKit
import Darwin
import Foundation
import Network
import ScarecrowShared

@MainActor
public final class LiveScarecrowiOSUploader: @unchecked Sendable, ScarecrowiOSUploadProviding {
    public var canReleaseCaptureStaging: Bool { true }
    public var canAttemptAutomaticDelivery: Bool { hasPairedMac() }
    private let hasPairedMac: @Sendable () -> Bool
    private let outbox: ScarecrowOutbox?
    private let recordingLibrary: ScarecrowRecordingLibrary
    private let startRecordingLibrary: @Sendable () async throws -> Void
    private let startOutbox: @Sendable () async throws -> Void
    private var isRecordingLibraryPrepared = false
    private var isOutboxPrepared = false

    public init(outboxDirectory: URL? = nil) {
        let applicationSupport = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first
            ?? FileManager.default.temporaryDirectory
        let scarecrowDirectory = applicationSupport.appendingPathComponent("Scarecrow", isDirectory: true)
        let resolvedOutboxDirectory = outboxDirectory ?? scarecrowDirectory
            .appendingPathComponent("Outbox", isDirectory: true)
        let keychain = ScarecrowNearbyKeychain(service: "com.zerodelta.scarecrow.ios.nearby")
        let recordingLibrary = ScarecrowRecordingLibrary(
            libraryDirectory: resolvedOutboxDirectory.deletingLastPathComponent()
                .appendingPathComponent("RecordingLibrary", isDirectory: true),
            migratingOutboxDirectory: resolvedOutboxDirectory)
        let outbox = ScarecrowOutbox(
            outboxDirectory: resolvedOutboxDirectory,
            connectivity: ScarecrowNetworkConnectivityProvider(),
            nearbySender: ScarecrowKeychainNearbySender(keychain: keychain),
            recordingLibrary: recordingLibrary,
            autoPublish: false)
        self.recordingLibrary = recordingLibrary
        self.outbox = outbox
        startRecordingLibrary = { try await recordingLibrary.start() }
        startOutbox = { try await outbox.start() }
        hasPairedMac = { (try? keychain.selectedPair()) != nil }
    }

    @_spi(Testing) public init(
        recordingLibrary: ScarecrowRecordingLibrary,
        startRecordingLibrary: @escaping @Sendable () async throws -> Void,
        startOutbox: @escaping @Sendable () async throws -> Void
    ) {
        self.recordingLibrary = recordingLibrary
        self.outbox = nil
        self.startRecordingLibrary = startRecordingLibrary
        self.startOutbox = startOutbox
        self.hasPairedMac = { false }
    }

    @_spi(Testing) public init(
        recordingLibrary: ScarecrowRecordingLibrary,
        outbox: ScarecrowOutbox,
        hasPairedMac: @escaping @Sendable () -> Bool = { true }
    ) {
        self.recordingLibrary = recordingLibrary
        self.outbox = outbox
        self.startRecordingLibrary = { try await recordingLibrary.start() }
        self.startOutbox = { try await outbox.start() }
        self.hasPairedMac = hasPairedMac
    }

    public func prepare() async throws {
        try await prepareRecordingLibrary()
        try await prepareOutbox()
    }

    public func upload(
        sessionID: String,
        createdAt: Date,
        audioURL: URL,
        manifestURL: URL,
        byteCount: Int64,
        audioSHA256: String,
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws -> ScarecrowUploadResult {
        try await prepare()
        let outbox = try deliveryOutbox()
        try await prepareDeliveryPackage(sessionID: sessionID)
        return try await outbox.deliver(sessionID: sessionID, onProgress: onProgress)
    }

    public func recordingPackages() async throws -> [ScarecrowOutboxRecord] {
        try await prepare()
        let outbox = try deliveryOutbox()
        return await outbox.allPackages()
    }

    public func recordingLibraryRecords() async throws -> [ScarecrowRecordingLibraryRecord]? {
        try await prepareRecordingLibrary()
        try await recordingLibrary.refreshUnavailableEventSidecars()
        return await recordingLibrary.allRecords()
    }

    public func recordingLocalOnlyReasons() async -> [String: String] {
        do {
            try await prepare()
            return await outbox?.localOnlyReasons() ?? [:]
        } catch {
            return [:]
        }
    }

    public func commitRecordingToLibrary(
        sessionID: String,
        createdAt: Date,
        audioURL: URL,
        displayTitle: String?,
        details: String?
    ) async throws {
        try await commitRecordingToLibrary(
            sessionID: sessionID,
            createdAt: createdAt,
            audioURL: audioURL,
            displayTitle: displayTitle,
            details: details,
            isIncomplete: false)
    }

    public func commitRecordingToLibrary(
        sessionID: String,
        createdAt: Date,
        audioURL: URL,
        displayTitle: String?,
        details: String?,
        isIncomplete: Bool
    ) async throws {
        try await prepareRecordingLibrary()
        _ = try await recordingLibrary.commitLocalRecording(
            sessionID: sessionID,
            createdAt: createdAt,
            audioSourceURL: audioURL,
            displayTitle: displayTitle,
            details: details,
            isIncomplete: isIncomplete)
    }

    public func commitRecordingToLibrary(
        sessionID: String,
        createdAt: Date,
        audioURL: URL,
        displayTitle: String?,
        details: String?,
        isIncomplete: Bool,
        eventsAsset: ScarecrowEventsAsset?
    ) async throws {
        try await prepareRecordingLibrary()
        let sourceURL: URL
        if !isIncomplete && !FileManager.default.fileExists(atPath: audioURL.path) {
            sourceURL = try await recordingLibrary.validatedAssetURL(for: sessionID)
        } else {
            sourceURL = audioURL
        }
        _ = try await recordingLibrary.commitLocalRecording(
            sessionID: sessionID,
            createdAt: createdAt,
            audioSourceURL: sourceURL,
            displayTitle: displayTitle,
            details: details,
            isIncomplete: isIncomplete,
            eventsAsset: eventsAsset)
        if !isIncomplete {
            try await prepareOutbox()
            try await prepareDeliveryPackage(sessionID: sessionID)
        }
    }

    public func renameRecording(sessionID: String, title: String?) async throws {
        try await prepareRecordingLibrary()
        try await recordingLibrary.rename(sessionID: sessionID, to: title)
    }

    public func editRecordingDetails(sessionID: String, details: String?) async throws {
        try await prepareRecordingLibrary()
        try await recordingLibrary.editDetails(sessionID: sessionID, details: details)
    }

    public func recordingAssetURL(sessionID: String) async throws -> URL {
        try await prepareRecordingLibrary()
        return try await recordingLibrary.validatedAssetURL(for: sessionID)
    }

    public func recoverLegacyIncompleteLocalRecord(
        sessionID: String,
        catchUp: ScarecrowTranscriptCatchUp
    ) async throws -> ScarecrowRecordingLibraryRecord {
        try await prepareRecordingLibrary()
        let recovered = try await recordingLibrary.recoverLegacyIncompleteLocalRecord(
            sessionID: sessionID, catchUp: catchUp)
        try await prepareOutbox()
        try await prepareDeliveryPackage(sessionID: sessionID)
        return recovered
    }

    public func shareableRecordingAssetURL(sessionID: String) async throws -> URL {
        try await prepareRecordingLibrary()
        return try await recordingLibrary.shareableAssetURL(for: sessionID)
    }

    public func savedLineDetail(sessionID: String) async throws -> ScarecrowSavedRecordingDetail {
        try await prepareRecordingLibrary()
        return try await recordingLibrary.savedLineDetail(for: sessionID)
    }

    public func storedPhoneResult(sessionID: String) async throws -> ScarecrowNearbyResultSnapshot? {
        try await prepare()
        let outbox = try deliveryOutbox()
        return try await outbox.storedResults(sessionID: sessionID)
    }

    public func queryPhoneResult(sessionID: String) async throws -> ScarecrowNearbyResultSnapshot {
        try await prepare()
        let outbox = try deliveryOutbox()
        return try await outbox.queryResults(sessionID: sessionID)
    }

    public func observeNearbyConnectivity(
        _ observer: @escaping @MainActor @Sendable (Bool) -> Void
    ) async {
        do {
            try await prepare()
            let outbox = try deliveryOutbox()
            await outbox.setResultConnectivityObserver { connected in
                Task { @MainActor in observer(connected) }
            }
        } catch {
            // Result delivery remains available through open, activation, and manual retry.
        }
    }

    public func retryPersistedUpload(
        sessionID: String,
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws -> ScarecrowUploadResult? {
        try await prepare()
        try await prepareDeliveryPackage(sessionID: sessionID)
        let outbox = try deliveryOutbox()
        return try await outbox.deliver(sessionID: sessionID, onProgress: onProgress)
    }

    /// Rebuild only missing packages, retaining immutable identity and terminal failures.
    private func prepareDeliveryPackage(sessionID: String) async throws {
        _ = try await recordingLibrary.validatedAssetURL(for: sessionID)
        _ = try await recordingLibrary.validatedEventSidecarURL(for: sessionID)
        let outbox = try deliveryOutbox()
        try await outbox.restoreLibraryPackageIfNeeded(sessionID: sessionID)
    }

    private func prepareRecordingLibrary() async throws {
        guard !isRecordingLibraryPrepared else { return }
        try await startRecordingLibrary()
        isRecordingLibraryPrepared = true
    }

    private func prepareOutbox() async throws {
        guard !isOutboxPrepared else { return }
        try await startOutbox()
        isOutboxPrepared = true
    }

    private func deliveryOutbox() throws -> ScarecrowOutbox {
        guard let outbox else {
            throw ScarecrowOutboxError.storage("Delivery outbox is unavailable")
        }
        return outbox
    }
}
