import CryptoKit
import Darwin
import Foundation
import ScarecrowShared

extension ScarecrowOutbox {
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

    // MARK: - Internal Helpers

    private var journalFileURL: URL {
        outboxDirectory.appendingPathComponent("outbox_journal.json")
    }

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

    func acceptExactReceipt(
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

    /// Reject staged file loss or mutation using the immutable identity written
    /// to the outbox journal. This runs before the nearby transport, so the
    /// send cannot publish bytes that differ from the library-verified sidecar
    /// captured at journal time.
    func verifyStagedPackage(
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

    nonisolated func safeDiscoveredPackageDirectories() -> [String: URL] {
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

    func saveJournal() throws {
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
    fileprivate func durableAtomicWrite(_ data: Data, to url: URL) throws {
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

    func loadJournalAndDiscoverPackages() async throws {        records.removeAll()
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
                            isMarkedIncomplete: false,
                            destinationPairID: loaded.destinationPairID)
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
                    failureDisposition: Self.reloadedDisposition(of: loaded),
                    destinationPairID: loaded.destinationPairID)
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

/// Last good derived result persisted away from package bytes. Audio,
/// transcript, receipt and user metadata are never rewritten by results.
struct ScarecrowOutboxStoredResult: Codable, Equatable, Sendable {
    static let currentVersion = 1

    let version: Int
    let sessionID: String
    let destinationPairID: String
    let manifestDigest: String
    let revision: Int
    let contentDigest: String
    let contentData: Data
    let updatedAt: Date

    enum CodingKeys: String, CodingKey {
        case version = "v"
        case sessionID = "session_id"
        case destinationPairID = "destination_pair_id"
        case manifestDigest = "manifest_digest"
        case revision
        case contentDigest = "content_digest"
        case contentData = "content"
        case updatedAt = "updated_at"
    }
}

extension ScarecrowOutbox {
    /// A sibling of the outbox root so package discovery never mistakes result
    /// files for a transferable recording.
    nonisolated var resultsDirectory: URL {
        outboxDirectory.deletingLastPathComponent()
            .appendingPathComponent("OutboxResults", isDirectory: true)
    }

    nonisolated func resultsFileURL(for sessionID: String) -> URL {
        resultsDirectory.appendingPathComponent("\(sessionID).json")
    }

    func storedResult(for sessionID: String) throws -> ScarecrowNearbyResultSnapshot? {
        let url = resultsFileURL(for: sessionID)
        guard FileManager.default.fileExists(atPath: url.path) else { return nil }
        var info = stat()
        guard lstat(url.path, &info) == 0, (info.st_mode & S_IFMT) == S_IFREG,
              info.st_size <= Int64(ScarecrowNearbyResultsVersion.maximumContentBytes + 16 * 1024) else {
            throw ScarecrowNearbyResultError.invalidResult("saved result is not a bounded regular file")
        }
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601
        let stored = try decoder.decode(
            ScarecrowOutboxStoredResult.self, from: Data(contentsOf: url))
        guard stored.version == ScarecrowOutboxStoredResult.currentVersion,
              stored.sessionID == sessionID,
              ScarecrowHex.isLowercaseSHA256(stored.contentDigest),
              Int64(stored.contentData.count) <= ScarecrowNearbyResultsVersion.maximumContentBytes else {
            throw ScarecrowNearbyResultError.invalidResult("saved result identity is invalid")
        }
        let content = try ScarecrowNearbyResultContent.decodeCanonical(stored.contentData)
        guard try content.contentDigest() == stored.contentDigest,
              content.source.sessionID == sessionID,
              content.source.pairID == stored.destinationPairID,
              content.source.manifestDigest == stored.manifestDigest else {
            throw ScarecrowNearbyResultError.invalidResult("saved result does not match its binding")
        }
        return ScarecrowNearbyResultSnapshot(
            revision: stored.revision,
            contentDigest: stored.contentDigest,
            content: content)
    }

    func persistResult(
        _ snapshot: ScarecrowNearbyResultSnapshot,
        source: ScarecrowNearbyResultSource,
        destinationPairID: String
    ) throws {
        let contentData = try snapshot.content.canonicalData()
        guard try snapshot.content.contentDigest() == snapshot.contentDigest,
              snapshot.content.source == source else {
            throw ScarecrowNearbyResultError.invalidResult("result does not match its source")
        }
        try ScarecrowPrivateFiles.createDirectory(at: resultsDirectory)
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        encoder.dateEncodingStrategy = .iso8601
        let stored = ScarecrowOutboxStoredResult(
            version: ScarecrowOutboxStoredResult.currentVersion,
            sessionID: source.sessionID,
            destinationPairID: destinationPairID,
            manifestDigest: source.manifestDigest,
            revision: snapshot.revision,
            contentDigest: snapshot.contentDigest,
            contentData: contentData,
            updatedAt: Date())
        try durableAtomicWrite(try encoder.encode(stored), to: resultsFileURL(for: source.sessionID))
    }
}
