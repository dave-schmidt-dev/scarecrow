import AppKit
import AVFAudio
import CloudKit
import CryptoKit
import Darwin
import Foundation
import SwiftUI
import ScarecrowShared

/// Reads validated local lifecycle rows and durably indexed phone imports.
public struct ScarecrowMacRecordingCatalog: Sendable {
    private struct ImportIndexEntry: Decodable {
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

        init(from decoder: Decoder) throws {
            if let canonical = try? decoder.container(keyedBy: CodingKeys.self),
               let audioSHA256 = try? canonical.decode(String.self, forKey: .audioSHA256),
               let audioBytes = try? canonical.decode(Int64.self, forKey: .audioBytes),
               let directory = try? canonical.decode(String.self, forKey: .directory),
               let manifestDigest = try? canonical.decode(String.self, forKey: .manifestDigest) {
                self.audioSHA256 = audioSHA256
                self.audioBytes = audioBytes
                self.directory = directory
                self.eventsSHA256 = try canonical.decodeIfPresent(String.self, forKey: .eventsSHA256)
                self.eventsBytes = try canonical.decodeIfPresent(Int64.self, forKey: .eventsBytes)
                self.manifestDigest = manifestDigest
                return
            }

            let legacy = try decoder.container(keyedBy: LegacyCodingKeys.self)
            audioSHA256 = try legacy.decode(String.self, forKey: .audioSHA256)
            audioBytes = try legacy.decode(Int64.self, forKey: .audioBytes)
            directory = try legacy.decode(String.self, forKey: .directory)
            eventsSHA256 = try legacy.decodeIfPresent(String.self, forKey: .eventsSHA256)
            eventsBytes = try legacy.decodeIfPresent(Int64.self, forKey: .eventsBytes)
            manifestDigest = try legacy.decode(String.self, forKey: .manifestDigest)
        }
    }
    private struct IndexedPhoneRecording {
        let sessionID: String
        let entry: ImportIndexEntry
    }

    private let recordingsDirectory: URL

    public init(recordingsDirectory: URL) {
        self.recordingsDirectory = recordingsDirectory
    }

    public func load() throws -> [ScarecrowMacRecordingRow] {
        guard isDirectory(recordingsDirectory) else { return [] }
        let metadata = try ScarecrowMacRecordingMetadataStore(recordingsDirectory: recordingsDirectory).load()
        let indexedPhoneDirectories = try phoneDirectories()
        let candidates = try FileManager.default.contentsOfDirectory(
            at: recordingsDirectory,
            includingPropertiesForKeys: nil,
            options: [.skipsHiddenFiles]
        )
        return candidates.compactMap { directory in
            guard !directory.lastPathComponent.hasPrefix("."), isDirectory(directory) else { return nil }
            if let indexed = indexedPhoneDirectories[directory.lastPathComponent] {
                return phoneRow(directory, indexed: indexed, metadata: metadata[indexed.sessionID])
            }
            return localRow(directory, metadata: metadata[directory.lastPathComponent])
        }.sorted { left, right in
            if left.recordedAt != right.recordedAt { return left.recordedAt > right.recordedAt }
            return left.name < right.name
        }
    }

    public func canonicalArtifacts(in sessionDirectory: URL) -> [ScarecrowMacRecordingRow.Artifact] {
        let resolvedRoot = recordingsDirectory.resolvingSymlinksInPath().standardizedFileURL
        let rootPrefix = resolvedRoot.path + "/"
        let session = sessionDirectory.resolvingSymlinksInPath().standardizedFileURL
        guard session.path.hasPrefix(rootPrefix) else { return [] }
        return ScarecrowMacRecordingRow.Artifact.Kind.allCases.compactMap { kind in
            let url = session.appendingPathComponent(kind.filename)
                .resolvingSymlinksInPath().standardizedFileURL
            guard url.path.hasPrefix(rootPrefix), isRegularFile(url) else { return nil }
            return .init(kind: kind, url: url)
        }
    }

