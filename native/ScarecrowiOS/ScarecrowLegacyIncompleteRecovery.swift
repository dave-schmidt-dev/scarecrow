import CryptoKit
import Darwin
import Foundation
import ScarecrowShared

enum ScarecrowBoundedFileSHA256 {
    static func identity(at url: URL) throws -> (byteCount: Int64, sha256: String) {
        let handle = try FileHandle(forReadingFrom: url)
        defer { try? handle.close() }

        var byteCount: Int64 = 0
        var hasher = SHA256()
        while let chunk = try handle.read(upToCount: 64 * 1024), !chunk.isEmpty {
            let (nextByteCount, overflow) = byteCount.addingReportingOverflow(Int64(chunk.count))
            guard !overflow else {
                throw ScarecrowRecordingLibraryError.storage("recording audio is too large to validate")
            }
            byteCount = nextByteCount
            hasher.update(data: chunk)
        }
        let digest = hasher.finalize().map { String(format: "%02x", $0) }.joined()
        return (byteCount, digest)
    }
}

/// Fully verified sidecar revision staged for an incomplete, local-only row.
struct ScarecrowLegacyRecoveryRevision: Sendable, Equatable {
    let sessionID: String
    let audioSHA256: String
    let sourceEventsSHA256: String?
    let fileName: String?
    let byteCount: Int64?
    let sha256: String?
    let appendedTranscriptCount: Int
}

/// Rebuilds transcript coverage without rewriting the WAV or old sidecar.
@MainActor
final class ScarecrowLegacyIncompleteRecovery {
    private let durability: ScarecrowRecordingDurability

    init(durability: ScarecrowRecordingDurability = .init()) {
        self.durability = durability
    }

