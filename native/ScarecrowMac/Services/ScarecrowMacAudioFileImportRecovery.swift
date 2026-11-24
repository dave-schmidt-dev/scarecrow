import Darwin
import Foundation

extension ScarecrowMacAudioFileImport {
    /// Restores verified caller-owned stages after a Mac app relaunch.
    ///
    /// A sidecar without its WAV is retained: it may be the idempotency key for
    /// a Begin reply lost after the runtime claimed the stage.
    public func recoverPendingStages(
        recordingsRoot: URL,
        quota: ScarecrowMacImportQuota
    ) throws -> [ScarecrowMacAudioImportStage] {
        try recoveryLock.withLock {
            let root = recordingsRoot.standardizedFileURL
            guard let directoryFD = try ScarecrowMacAudioImportStageStore.openInboxIfPresent(root) else {
                return []
            }
            defer { Darwin.close(directoryFD) }
            let active = lock.withLock { activeStageIDs }
            try ScarecrowMacAudioImportStageStore.pruneUnmanifestedAudioFiles(
                recordingsRoot: root,
                directoryFD: directoryFD,
                activeStageIDs: active)
            let stageIDs = try ScarecrowMacAudioImportStageStore.pendingStageIDs(
                recordingsRoot: root,
                directoryFD: directoryFD).filter { !active.contains($0) }
            var newlyReserved: [(UUID, UUID)] = []
            var stages: [ScarecrowMacAudioImportStage] = []
            do {
                for stageID in stageIDs {
                    guard let manifest = try ScarecrowMacAudioImportStageStore.load(
                        stageID: stageID, from: directoryFD) else { continue }
                    _ = try ScarecrowMacAudioImportStageStore.validateWAVIfPresent(
                        stageID: stageID,
                        manifest: manifest,
                        directoryFD: directoryFD)
                    try ScarecrowMacAudioImportStageStore.cleanRedundantPartials(
                        stageID: stageID,
                        directoryFD: directoryFD)
                    if let existing = lock.withLock({ reservations[stageID] }) {
                        guard existing.manifest == manifest,
                              existing.recordingsRoot == root,
                              existing.quota === quota else {
                            throw ScarecrowMacAudioFileImportError.stageNotOwned
                        }
                        stages.append(Self.stageReceipt(
                            manifest,
                            recordingsRoot: root,
                            quotaReservationID: existing.quotaReservationID))
                        continue
                    }
                    // A recovered WAV already occupies one copy on this volume;
                    // reserve one further copy instead of charging for two again.
                    let reservationID = try quota.reserve(
                        audioBytes: manifest.audioByteCount / 2,
                        eventsBytes: nil)
                    let reservation = StageReservation(
                        quotaReservationID: reservationID,
                        quota: quota,
                        recordingsRoot: root,
                        manifest: manifest)
                    lock.withLock { reservations[stageID] = reservation }
                    newlyReserved.append((stageID, reservationID))
                    stages.append(Self.stageReceipt(
                        manifest,
                        recordingsRoot: root,
                        quotaReservationID: reservationID))
                }
            } catch {
                for (stageID, reservationID) in newlyReserved {
                    lock.withLock {
                        if reservations[stageID]?.quotaReservationID == reservationID {
                            reservations.removeValue(forKey: stageID)
                        }
                    }
                    quota.release(reservationID)
                }
                throw error
            }
            return stages
        }
    }

