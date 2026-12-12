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
        try acquireDeliveryLease(sessionID)
        defer { releaseDeliveryLease(sessionID) }
        try resolveUncertainJournalWrite()
        if let existing = records[sessionID] {
            guard existing.state != .acknowledged,
                  existing.failureDisposition != .contentInvalid else {
                throw ScarecrowOutboxError.duplicatePublication(sessionID)
            }
            return try await stageJournalPackage(
                sessionID: sessionID, createdAt: createdAt, audioSourceURL: audioSourceURL,
                preserving: existing)
        }
        return try await stageJournalPackage(
            sessionID: sessionID, createdAt: createdAt, audioSourceURL: audioSourceURL,
            preserving: nil)
    }

    private func stageJournalPackage(
        sessionID: String,
        createdAt: Date,
        audioSourceURL: URL,
        preserving previous: ScarecrowOutboxRecord?
    ) async throws -> ScarecrowOutboxRecord {
        _ = try ScarecrowCanonicalSessionID.validate(sessionID)
        updateStatus(state: .journaling, message: "Journaling package \(sessionID)", activeSessionID: sessionID)

        // The durable library owns the user-visible asset. Commit it before
        // creating transport staging so delivery cleanup can never remove the
        // only local copy.
        let libraryRecord: ScarecrowRecordingLibraryRecord?
        if let recordingLibrary {
            libraryRecord = try await recordingLibrary.commitLocalRecording(
                sessionID: sessionID,
                createdAt: createdAt,
                audioSourceURL: audioSourceURL,
                firstSendEligible: previous == nil)
        } else {
            libraryRecord = nil
        }

        if previous == nil, let libraryRecord, !libraryRecord.isIncomplete,
           !libraryRecord.canRebuildFirstSend {
            throw ScarecrowOutboxError.ambiguousLegacyPackage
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
            originalSessionID: previous?.originalSessionID,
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
            retryCount: previous?.retryCount ?? 0,
            updatedAt: Date(),
            isMarkedIncomplete: isIncomplete,
            destinationPairID: previous?.destinationPairID,
            deliveryAttempted: previous == nil ? false : previous?.deliveryAttempted
        )

        packageDirectories[sessionID] = packageDir
        var proposed = records
        proposed[sessionID] = record
        try saveJournal(proposedRecords: proposed)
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
        try resolveUncertainJournalWrite()
        let previous = records[sessionID]
        guard previous?.state != .acknowledged,
              previous?.failureDisposition != .contentInvalid else { return }
        let hasStagedAudio = packageDirectories[sessionID].map {
            FileManager.default.fileExists(atPath: $0.appendingPathComponent("audio.wav").path)
        } ?? false
        guard previous == nil || previous?.failureDisposition == .localFault || !hasStagedAudio else { return }
        guard let recordingLibrary,
              let libraryRecord = await recordingLibrary.record(for: sessionID) else {
            throw ScarecrowOutboxError.packageNotFound(sessionID)
        }
        if previous == nil && !libraryRecord.canRebuildFirstSend {
            throw ScarecrowOutboxError.ambiguousLegacyPackage
        }
        let audioURL = try await recordingLibrary.validatedAssetURL(for: sessionID)
        _ = try await recordingLibrary.validatedEventSidecarURL(for: sessionID)
        _ = try await stageJournalPackage(
            sessionID: sessionID,
            createdAt: libraryRecord.createdAt,
            audioSourceURL: audioURL,
            preserving: previous)
    }

    // MARK: - Relaunch / Recovery

    public func relaunch() async throws -> [ScarecrowUploadResult] {
        try await loadJournalAndDiscoverPackages()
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
        guard let packageDir = packageDirectories[sessionID] else {
            do { try durability.syncDirectory(outboxDirectory) } catch {
                throw ScarecrowOutboxError.storage("Could not sync acknowledged package cleanup")
            }
            return
        }
        guard FileManager.default.fileExists(atPath: packageDir.path) else {
            try durability.syncDirectory(packageDir.deletingLastPathComponent())
            return
        }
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
        do {
            try durability.syncDirectory(packageDir)
        } catch {
            throw ScarecrowOutboxError.storage(
                "Could not sync acknowledged package cleanup: \(error.localizedDescription)")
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
        var proposed = records
        proposed[record.sessionID] = updated
        try saveJournal(proposedRecords: proposed)
        try await finishAcknowledgement(for: updated)
    }

    func finishAcknowledgement(for record: ScarecrowOutboxRecord) async throws {
        if let recordingLibrary {
            guard let libraryRecord = await recordingLibrary.record(for: record.sessionID) else {
                throw ScarecrowRecordingLibraryError.recordingNotFound(record.sessionID)
            }
            if !(libraryRecord.hasVerifiedMacAsset && libraryRecord.transferState == .sent) {
                try await recordingLibrary.acknowledgeMacPresence(sessionID: record.sessionID)
            }
            guard let confirmed = await recordingLibrary.record(for: record.sessionID),
                  confirmed.hasVerifiedMacAsset, confirmed.transferState == .sent else {
                throw ScarecrowOutboxError.storage("Library acknowledgement was not confirmed")
            }
        }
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
        try saveJournal(proposedRecords: records)
    }

    func saveJournal(proposedRecords: [String: ScarecrowOutboxRecord]) throws {
        var proposedRecords = proposedRecords
        if unresolvedJournalSnapshot != nil {
            let base = durableJournalSnapshot
            try resolveUncertainJournalWrite()
            var merged = records
            let candidateIDs = Set(base.keys).union(proposedRecords.keys)
            for sessionID in candidateIDs where proposedRecords[sessionID] != base[sessionID] {
                merged[sessionID] = proposedRecords[sessionID]
            }
            proposedRecords = merged
        }
        let data = try encodedJournal(proposedRecords)
        do {
            try durability.write(data, to: journalFileURL)
            records = proposedRecords
            durableJournalSnapshot = proposedRecords
            durableJournalData = data
            unresolvedJournalSnapshot = nil
        } catch {
            let originalError = error
            unresolvedJournalSnapshot = proposedRecords
            try resolveUncertainJournalWrite()
            // Even when the renamed file is now confirmed durable, this call
            // reports the injected write fault. A later retry may proceed.
            throw originalError
        }
    }

    private func encodedJournal(_ snapshot: [String: ScarecrowOutboxRecord]) throws -> Data {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        encoder.dateEncodingStrategy = .iso8601
        return try encoder.encode(snapshot.values.sorted { $0.sessionID < $1.sessionID })
    }

    private func readJournalData() throws -> Data {
        guard FileManager.default.fileExists(atPath: journalFileURL.path) else {
            return try encodedJournal([:])
        }
        return try Data(contentsOf: journalFileURL)
    }

    private func uniqueRecords(
        from rows: [ScarecrowOutboxRecord]
    ) throws -> [String: ScarecrowOutboxRecord] {
        var indexed: [String: ScarecrowOutboxRecord] = [:]
        for row in rows {
            guard indexed.updateValue(row, forKey: row.sessionID) == nil else {
                throw ScarecrowOutboxError.storage("Outbox journal contains duplicate recording IDs")
            }
        }
        return indexed
    }

    private func syncJournalDirectories() throws {
        let directory = journalFileURL.deletingLastPathComponent()
        try durability.syncDirectory(directory)
        try durability.syncDirectory(directory.deletingLastPathComponent())
    }

    func resolveUncertainJournalWrite() throws {
        guard let proposed = unresolvedJournalSnapshot else { return }
        let onDiskData = try readJournalData()
        if onDiskData == (try encodedJournal(proposed)) {
            try syncJournalDirectories()
            records = proposed
            durableJournalSnapshot = proposed
            durableJournalData = onDiskData
            unresolvedJournalSnapshot = nil
        } else if let durableJournalData, onDiskData == durableJournalData {
            // Restore the last saved rows, but never authorize another send
            // of bytes the Mac rejected during an earlier write failure.
            let blocked = records.filter { $0.value.failureDisposition == .contentInvalid }
            records = durableJournalSnapshot.merging(blocked) { saved, rejected in
                saved.state == .acknowledged ? saved : rejected
            }
            unresolvedJournalSnapshot = nil
        } else {
            throw ScarecrowOutboxError.storage("Journal replacement outcome is unresolved")
        }
    }

    func loadJournalAndDiscoverPackages() async throws {
        let libraryRows = await recordingLibrary?.records ?? [:]
        let dataOnDisk = try readJournalData()
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601
        let persistedRows = try decoder.decode([ScarecrowOutboxRecord].self, from: dataOnDisk)
        durableJournalSnapshot = try uniqueRecords(from: persistedRows)
        durableJournalData = dataOnDisk
        unresolvedJournalSnapshot = nil
        records.removeAll()
        packageDirectories.removeAll()
        var aliases: [String: String] = [:]
        var interruptedStaging: [String] = []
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

            let eventsURL = item.appendingPathComponent("iphone_events.jsonl")
            if FileManager.default.fileExists(atPath: eventsURL.path),
               !isRegularFileWithoutFollowingSymlinks(eventsURL) {
                throw ScarecrowNearbyError.integrityMismatch
            }
            if var existing = durableJournalSnapshot[sessionID] {
                if isIncomplete && !existing.isMarkedIncomplete {
                    existing.isMarkedIncomplete = true
                    existing.state = .failed
                    existing.lastError = "Package is marked incomplete"
                    records[sessionID] = existing
                }
            } else if !isIncomplete, libraryRows[sessionID]?.canRebuildFirstSend == true,
                      !aliases.values.contains(sessionID) {
                // Never turn the bytes of a partial copy into a trusted
                // identity. Rebuild only this orphan from the original.
                interruptedStaging.append(sessionID)
            } else {
                let audioData = try Data(contentsOf: audioURL, options: .mappedIfSafe)
                let audioSHA = SHA256.hash(data: audioData).map { String(format: "%02x", $0) }.joined()

                var eventsFileName: String? = nil
                var eventsByteCount: Int64? = nil
                var eventsSHA256: String? = nil
                if FileManager.default.fileExists(atPath: eventsURL.path) {
                    let eventsData = try Data(contentsOf: eventsURL, options: .mappedIfSafe)
                    eventsFileName = "iphone_events.jsonl"
                    eventsByteCount = Int64(eventsData.count)
                    eventsSHA256 = SHA256.hash(data: eventsData).map { String(format: "%02x", $0) }.joined()
                }

                let record = ScarecrowOutboxRecord(
                    id: sessionID,
                    sessionID: sessionID,
                    originalSessionID: aliases.first { $0.value == sessionID }?.key,
                    createdAt: libraryRows[sessionID]?.createdAt ?? Date(),
                    audioFileName: "audio.wav",
                    audioByteCount: Int64(audioData.count),
                    audioSHA256: audioSHA,
                    eventsFileName: eventsFileName,
                    eventsByteCount: eventsByteCount,
                    eventsSHA256: eventsSHA256,
                    state: isIncomplete ? .failed : .queued,
                    lastError: isIncomplete ? "Package is marked incomplete" : nil,
                    isMarkedIncomplete: isIncomplete,
                    deliveryAttempted: nil
                )
                records[sessionID] = record
            }
        }

        for loaded in persistedRows {
            let sessionID: String
            let originalSessionID: String?
            if let canonical = try? ScarecrowCanonicalSessionID.validate(loaded.sessionID) {
                sessionID = canonical
                originalSessionID = loaded.originalSessionID
            } else {
                sessionID = aliases[loaded.sessionID] ?? migratedSessionID(for: loaded.sessionID)
                originalSessionID = loaded.originalSessionID ?? loaded.sessionID
            }
            let discovered = records[sessionID]
            let isIncomplete = loaded.isMarkedIncomplete || discovered?.isMarkedIncomplete == true
            let state: ScarecrowOutboxPackageState = if isIncomplete {
                .failed
            } else if loaded.state == .publishing {
                .queued
            } else {
                loaded.state
            }
            records[sessionID] = ScarecrowOutboxRecord(
                id: sessionID,
                sessionID: sessionID,
                originalSessionID: originalSessionID ?? discovered?.originalSessionID,
                createdAt: loaded.createdAt,
                // The journal is the identity authority. Filesystem discovery
                // establishes only that a package exists; it never rewrites
                // identity or the attempt history.
                audioFileName: loaded.audioFileName,
                audioByteCount: loaded.audioByteCount,
                audioSHA256: loaded.audioSHA256,
                eventsFileName: loaded.eventsFileName,
                eventsByteCount: loaded.eventsByteCount,
                eventsSHA256: loaded.eventsSHA256,
                manifestDigest: loaded.manifestDigest,
                state: state,
                lastError: isIncomplete ? (loaded.lastError ?? "Package is marked incomplete") : loaded.lastError,
                retryCount: loaded.retryCount,
                updatedAt: loaded.updatedAt,
                isMarkedIncomplete: isIncomplete,
                failureDisposition: Self.reloadedDisposition(of: loaded),
                destinationPairID: loaded.destinationPairID,
                deliveryAttempted: loaded.deliveryAttempted)
        }
        for saved in libraryRows.values where saved.quarantineReason == .macRejected {
            applyMacRejection(from: saved)
        }
        packageDirectories = try discoveredPackageDirectories()
        if records != durableJournalSnapshot {
            try saveJournal()
        } else if !records.isEmpty {
            // A previous process may have stopped just after a rename.
            try syncJournalDirectories()
        }
        for sessionID in interruptedStaging {
            try await restoreLibraryPackageIfNeeded(sessionID: sessionID)
        }
        // A process can stop after the acknowledgement journal is durably
        // committed but before the package bytes are removed. Retry that
        // cleanup on relaunch, and only for records already marked acknowledged.
        for record in records.values where record.state == .acknowledged {
            try await finishAcknowledgement(for: record)
        }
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
        try durability.write(try encoder.encode(stored), to: resultsFileURL(for: source.sessionID))
    }
}