    func stageRevision(
        record: ScarecrowRecordingLibraryRecord,
        libraryDirectory: URL,
        catchUp: ScarecrowTranscriptCatchUp
    ) async throws -> ScarecrowLegacyRecoveryRevision {
        try validateEligibility(record)
        let recordDirectory = libraryDirectory.appendingPathComponent("Assets", isDirectory: true)
            .appendingPathComponent(record.sessionID, isDirectory: true)
        let resolvedAssetsDirectory = recordDirectory.deletingLastPathComponent().resolvingSymlinksInPath().standardizedFileURL
        let resolvedRecordDirectory = recordDirectory.resolvingSymlinksInPath().standardizedFileURL
        guard resolvedRecordDirectory.deletingLastPathComponent() == resolvedAssetsDirectory,
              resolvedRecordDirectory.lastPathComponent == record.sessionID else {
            throw ScarecrowRecordingLibraryError.storage("recording assets are outside the library")
        }
        let audioURL = recordDirectory.appendingPathComponent("audio.wav")
        guard Self.isRegularFileWithoutFollowingSymlinks(audioURL),
              audioURL.resolvingSymlinksInPath().deletingLastPathComponent().standardizedFileURL == resolvedRecordDirectory else {
            throw ScarecrowRecordingLibraryError.assetUnavailable(record.sessionID)
        }
        let audioIdentity = try ScarecrowBoundedFileSHA256.identity(at: audioURL)
        guard audioIdentity.byteCount == record.audioByteCount,
              audioIdentity.sha256 == record.audioSHA256 else {
            throw ScarecrowRecordingLibraryError.corruptAsset(record.sessionID)
        }

        let (originalEvents, originalBytes, sourceEventsDigest) = try loadOriginalEvents(for: record, in: recordDirectory)
        let result = try await catchUp.transcribeClosedCapture(audioURL: audioURL)
        defer { try? result.generation.discard() }

        let existingTranscriptRanges = originalEvents.compactMap { event -> Range<Int64>? in
            guard event.kind == .transcriptSegment, let metadata = event.metadata,
                  let start = metadata[ScarecrowEventMetadataKey.rangeStartMilliseconds].flatMap(Int64.init),
                  let end = metadata[ScarecrowEventMetadataKey.rangeEndMilliseconds].flatMap(Int64.init),
                  start >= 0, end >= start,
                  start <= Int64.max / 16, end <= Int64.max / 16 else { return nil }
            return (start * 16)..<(end * 16)
        }
        let untimedTranscriptTexts = Set(originalEvents.compactMap { event -> String? in
            guard event.kind == .transcriptSegment,
                  event.metadata?[ScarecrowEventMetadataKey.rangeStartMilliseconds] == nil,
                  let text = event.text else { return nil }
            return Self.normalizedText(text)
        })
        let uncoveredRanges = Self.complement(of: existingTranscriptRanges, through: result.capturedSampleFrameCount)
        var commitSequence = originalEvents.compactMap {
            $0.metadata?[ScarecrowEventMetadataKey.commitSequence].flatMap(Int64.init)
        }.max() ?? 0
        var appendedTranscriptCount = 0
        let fileName = "RecoveryRevisions/recovered-\(record.audioSHA256).jsonl"
        let revisionURL = recordDirectory.appendingPathComponent(fileName)
        let revisionsDirectory = revisionURL.deletingLastPathComponent()
        try FileManager.default.createDirectory(at: revisionsDirectory, withIntermediateDirectories: true)
        guard revisionsDirectory.resolvingSymlinksInPath().standardizedFileURL
                == resolvedRecordDirectory.appendingPathComponent("RecoveryRevisions", isDirectory: true).standardizedFileURL else {
            throw ScarecrowRecordingLibraryError.storage("derived event revision is outside the recording library")
        }
        let writer = try ScarecrowLegacySidecarWriter(destination: revisionURL, sourceAudioDigest: record.audioSHA256)
        defer { writer.abort() }
        if let originalBytes { try writer.append(originalBytes) }
        var needsSeparator = false
        if let lastByte = originalBytes?.last { needsSeparator = lastByte != 0x0A }
        try result.generation.forEachTranscript { transcript in
            guard let range = ScarecrowTranscriptCatchUp.sampleFrameRange(for: transcript),
                  range.upperBound <= result.capturedSampleFrameCount,
                  !untimedTranscriptTexts.contains(Self.normalizedText(transcript.text)),
                  uncoveredRanges.contains(where: { $0.lowerBound <= range.lowerBound && $0.upperBound >= range.upperBound }) else {
                return
            }
            guard commitSequence < Int64.max else {
                throw ScarecrowRecordingLibraryError.storage("legacy event sequence is out of range")
            }
            commitSequence += 1
            let startMilliseconds = range.lowerBound / 16
            let endMilliseconds = range.upperBound / 16
            let event = ScarecrowSessionEvent.transcriptSegment(
                text: transcript.text,
                rangeStartMilliseconds: startMilliseconds,
                rangeEndMilliseconds: endMilliseconds,
                captureOffsetMilliseconds: startMilliseconds,
                commitSequence: commitSequence,
                sourceID: "legacy-file-catch-up",
                wavFrameTimelineVersion: 1,
                timestamp: record.createdAt.addingTimeInterval(transcript.startSeconds),
                id: "legacy-catchup-\(Self.eventDigest(record.sessionID, range, transcript.text))")
            if needsSeparator {
                try writer.append(Data([0x0A]))
                needsSeparator = false
            }
            try writer.append(ScarecrowEventsAsset(events: [event]).canonicalJSONLData())
            appendedTranscriptCount += 1
        }
        guard appendedTranscriptCount > 0 else {
            try durability.remove(revisionURL)
            return .init(
                sessionID: record.sessionID,
                audioSHA256: record.audioSHA256,
                sourceEventsSHA256: sourceEventsDigest,
                fileName: nil,
                byteCount: nil,
                sha256: nil,
                appendedTranscriptCount: 0)
        }
        let output = try writer.finish(durability: durability)
        return .init(
            sessionID: record.sessionID,
            audioSHA256: record.audioSHA256,
            sourceEventsSHA256: sourceEventsDigest,
            fileName: fileName,
            byteCount: output.byteCount,
            sha256: output.sha256,
            appendedTranscriptCount: appendedTranscriptCount)
    }

    private func validateEligibility(_ record: ScarecrowRecordingLibraryRecord) throws {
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
              record.transferState == .waiting else {
            throw ScarecrowRecordingLibraryError.storage("recording is not eligible for local transcript recovery")
        }
    }

    private func loadOriginalEvents(
        for record: ScarecrowRecordingLibraryRecord,
        in recordDirectory: URL
    ) throws -> ([ScarecrowSessionEvent], Data?, String?) {
        let hasAnyMetadata = record.eventsFileName != nil || record.eventsByteCount != nil || record.eventsSHA256 != nil
        guard hasAnyMetadata else { return ([], nil, nil) }
        guard record.eventsFileName == "iphone_events.jsonl",
              let expectedCount = record.eventsByteCount,
              expectedCount >= 0,
              let expectedDigest = record.eventsSHA256,
              expectedDigest.count == 64,
              expectedDigest.allSatisfy(\.isHexDigit) else {
            throw ScarecrowRecordingLibraryError.storage("legacy event sidecar metadata is invalid")
        }
        let url = recordDirectory.appendingPathComponent("iphone_events.jsonl")
        guard Self.isRegularFileWithoutFollowingSymlinks(url) else {
            throw ScarecrowRecordingLibraryError.assetUnavailable(record.sessionID)
        }
        let data = try Data(contentsOf: url, options: .mappedIfSafe)
        guard Int64(data.count) == expectedCount, digest(data) == expectedDigest else {
            throw ScarecrowRecordingLibraryError.corruptAsset(record.sessionID)
        }
        return (try ScarecrowEventsAsset.decodeCanonicalJSONL(data).events, data, expectedDigest)
    }

