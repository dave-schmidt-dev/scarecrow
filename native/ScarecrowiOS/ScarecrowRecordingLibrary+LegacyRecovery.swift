import Foundation
import ScarecrowShared

extension ScarecrowRecordingLibrary {
    /// Reanalyzes a verified, local-only incomplete row and activates a separate derived sidecar.
    /// The source audio and any old event bytes remain unchanged.
    public func recoverLegacyIncompleteLocalRecord(
        sessionID: String,
        catchUp: ScarecrowTranscriptCatchUp
    ) async throws -> ScarecrowRecordingLibraryRecord {
        guard let record = records[sessionID] else {
            throw ScarecrowRecordingLibraryError.recordingNotFound(sessionID)
        }
        try validateLegacyRecoveryEligibility(record)
        try verifyNoOutboxIdentity(record.sessionID)
        let helper = await ScarecrowLegacyIncompleteRecovery(durability: durability)
        let revision = try await helper.stageRevision(
            record: record,
            libraryDirectory: libraryDirectory,
            catchUp: catchUp)
        return try promoteLegacyRecoveryRevision(revision)
    }

    private func promoteLegacyRecoveryRevision(
        _ revision: ScarecrowLegacyRecoveryRevision
    ) throws -> ScarecrowRecordingLibraryRecord {
        guard var record = records[revision.sessionID] else {
            throw ScarecrowRecordingLibraryError.recordingNotFound(revision.sessionID)
        }
        let originalRecord = record
        try validateLegacyRecoveryEligibility(record)
        guard record.audioSHA256 == revision.audioSHA256,
              record.eventsSHA256 == revision.sourceEventsSHA256,
              record.derivedEventsFileName == nil else {
            throw ScarecrowRecordingLibraryError.storage("recording changed while transcript recovery was running")
        }

        let recordDirectory = assetsDirectory.appendingPathComponent(record.sessionID, isDirectory: true)
        let resolvedRecordDirectory = recordDirectory.resolvingSymlinksInPath().standardizedFileURL
        guard resolvedRecordDirectory.deletingLastPathComponent()
                == assetsDirectory.resolvingSymlinksInPath().standardizedFileURL,
              resolvedRecordDirectory.lastPathComponent == record.sessionID else {
            throw ScarecrowRecordingLibraryError.storage("recording assets are outside the library")
        }
        let audioURL = recordDirectory.appendingPathComponent("audio.wav")
        guard Self.isRegularFileWithoutFollowingSymlinks(audioURL),
              audioURL.resolvingSymlinksInPath().deletingLastPathComponent().standardizedFileURL == resolvedRecordDirectory else {
            throw ScarecrowRecordingLibraryError.storage("recording audio is outside the library")
        }
        let audioIdentity = try ScarecrowBoundedFileSHA256.identity(at: audioURL)
        guard audioIdentity.byteCount == record.audioByteCount,
              audioIdentity.sha256 == record.audioSHA256 else {
            throw ScarecrowRecordingLibraryError.corruptAsset(record.sessionID)
        }
        try verifyOriginalSidecarForPromotion(record, recordDirectory: recordDirectory)
        try verifyNoOutboxIdentity(record.sessionID)

        if let fileName = revision.fileName {
            guard fileName == "RecoveryRevisions/recovered-\(record.audioSHA256).jsonl",
                  let byteCount = revision.byteCount,
                  let sha256 = revision.sha256,
                  revision.appendedTranscriptCount > 0 else {
                throw ScarecrowRecordingLibraryError.storage("invalid derived event revision metadata")
            }
            let revisionURL = recordDirectory.appendingPathComponent(fileName)
            let resolvedRevisionDirectory = revisionURL.deletingLastPathComponent().resolvingSymlinksInPath().standardizedFileURL
            guard resolvedRevisionDirectory == resolvedRecordDirectory
                    .appendingPathComponent("RecoveryRevisions", isDirectory: true).standardizedFileURL else {
                throw ScarecrowRecordingLibraryError.storage("derived event revision is outside the recording library")
            }
            guard Self.isRegularFileWithoutFollowingSymlinks(revisionURL) else {
                throw ScarecrowRecordingLibraryError.assetUnavailable(record.sessionID)
            }
            let data = try Data(contentsOf: revisionURL, options: .mappedIfSafe)
            guard Int64(data.count) == byteCount, Self.sha256(data) == sha256 else {
                throw ScarecrowRecordingLibraryError.corruptAsset(record.sessionID)
            }
            _ = try ScarecrowEventsAsset.decodeCanonicalJSONL(data)
            if record.eventsSHA256 != nil {
                let originalURL = recordDirectory.appendingPathComponent("iphone_events.jsonl")
                let originalData = try Data(contentsOf: originalURL, options: .mappedIfSafe)
                guard data.starts(with: originalData) else {
                    throw ScarecrowRecordingLibraryError.storage("derived revision does not retain the original event bytes")
                }
            }
            record.originalEventsFileName = record.eventsFileName
            record.originalEventsByteCount = record.eventsByteCount
            record.originalEventsSHA256 = record.eventsSHA256
            record.eventsFileName = "iphone_events.jsonl"
            record.eventsByteCount = byteCount
            record.eventsSHA256 = sha256
            record.derivedEventsFileName = fileName
        } else {
            guard revision.byteCount == nil, revision.sha256 == nil,
                  revision.appendedTranscriptCount == 0 else {
                throw ScarecrowRecordingLibraryError.storage("missing derived event revision metadata")
            }
        }
        record.isIncomplete = false
        record.isEventSidecarUnavailable = false
        record.updatedAt = Date()

        records[record.sessionID] = record
        do {
            try saveJournal()
        } catch {
            records[record.sessionID] = originalRecord
            throw error
        }
        return record
    }