    /// Removes a caller-owned stage after verifying its pinned files.
    public func discard(stageID: UUID, recordingsRoot: URL, quota: ScarecrowMacImportQuota) throws {
        let names = ScarecrowMacAudioImportFileIO.StageNames(stageID: stageID)
        let root = recordingsRoot.standardizedFileURL
        guard let reservation = lock.withLock({ reservations[stageID] }) else {
            guard let directoryFD = try ScarecrowMacAudioImportStageStore.openInboxIfPresent(root) else { return }
            defer { Darwin.close(directoryFD) }
            guard !ScarecrowMacAudioImportFileIO.entryExists(names.finalName, in: directoryFD),
                  !ScarecrowMacAudioImportFileIO.entryExists(names.partialName, in: directoryFD),
                  !ScarecrowMacAudioImportFileIO.entryExists(names.manifestPartialName, in: directoryFD),
                  !ScarecrowMacAudioImportFileIO.entryExists(names.manifestName, in: directoryFD) else {
                throw ScarecrowMacAudioFileImportError.stageNotOwned
            }
            return
        }
        guard reservation.recordingsRoot == root, reservation.quota === quota else {
            throw ScarecrowMacAudioFileImportError.stageNotOwned
        }
        if let directoryFD = try ScarecrowMacAudioImportStageStore.openInboxIfPresent(root) {
            defer { Darwin.close(directoryFD) }
            guard !ScarecrowMacAudioImportFileIO.entryExists(names.partialName, in: directoryFD),
                  !ScarecrowMacAudioImportFileIO.entryExists(names.manifestPartialName, in: directoryFD) else {
                throw ScarecrowMacAudioFileImportError.unsafeLocation
            }
            let manifestBefore = try ScarecrowMacAudioImportStageStore.regularFileIdentityIfPresent(
                names.manifestName, from: directoryFD, expectedMode: 0o600)
            let diskManifest = try ScarecrowMacAudioImportStageStore.load(stageID: stageID, from: directoryFD)
            let manifestAfter = try ScarecrowMacAudioImportStageStore.regularFileIdentityIfPresent(
                names.manifestName, from: directoryFD, expectedMode: 0o600)
            guard manifestBefore == manifestAfter else {
                throw ScarecrowMacAudioFileImportError.unsafeLocation
            }
            if manifestBefore != nil, diskManifest != reservation.manifest {
                throw ScarecrowMacAudioFileImportError.unsafeLocation
            }
            if manifestBefore == nil, diskManifest != nil {
                throw ScarecrowMacAudioFileImportError.unsafeLocation
            }
            if ScarecrowMacAudioImportFileIO.entryExists(names.finalName, in: directoryFD), diskManifest == nil {
                throw ScarecrowMacAudioFileImportError.unsafeLocation
            }
            let audioIdentity: ScarecrowMacAudioImportFileIO.FileIdentity?
            if let diskManifest {
                guard diskManifest == reservation.manifest else {
                    throw ScarecrowMacAudioFileImportError.unsafeLocation
                }
                audioIdentity = try ScarecrowMacAudioImportStageStore.validateWAVIfPresent(
                    stageID: stageID,
                    manifest: diskManifest,
                    directoryFD: directoryFD)
            } else {
                audioIdentity = nil
            }
            if audioIdentity == nil,
               ScarecrowMacAudioImportFileIO.entryExists(names.finalName, in: directoryFD) {
                throw ScarecrowMacAudioFileImportError.sourceChanged
            }
            if manifestBefore == nil,
               ScarecrowMacAudioImportFileIO.entryExists(names.manifestName, in: directoryFD) {
                throw ScarecrowMacAudioFileImportError.sourceChanged
            }
            _ = try ScarecrowMacAudioImportStageStore.removeIfPresent(
                names.finalName,
                from: directoryFD,
                expectedMode: 0o600,
                expectedIdentity: audioIdentity)
            _ = try ScarecrowMacAudioImportStageStore.removeIfPresent(
                names.manifestName,
                from: directoryFD,
                expectedMode: 0o600,
                expectedIdentity: manifestBefore)
            guard Darwin.fsync(directoryFD) == 0 else { throw ScarecrowMacAudioFileImportError.ioFailure }
        }
        lock.withLock { reservations.removeValue(forKey: stageID) }
        quota.release(reservation.quotaReservationID)
    }