    private func phoneDirectories() throws -> [String: IndexedPhoneRecording] {
        let indexURL = recordingsDirectory.appendingPathComponent(".native-import-index.json")
        guard isRegularFile(indexURL) else { return [:] }
        let data = try Data(contentsOf: indexURL, options: .mappedIfSafe)
        guard data.count <= 4 * 1_024 * 1_024 else { return [:] }
        guard let object = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw ScarecrowCloudError.invalidRecord("native import index root is not an object")
        }
        let decoder = JSONDecoder()
        return object.reduce(into: [:]) { result, item in
            let (sessionID, value) = item
            guard let entryData = try? JSONSerialization.data(withJSONObject: value),
                  let entry = try? decoder.decode(ImportIndexEntry.self, from: entryData) else {
                ScarecrowLog.shared.warning(
                    ScarecrowLogCategory.importer,
                    "Skipping unreadable catalog index entry for \(sessionID)")
                return
            }
            guard entry.directory == URL(fileURLWithPath: entry.directory).lastPathComponent,
                  !entry.directory.hasPrefix(".") else { return }
            result[entry.directory] = .init(sessionID: sessionID, entry: entry)
        }
    }

    private func phoneRow(
        _ directory: URL,
        indexed: IndexedPhoneRecording,
        metadata: ScarecrowMacRecordingMetadata?
    ) -> ScarecrowMacRecordingRow? {
        let receiptURL = directory.appendingPathComponent("phone_import.json")
        let audioURL = directory.appendingPathComponent("audio.wav")
        let iphoneEventsURL = directory.appendingPathComponent("iphone_events.jsonl")
        let transcriptURL = directory.appendingPathComponent("transcript.jsonl")
        guard isRegularFile(receiptURL), isRegularFile(audioURL),
              isRegularFile(iphoneEventsURL), isRegularFile(transcriptURL),
              let data = try? Data(contentsOf: receiptURL, options: .mappedIfSafe),
              data.count <= 256 * 1_024,
              let receipt = try? PhoneImportReceipt.decodeCanonical(data),
              receipt.status == "imported",
              receipt.sessionID == indexed.sessionID,
              receipt.manifestDigest == indexed.entry.manifestDigest,
              receipt.audioSHA256 == indexed.entry.audioSHA256,
              receipt.audioByteCount == indexed.entry.audioBytes,
              receipt.eventsSHA256 == indexed.entry.eventsSHA256,
              receipt.eventsByteCount == indexed.entry.eventsBytes,
              regularFileByteCount(audioURL) == receipt.audioByteCount,
              fileSHA256(audioURL) == receipt.audioSHA256 else { return nil }
        let canonicalEventsAreValid: Bool
        if let expectedBytes = receipt.eventsByteCount,
           let expectedDigest = receipt.eventsSHA256 {
            canonicalEventsAreValid = regularFileByteCount(iphoneEventsURL) == expectedBytes
                && fileSHA256(iphoneEventsURL) == expectedDigest
        } else {
            canonicalEventsAreValid = regularFileByteCount(iphoneEventsURL) == 0
        }
        guard canonicalEventsAreValid else { return nil }
        let byteCount = safeDirectoryByteCount(directory)
        let resolved = ScarecrowMacRecordingResolver.resolve(
            hasValidatedMacAsset: true,
            hasVerifiedIPhoneAsset: false,
            isComplete: true,
            isQuarantined: false,
            transferBadge: .received)
        return .init(
            id: indexed.sessionID,
            canonicalDirectoryName: directory.lastPathComponent,
            displayTitle: metadata?.displayTitle,
            details: metadata?.details,
            recordedAt: receipt.importedAt,
            source: .phone,
            byteCount: byteCount,
            location: resolved.location,
            transferBadge: resolved.transferBadge,
            enabledActions: resolved.enabledActions,
            audioURL: audioURL,
            artifacts: canonicalArtifacts(in: directory)
        )
    }

    private func localRow(
        _ directory: URL,
        metadata: ScarecrowMacRecordingMetadata?
    ) -> ScarecrowMacRecordingRow? {
        let name = directory.lastPathComponent
        guard !name.hasSuffix("_phone"), let recordedAt = timestamp(from: name) else { return nil }
        let activeURL = directory.appendingPathComponent(".active")
        let active = isRegularFile(activeURL)
        guard active || isRegularFile(directory.appendingPathComponent("transcript.jsonl")) else { return nil }
        let marker = active ? activeMarker(at: activeURL) : nil
        // A malformed marker is evidence that needs manual filesystem review,
        // not enough information to expose a recovery action in the app.
        if active, marker == nil { return nil }
        // This mirrors the Python session liveness protection: a process that
        // still owns the marker is never exposed or mutated by the catalog.
        let liveOwner = active && markerOwnerIsLive(marker, markerURL: activeURL)
        guard let files = try? FileManager.default.contentsOfDirectory(
            at: directory,
            includingPropertiesForKeys: nil,
            options: [.skipsHiddenFiles]
        ), let audioURL = files.sorted(by: { $0.lastPathComponent < $1.lastPathComponent }).first(where: { file in
            let filename = file.lastPathComponent.lowercased()
            return isRegularFile(file)
                && filename.hasPrefix("audio")
                && (filename.hasSuffix(".wav") || filename.hasSuffix(".flac")
                    || (liveOwner && (filename.hasSuffix(".incomplete") || filename.hasSuffix(".partial"))))
                && (liveOwner || (!filename.hasSuffix(".incomplete") && !filename.hasSuffix(".partial")))
        }) else { return nil }
        let hasUnsafeAudio = files.contains { file in
            let name = file.lastPathComponent.lowercased()
            return isRegularFile(file)
                && name.hasPrefix("audio")
                && (name.hasSuffix(".incomplete") || name.hasSuffix(".partial"))
        }
        let processingState: ScarecrowMacRecordingRow.ProcessingState
        if liveOwner {
            guard marker?["owner"] as? String == "local-capture" || marker?["phase"] is String else { return nil }
            processingState = ["compress", "diarize", "summarize", "review", "awaiting-decision"].contains(marker?["phase"] as? String ?? "")
                ? .processing : .active
        } else if active, let phase = marker?["phase"] as? String {
            if phase == "awaiting-decision" {
                processingState = .awaitingDecision
            } else if ["compress", "diarize", "summarize", "review"].contains(phase) {
                processingState = .interrupted
            } else {
                return nil
            }
        } else if active {
            guard marker?["owner"] as? String == "local-capture" else { return nil }
            processingState = hasUnsafeAudio
                ? .interruptedRecordingManual
                : .interruptedRecording
        } else if files.contains(where: { $0.lastPathComponent.hasSuffix(".incomplete") }) {
            return nil
        } else {
            processingState = .complete
        }
        let resolved = ScarecrowMacRecordingResolver.resolve(
            hasValidatedMacAsset: true,
            hasVerifiedIPhoneAsset: false,
            isComplete: processingState == .complete,
            isQuarantined: false,
            transferBadge: nil)
        return .init(
            id: name,
            canonicalDirectoryName: name,
            displayTitle: metadata?.displayTitle,
            details: metadata?.details,
            recordedAt: recordedAt,
            source: .local,
            byteCount: safeDirectoryByteCount(directory),
            location: resolved.location,
            transferBadge: resolved.transferBadge,
            enabledActions: processingState == .complete ? resolved.enabledActions
                : (liveOwner ? [] : [.recover, .reprocess]),
            audioURL: audioURL,
            artifacts: canonicalArtifacts(in: directory),
            processingState: processingState,
            processingPhase: marker?["phase"] as? String
        )
    }

    private func timestamp(from name: String) -> Date? {
        guard name.count >= 19 else { return nil }
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.timeZone = .current
        formatter.dateFormat = "yyyy-MM-dd_HH-mm-ss"
        return formatter.date(from: String(name.prefix(19)))
    }

    private func safeDirectoryByteCount(_ directory: URL) -> Int64? {
        guard let files = try? FileManager.default.contentsOfDirectory(
            at: directory,
            includingPropertiesForKeys: nil,
            options: [.skipsHiddenFiles]
        ) else { return nil }
        var total: Int64 = 0
        for file in files where isRegularFile(file) {
            var info = stat()
            guard lstat(file.path, &info) == 0, info.st_size >= 0,
                  total <= Int64.max - info.st_size else { return nil }
            total += info.st_size
        }
        return total
    }

    private func isDirectory(_ url: URL) -> Bool {
        var info = stat()
        return lstat(url.path, &info) == 0 && (info.st_mode & S_IFMT) == S_IFDIR
    }

    private func isRegularFile(_ url: URL) -> Bool {
        var info = stat()
        return lstat(url.path, &info) == 0 && (info.st_mode & S_IFMT) == S_IFREG
    }

    private func activeMarker(at url: URL) -> [String: Any]? {
        guard let data = try? Data(contentsOf: url, options: .mappedIfSafe),
              data.count <= 64 * 1_024,
              let marker = try? JSONSerialization.jsonObject(with: data) as? [String: Any]
        else { return nil }
        return marker
    }

    private func markerOwnerIsLive(_ marker: [String: Any]?, markerURL: URL) -> Bool {
        guard let rawPID = (marker?["pid"] as? NSNumber)?.int32Value,
              rawPID > 0 else { return false }
        guard kill(rawPID, 0) == 0 else {
            // EPERM proves a process exists but belongs to another account;
            // fail safe just as the Python owner check does.
            return errno == EPERM
        }
        guard let storedCreateTime = (marker?["create_time"] as? NSNumber)?.doubleValue else {
            return true // Legacy marker: a live PID remains protected.
        }
        var info = proc_bsdinfo()
        let read = proc_pidinfo(
            rawPID,
            PROC_PIDTBSDINFO,
            0,
            &info,
            Int32(MemoryLayout<proc_bsdinfo>.size))
        guard read == Int32(MemoryLayout<proc_bsdinfo>.size) else {
            return true // Cannot disprove identity, so never expose it.
        }
        let currentCreateTime = Double(info.pbi_start_tvsec)
            + Double(info.pbi_start_tvusec) / 1_000_000
        if currentCreateTime == storedCreateTime { return true }
        // Match the Python fallback for clock-adjusted create-time readings:
        // a process begun after the marker cannot own it, while an older one
        // remains protected rather than risking a live recording.
        guard let values = try? markerURL.resourceValues(
            forKeys: [.contentModificationDateKey]),
            let markerMTime = values.contentModificationDate?.timeIntervalSince1970
        else { return true }
        return currentCreateTime <= markerMTime + 5
    }

    private func regularFileByteCount(_ url: URL) -> Int64? {
        var info = stat()
        guard lstat(url.path, &info) == 0, (info.st_mode & S_IFMT) == S_IFREG,
              info.st_size >= 0 else { return nil }
        return info.st_size
    }

    private func fileSHA256(_ url: URL) -> String? {
        guard isRegularFile(url), let handle = try? FileHandle(forReadingFrom: url) else { return nil }
        defer { try? handle.close() }
        var hasher = SHA256()
        do {
            while let data = try handle.read(upToCount: 1_024 * 1_024), !data.isEmpty {
                hasher.update(data: data)
            }
            return hasher.finalize().map { String(format: "%02x", $0) }.joined()
        } catch {
            return nil
        }
    }
}
