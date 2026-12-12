import Foundation
import ScarecrowShared

@MainActor
public protocol ScarecrowiOSUploadProviding: AnyObject, Sendable {
    var canReleaseCaptureStaging: Bool { get }
    /// True when a paired Mac exists, so an unprompted drain of pending
    /// recordings can reach it. Unpaired installs never auto-attempt.
    var canAttemptAutomaticDelivery: Bool { get }
    @MainActor
    func prepare() async throws

    @MainActor
    func upload(
        sessionID: String,
        createdAt: Date,
        audioURL: URL,
        manifestURL: URL,
        byteCount: Int64,
        audioSHA256: String,
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws -> ScarecrowUploadResult

    @MainActor
    func recordingPackages() async throws -> [ScarecrowOutboxRecord]

    @MainActor
    func recordingLibraryRecords() async throws -> [ScarecrowRecordingLibraryRecord]?

    @MainActor
    func recordingLocalOnlyReasons() async -> [String: String]

    @MainActor
    func commitRecordingToLibrary(
        sessionID: String,
        createdAt: Date,
        audioURL: URL,
        displayTitle: String?,
        details: String?
    ) async throws

    @MainActor
    func commitRecordingToLibrary(
        sessionID: String,
        createdAt: Date,
        audioURL: URL,
        displayTitle: String?,
        details: String?,
        isIncomplete: Bool
    ) async throws

    @MainActor
    func commitRecordingToLibrary(
        sessionID: String,
        createdAt: Date,
        audioURL: URL,
        displayTitle: String?,
        details: String?,
        isIncomplete: Bool,
        eventsAsset: ScarecrowEventsAsset?
    ) async throws

    @MainActor
    func renameRecording(sessionID: String, title: String?) async throws

    @MainActor
    func editRecordingDetails(sessionID: String, details: String?) async throws

    @MainActor
    func recordingAssetURL(sessionID: String) async throws -> URL

    @MainActor
    func recoverLegacyIncompleteLocalRecord(
        sessionID: String,
        catchUp: ScarecrowTranscriptCatchUp
    ) async throws -> ScarecrowRecordingLibraryRecord

    /// The verified audio for the share sheet, including quarantined rows.
    @MainActor
    func shareableRecordingAssetURL(sessionID: String) async throws -> URL

    /// Library-verified saved detail for transcript line playback.
    @MainActor
    func savedLineDetail(sessionID: String) async throws -> ScarecrowSavedRecordingDetail

    /// Returns a previously verified result for this recording, if one is saved.
    @MainActor
    func storedPhoneResult(sessionID: String) async throws -> ScarecrowNearbyResultSnapshot?

    /// Requests the latest result from the Mac that received this recording.
    @MainActor
    func queryPhoneResult(sessionID: String) async throws -> ScarecrowNearbyResultSnapshot

    /// Reports nearby connectivity changes so saved results can refresh on reconnect.
    @MainActor
    func observeNearbyConnectivity(
        _ observer: @escaping @MainActor @Sendable (Bool) -> Void
    ) async

    @MainActor
    func retryPersistedUpload(
        sessionID: String,
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws -> ScarecrowUploadResult?
}

public extension ScarecrowiOSUploadProviding {
    var canReleaseCaptureStaging: Bool { false }
    var canAttemptAutomaticDelivery: Bool { false }
    @MainActor
    func prepare() async throws {}

    @MainActor
    func recordingPackages() async throws -> [ScarecrowOutboxRecord] { [] }

    @MainActor
    func recordingLibraryRecords() async throws -> [ScarecrowRecordingLibraryRecord]? { nil }

    @MainActor
    func recordingLocalOnlyReasons() async -> [String: String] { [:] }

    @MainActor
    func commitRecordingToLibrary(
        sessionID: String,
        createdAt: Date,
        audioURL: URL,
        displayTitle: String?,
        details: String?
    ) async throws {}

    @MainActor
    func commitRecordingToLibrary(
        sessionID: String,
        createdAt: Date,
        audioURL: URL,
        displayTitle: String?,
        details: String?,
        isIncomplete: Bool
    ) async throws {
        try await commitRecordingToLibrary(
            sessionID: sessionID,
            createdAt: createdAt,
            audioURL: audioURL,
            displayTitle: displayTitle,
            details: details)
    }

    @MainActor
    func commitRecordingToLibrary(
        sessionID: String,
        createdAt: Date,
        audioURL: URL,
        displayTitle: String?,
        details: String?,
        isIncomplete: Bool,
        eventsAsset: ScarecrowEventsAsset?
    ) async throws {
        try await commitRecordingToLibrary(
            sessionID: sessionID,
            createdAt: createdAt,
            audioURL: audioURL,
            displayTitle: displayTitle,
            details: details,
            isIncomplete: isIncomplete)
    }

    @MainActor
    func renameRecording(sessionID: String, title: String?) async throws {}

    @MainActor
    func editRecordingDetails(sessionID: String, details: String?) async throws {}

    @MainActor
    func recordingAssetURL(sessionID: String) async throws -> URL {
        throw ScarecrowRecordingLibraryError.assetUnavailable(sessionID)
    }

    @MainActor
    func recoverLegacyIncompleteLocalRecord(
        sessionID: String,
        catchUp: ScarecrowTranscriptCatchUp
    ) async throws -> ScarecrowRecordingLibraryRecord {
        throw ScarecrowRecordingLibraryError.storage("legacy transcript recovery is unavailable")
    }

    @MainActor
    func shareableRecordingAssetURL(sessionID: String) async throws -> URL {
        try await recordingAssetURL(sessionID: sessionID)
    }

    @MainActor
    func savedLineDetail(sessionID: String) async throws -> ScarecrowSavedRecordingDetail {
        throw ScarecrowRecordingLibraryError.assetUnavailable(sessionID)
    }

    @MainActor
    func storedPhoneResult(sessionID: String) async throws -> ScarecrowNearbyResultSnapshot? { nil }

    @MainActor
    func queryPhoneResult(sessionID: String) async throws -> ScarecrowNearbyResultSnapshot {
        throw ScarecrowNearbyResultError.unsupported
    }

    @MainActor
    func observeNearbyConnectivity(
        _ observer: @escaping @MainActor @Sendable (Bool) -> Void
    ) async {}

    @MainActor
    func retryPersistedUpload(
        sessionID: String,
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws -> ScarecrowUploadResult? { nil }
}