    /// Removes the retained sidecar and releases quota after a correlated claim.
    public func releaseQuotaReservation(
        stageID: UUID,
        recordingsRoot: URL,
        quota: ScarecrowMacImportQuota
    ) throws {
        let names = ScarecrowMacAudioImportFileIO.StageNames(stageID: stageID)
        let root = recordingsRoot.standardizedFileURL
        guard let reservation = lock.withLock({ reservations[stageID] }) else {
            guard let directoryFD = try ScarecrowMacAudioImportStageStore.openInboxIfPresent(root) else { return }
            defer { Darwin.close(directoryFD) }
            guard !ScarecrowMacAudioImportFileIO.entryExists(names.finalName, in: directoryFD),
                  !ScarecrowMacAudioImportFileIO.entryExists(names.partialName, in: directoryFD),
                  !ScarecrowMacAudioImportFileIO.entryExists(names.manifestPartialName, in: directoryFD),
                  !ScarecrowMacAudioImportFileIO.entryExists(names.manifestName, in: directoryFD) else {
                throw ScarecrowMacAudioFileImportError.stageNotOwned
            }
            return
        }
        guard reservation.recordingsRoot == root, reservation.quota === quota else {
            throw ScarecrowMacAudioFileImportError.stageNotOwned
        }
        if let directoryFD = try ScarecrowMacAudioImportStageStore.openInboxIfPresent(root) {
            defer { Darwin.close(directoryFD) }
            guard !ScarecrowMacAudioImportFileIO.entryExists(names.finalName, in: directoryFD),
                  !ScarecrowMacAudioImportFileIO.entryExists(names.partialName, in: directoryFD),
                  !ScarecrowMacAudioImportFileIO.entryExists(names.manifestPartialName, in: directoryFD) else {
                throw ScarecrowMacAudioFileImportError.stageStillPresent
            }
            let manifestIdentityBefore = try ScarecrowMacAudioImportStageStore.regularFileIdentityIfPresent(
                names.manifestName, from: directoryFD, expectedMode: 0o600)
            guard let manifest = try ScarecrowMacAudioImportStageStore.load(stageID: stageID, from: directoryFD),
                  manifest == reservation.manifest else {
                throw ScarecrowMacAudioFileImportError.unsafeLocation
            }
            let manifestIdentityAfter = try ScarecrowMacAudioImportStageStore.regularFileIdentityIfPresent(
                names.manifestName, from: directoryFD, expectedMode: 0o600)
            guard manifestIdentityBefore != nil,
                  manifestIdentityBefore == manifestIdentityAfter else {
                throw ScarecrowMacAudioFileImportError.sourceChanged
            }
            _ = try ScarecrowMacAudioImportStageStore.removeIfPresent(
                names.manifestName,
                from: directoryFD,
                expectedMode: 0o600,
                expectedIdentity: manifestIdentityBefore)
            guard Darwin.fsync(directoryFD) == 0 else { throw ScarecrowMacAudioFileImportError.ioFailure }
        }
        lock.withLock { reservations.removeValue(forKey: stageID) }
        quota.release(reservation.quotaReservationID)
    }

    static func stageReceipt(
        _ manifest: ScarecrowMacAudioImportStageStore.Manifest,
        recordingsRoot: URL,
        quotaReservationID: UUID
    ) -> ScarecrowMacAudioImportStage {
        let stageID = UUID(uuidString: manifest.stageID)!
        let stagedURL = recordingsRoot
            .appendingPathComponent(".audio_import_inbox", isDirectory: true)
            .appendingPathComponent(ScarecrowMacAudioImportFileIO.StageNames(stageID: stageID).finalName)
        return .init(
            stageID: stageID,
            stagedURL: stagedURL,
            audioSHA256: manifest.audioSHA256,
            byteCount: manifest.audioByteCount,
            frameCount: manifest.frameCount,
            sampleRate: manifest.sampleRate,
            channels: manifest.channels,
            sourceSHA256: manifest.sourceSHA256,
            sourceByteCount: manifest.sourceByteCount,
            sourceFormat: manifest.sourceFormat,
            quotaReservationID: quotaReservationID)
    }
}
