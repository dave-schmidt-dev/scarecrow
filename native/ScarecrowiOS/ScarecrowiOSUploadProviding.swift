import Foundation
import ScarecrowShared

@MainActor
public protocol ScarecrowiOSUploadProviding: AnyObject, Sendable {
    var canReleaseCaptureStaging: Bool { get }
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
    func retryPersistedUpload(
        sessionID: String,
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws -> ScarecrowUploadResult?
}

public extension ScarecrowiOSUploadProviding {
    var canReleaseCaptureStaging: Bool { false }
    @MainActor
    func prepare() async throws {}

    @MainActor
    func recordingPackages() async throws -> [ScarecrowOutboxRecord] { [] }

    @MainActor
    func recordingLibraryRecords() async throws -> [ScarecrowRecordingLibraryRecord]? { nil }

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
    func retryPersistedUpload(
        sessionID: String,
        onProgress: @Sendable @escaping (ScarecrowProgress) -> Void
    ) async throws -> ScarecrowUploadResult? { nil }
}