    private func validateLegacyRecoveryEligibility(_ record: ScarecrowRecordingLibraryRecord) throws {
        guard (try? ScarecrowCanonicalSessionID.validate(record.sessionID)) != nil,
              record.id == record.sessionID,
              record.audioFileName == "audio.wav",
              record.audioByteCount > 0,
              record.audioSHA256.count == 64,
              record.audioSHA256.allSatisfy(\.isHexDigit),
              record.hasVerifiedIPhoneAsset,
              record.isIncomplete,
              !record.isQuarantined,
              !record.hasVerifiedMacAsset,
              record.transferState == .waiting,
              record.derivedEventsFileName == nil else {
            throw ScarecrowRecordingLibraryError.storage("recording is not eligible for local transcript recovery")
        }
    }

    private func verifyOriginalSidecarForPromotion(
        _ record: ScarecrowRecordingLibraryRecord,
        recordDirectory: URL
    ) throws {
        let hasMetadata = record.eventsFileName != nil || record.eventsByteCount != nil || record.eventsSHA256 != nil
        guard hasMetadata else { return }
        guard record.eventsFileName == "iphone_events.jsonl",
              let byteCount = record.eventsByteCount,
              let sha256 = record.eventsSHA256,
              byteCount >= 0,
              sha256.count == 64,
              sha256.allSatisfy(\.isHexDigit) else {
            throw ScarecrowRecordingLibraryError.storage("original event sidecar metadata is invalid")
        }
        let sourceURL = recordDirectory.appendingPathComponent("iphone_events.jsonl")
        guard Self.isRegularFileWithoutFollowingSymlinks(sourceURL) else {
            throw ScarecrowRecordingLibraryError.assetUnavailable(record.sessionID)
        }
        let source = try Data(contentsOf: sourceURL, options: .mappedIfSafe)
        guard Self.matches(data: source, byteCount: byteCount, sha256: sha256) else {
            throw ScarecrowRecordingLibraryError.corruptAsset(record.sessionID)
        }
    }

    private func verifyNoOutboxIdentity(_ sessionID: String) throws {
        guard let outboxDirectory else {
            throw ScarecrowRecordingLibraryError.storage("outbox identity cannot be checked for this recording")
        }
        let packageDirectory = outboxDirectory.appendingPathComponent(sessionID, isDirectory: true)
        guard !FileManager.default.fileExists(atPath: packageDirectory.path) else {
            throw ScarecrowRecordingLibraryError.storage("recording already has an outbox identity")
        }
        let journalURL = outboxDirectory.appendingPathComponent("outbox_journal.json")
        guard FileManager.default.fileExists(atPath: journalURL.path) else { return }
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601
        let outbox = try decoder.decode([ScarecrowOutboxRecord].self, from: Data(contentsOf: journalURL))
        guard !outbox.contains(where: { $0.sessionID == sessionID }) else {
            throw ScarecrowRecordingLibraryError.storage("recording already has an outbox identity")
        }
    }

    private static func isRegularFileWithoutFollowingSymlinks(_ url: URL) -> Bool {
        guard let values = try? url.resourceValues(forKeys: [.isRegularFileKey, .isSymbolicLinkKey]) else {
            return false
        }
        return values.isRegularFile == true && values.isSymbolicLink != true
    }
}