    private static func complement(of ranges: [Range<Int64>], through frameCount: Int64) -> [Range<Int64>] {
        let bounded = ranges.compactMap { range -> Range<Int64>? in
            let lower = max(0, range.lowerBound)
            let upper = min(frameCount, range.upperBound)
            guard lower < upper else { return nil }
            return lower..<upper
        }.sorted { $0.lowerBound < $1.lowerBound }
        var result: [Range<Int64>] = []
        var cursor: Int64 = 0
        for range in bounded {
            if range.lowerBound > cursor { result.append(cursor..<range.lowerBound) }
            cursor = max(cursor, range.upperBound)
        }
        if cursor < frameCount { result.append(cursor..<frameCount) }
        return result
    }

    private func digest(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }

    private static func isRegularFileWithoutFollowingSymlinks(_ url: URL) -> Bool {
        guard let values = try? url.resourceValues(forKeys: [.isRegularFileKey, .isSymbolicLinkKey]) else {
            return false
        }
        return values.isRegularFile == true && values.isSymbolicLink != true
    }

    private static func eventDigest(_ sessionID: String, _ range: Range<Int64>, _ text: String) -> String {
        let source = "\(sessionID):\(range.lowerBound):\(range.upperBound):\(text)"
        return SHA256.hash(data: Data(source.utf8)).prefix(12).map { String(format: "%02x", $0) }.joined()
    }

    private static func normalizedText(_ text: String) -> String {
        text.lowercased()
            .split(whereSeparator: \.isWhitespace)
            .map { $0.trimmingCharacters(in: .punctuationCharacters) }
            .filter { !$0.isEmpty }
            .joined(separator: " ")
    }
}

private final class ScarecrowLegacySidecarWriter {
    private let destination: URL
    private let temporary: URL
    private var descriptor: Int32
    private var hasher = SHA256()
    private var byteCount: Int64 = 0
    private var finished = false

    init(destination: URL, sourceAudioDigest: String) throws {
        self.destination = destination
        let directory = destination.deletingLastPathComponent()
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let prefix = ".recovered-\(sourceAudioDigest)."
        for stale in try FileManager.default.contentsOfDirectory(at: directory, includingPropertiesForKeys: nil)
            where stale.lastPathComponent.hasPrefix(prefix) && stale.pathExtension == "tmp" {
            try FileManager.default.removeItem(at: stale)
        }
        temporary = directory.appendingPathComponent("\(prefix)\(UUID().uuidString).tmp")
        descriptor = open(temporary.path, O_WRONLY | O_CREAT | O_EXCL, S_IRUSR | S_IWUSR)
        guard descriptor >= 0 else {
            throw ScarecrowRecordingLibraryError.storage("could not create derived event revision")
        }
    }

    func append(_ data: Data) throws {
        guard !finished, descriptor >= 0 else {
            throw ScarecrowRecordingLibraryError.storage("derived event revision is closed")
        }
        try data.withUnsafeBytes { bytes in
            var offset = 0
            while offset < bytes.count {
                let count = Darwin.write(descriptor, bytes.baseAddress!.advanced(by: offset), bytes.count - offset)
                guard count > 0 else {
                    throw ScarecrowRecordingLibraryError.storage("could not write derived event revision")
                }
                offset += count
            }
        }
        let (nextByteCount, overflow) = byteCount.addingReportingOverflow(Int64(data.count))
        guard !overflow else {
            throw ScarecrowRecordingLibraryError.storage("derived event revision is too large")
        }
        hasher.update(data: data)
        byteCount = nextByteCount
    }

    func finish(durability: ScarecrowRecordingDurability) throws -> (byteCount: Int64, sha256: String) {
        guard !finished, descriptor >= 0, fsync(descriptor) == 0 else {
            throw ScarecrowRecordingLibraryError.storage("could not sync derived event revision")
        }
        let closeResult = close(descriptor)
        descriptor = -1
        guard closeResult == 0,
              Darwin.rename(temporary.path, destination.path) == 0 else {
            throw ScarecrowRecordingLibraryError.storage("could not publish derived event revision")
        }
        try durability.syncDirectory(destination.deletingLastPathComponent())
        try durability.syncDirectory(destination.deletingLastPathComponent().deletingLastPathComponent())
        finished = true
        let sha256 = hasher.finalize().map { String(format: "%02x", $0) }.joined()
        return (byteCount, sha256)
    }

    func abort() {
        guard !finished else { return }
        if descriptor >= 0 { close(descriptor); descriptor = -1 }
        try? FileManager.default.removeItem(at: temporary)
    }
}
