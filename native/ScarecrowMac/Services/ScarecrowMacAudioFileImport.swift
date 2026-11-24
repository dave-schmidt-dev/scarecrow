import AVFAudio
import CryptoKit
import Darwin
import Foundation

public enum ScarecrowMacAudioImportSourceFormat: String, Codable, Equatable, Sendable {
    case wav
    case m4a
    case mp3
}

public struct ScarecrowMacAudioImportProgress: Equatable, Sendable {
    public enum Phase: String, Equatable, Sendable {
        case validating
        case hashingSource
        case decoding
        case finalizing
    }

    public let phase: Phase
    public let framesDecoded: Int64
    public let totalFrames: Int64?
    public let bytesProcessed: Int64?
    public let totalBytes: Int64?

    public init(
        phase: Phase,
        framesDecoded: Int64 = 0,
        totalFrames: Int64? = nil,
        bytesProcessed: Int64? = nil,
        totalBytes: Int64? = nil
    ) {
        self.phase = phase
        self.framesDecoded = framesDecoded
        self.totalFrames = totalFrames
        self.bytesProcessed = bytesProcessed
        self.totalBytes = totalBytes
    }
}

/// Thread-safe cancellation shared by the import task and its synchronous decoder.
public final class ScarecrowMacAudioImportCancellation: @unchecked Sendable {
    private let lock = NSLock()
    private var cancelled = false

    public init() {}

    public func cancel() { lock.withLock { cancelled = true } }
    public var isCancelled: Bool { lock.withLock { cancelled } }
}

public struct ScarecrowMacAudioImportStage: Equatable, Sendable {
    public let stageID: UUID
    public let stagedURL: URL
    public let audioSHA256: String
    public let byteCount: Int64
    public let frameCount: Int64
    public let sampleRate: Int
    public let channels: Int
    public let sourceSHA256: String
    public let sourceByteCount: Int64
    public let sourceFormat: ScarecrowMacAudioImportSourceFormat
    public let quotaReservationID: UUID

    public var duration: Double { Double(frameCount) / Double(sampleRate) }
}

public enum ScarecrowMacAudioFileImportError: LocalizedError, Equatable {
    case cancelled
    case unsupportedFormat
    case invalidAudio
    case sourceTooLarge
    case durationTooLong
    case sourceChanged
    case unsafeLocation
    case outputTooLarge
    case stageNotOwned
    case stageStillPresent
    case ioFailure

    public var errorDescription: String? {
        switch self {
        case .cancelled: "Audio import was cancelled."
        case .unsupportedFormat: "Choose a WAV, M4A or MP3 audio file."
        case .invalidAudio: "The selected file could not be decoded as audio."
        case .sourceTooLarge: "The selected audio file exceeds the 2 GiB import limit."
        case .durationTooLong: "The decoded audio exceeds the 8 hour import limit."
        case .sourceChanged: "The selected audio file changed while it was being imported."
        case .unsafeLocation: "The selected file or import folder is not a safe regular file or folder."
        case .outputTooLarge: "The decoded audio exceeds the 8 hour import limit."
        case .stageNotOwned: "This audio import stage is no longer owned by this importer."
        case .stageStillPresent: "The audio import stage has not been claimed or removed yet."
        case .ioFailure: "The audio import stage could not be written safely."
        }
    }
}

/// Converts local WAV, M4A and MP3 files to private 16 kHz mono PCM WAV stages.
///
/// Import runs synchronously on the caller's worker task. Cancellation is checked
/// between bounded decode, hash and write chunks; every thrown path closes file
/// descriptors, removes the partial stage and releases its disk reservation.
public final class ScarecrowMacAudioFileImport: @unchecked Sendable {
    public typealias ProgressHandler = @Sendable (ScarecrowMacAudioImportProgress) -> Void

    struct StageReservation {
        let quotaReservationID: UUID
        let quota: ScarecrowMacImportQuota
        let recordingsRoot: URL
        let manifest: ScarecrowMacAudioImportStageStore.Manifest
    }

    public static let shared = ScarecrowMacAudioFileImport()
    public static let maximumSourceBytes: Int64 = 2 * 1_024 * 1_024 * 1_024
    public static let maximumOutputFrames: Int64 = 8 * 60 * 60 * 16_000
    public static let outputSampleRate = 16_000
    public static let outputChannels = 1

    let lock = NSLock()
    let recoveryLock = NSLock()
    var reservations: [UUID: StageReservation] = [:]
    var activeStageIDs = Set<UUID>()

    public init() {}

    /// Decodes a selected file into `.audio_import_inbox/<uuid>.wav`.
    ///
    /// The caller should run this method off the main thread. The security-scoped
    /// URL is accessed only for this call, and no filename or original path is
    /// included in the returned stage metadata.
    public func stage(
        sourceURL: URL,
        recordingsRoot: URL,
        quota: ScarecrowMacImportQuota,
        cancellation: ScarecrowMacAudioImportCancellation,
        progress: @escaping ProgressHandler = { _ in }
    ) throws -> ScarecrowMacAudioImportStage {
        let stageID = UUID()
        let root = recordingsRoot.standardizedFileURL
        let names = ScarecrowMacAudioImportFileIO.StageNames(stageID: stageID)
        var reservation: UUID?
        var directoryFD: Int32 = -1
        var tempCreated = false
        var finalCreated = false
        _ = lock.withLock { activeStageIDs.insert(stageID) }
        let didStartAccess = sourceURL.startAccessingSecurityScopedResource()
        defer {
            lock.withLock { activeStageIDs.remove(stageID) }
            if tempCreated || finalCreated {
                ScarecrowMacAudioImportFileIO.cleanup(names: names, recordingsRoot: root, directoryFD: directoryFD)
            }
            if directoryFD >= 0 { Darwin.close(directoryFD) }
            if didStartAccess { sourceURL.stopAccessingSecurityScopedResource() }
            if let reservation { quota.release(reservation) }
        }

        try Self.checkCancellation(cancellation)
        progress(.init(phase: .validating))
        let expectedFormat = try ScarecrowMacAudioImportFileIO.expectedFormat(for: sourceURL)
        let sourceFD = try ScarecrowMacAudioImportFileIO.openSource(sourceURL)
        defer { Darwin.close(sourceFD) }
        let sourceIdentity = try ScarecrowMacAudioImportFileIO.fingerprint(fd: sourceFD)
        guard sourceIdentity.byteCount > 0 else { throw ScarecrowMacAudioFileImportError.invalidAudio }
        guard sourceIdentity.byteCount <= Self.maximumSourceBytes else {
            throw ScarecrowMacAudioFileImportError.sourceTooLarge
        }
        guard try ScarecrowMacAudioImportFileIO.headerFormat(fd: sourceFD, byteCount: sourceIdentity.byteCount) == expectedFormat else {
            throw ScarecrowMacAudioFileImportError.unsupportedFormat
        }

        let audioFile: AVAudioFile
        do { audioFile = try AVAudioFile(forReading: sourceURL) }
        catch { throw ScarecrowMacAudioFileImportError.invalidAudio }
        let inputFormat = audioFile.processingFormat
        guard audioFile.length > 0,
              inputFormat.sampleRate.isFinite,
              (8_000...384_000).contains(inputFormat.sampleRate),
              (1...8).contains(Int(inputFormat.channelCount)) else {
            throw ScarecrowMacAudioFileImportError.invalidAudio
        }
        let estimatedFrames = try ScarecrowMacAudioImportFileIO.estimateOutputFrames(
            sourceFrames: audioFile.length, sourceRate: inputFormat.sampleRate)
        let (paddedEstimate, paddingOverflow) = estimatedFrames.addingReportingOverflow(Int64(2 * Self.outputSampleRate))
        let reservedFrames = paddingOverflow
            ? Self.maximumOutputFrames
            : min(Self.maximumOutputFrames, paddedEstimate)
        let (reservedAudioBytes, byteOverflow) = reservedFrames.multipliedReportingOverflow(by: 2)
        let (reservationBytes, headerOverflow) = reservedAudioBytes.addingReportingOverflow(44)
        guard !byteOverflow, !headerOverflow else { throw ScarecrowMacAudioFileImportError.durationTooLong }
        reservation = try quota.reserve(audioBytes: reservationBytes, eventsBytes: nil)

        let stageDirectory = try ScarecrowMacAudioImportFileIO.prepareInbox(root)
        directoryFD = stageDirectory
        let stagedURL = root
            .appendingPathComponent(".audio_import_inbox", isDirectory: true)
            .appendingPathComponent(names.finalName)

        try Self.checkCancellation(cancellation)
        progress(.init(phase: .hashingSource, bytesProcessed: 0, totalBytes: sourceIdentity.byteCount))
        let sourceDigest = try ScarecrowMacAudioImportFileIO.digest(
            fd: sourceFD,
            byteCount: sourceIdentity.byteCount,
            cancellation: cancellation,
            onProgress: { bytes in
                progress(.init(
                    phase: .hashingSource,
                    bytesProcessed: bytes,
                    totalBytes: sourceIdentity.byteCount))
            })

        let outputFD = Darwin.openat(
            stageDirectory,
            names.partialName,
            O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC,
            mode_t(0o600))
        guard outputFD >= 0 else { throw ScarecrowMacAudioFileImportError.ioFailure }
        tempCreated = true

        var decodedFrameCount: Int64 = 0
        do {
            try ScarecrowMacAudioImportFileIO.writeWAVHeader(dataBytes: 0, to: outputFD)
            guard Darwin.lseek(outputFD, 44, SEEK_SET) == 44 else {
                throw ScarecrowMacAudioFileImportError.ioFailure
            }
            decodedFrameCount = try ScarecrowMacAudioImportFileIO.decode(
                audioFile: audioFile,
                sourceFormat: inputFormat,
                outputFD: outputFD,
                estimatedFrames: estimatedFrames,
                reservedFrames: reservedFrames,
                cancellation: cancellation,
                progress: progress)
            try Self.checkCancellation(cancellation)
            guard decodedFrameCount > 0 else { throw ScarecrowMacAudioFileImportError.invalidAudio }
            let (dataBytes, dataOverflow) = decodedFrameCount.multipliedReportingOverflow(by: 2)
            guard !dataOverflow, dataBytes <= Self.maximumOutputFrames * 2 else {
                throw ScarecrowMacAudioFileImportError.outputTooLarge
            }
            try ScarecrowMacAudioImportFileIO.writeWAVHeader(dataBytes: dataBytes, to: outputFD)
            guard Darwin.fchmod(outputFD, mode_t(0o600)) == 0, Darwin.fsync(outputFD) == 0 else {
                throw ScarecrowMacAudioFileImportError.ioFailure
            }
        } catch {
            Darwin.close(outputFD)
            throw error
        }
        guard Darwin.close(outputFD) == 0 else { throw ScarecrowMacAudioFileImportError.ioFailure }
        try Self.checkCancellation(cancellation)
        progress(.init(phase: .finalizing, framesDecoded: decodedFrameCount, totalFrames: estimatedFrames))
        try Self.checkCancellation(cancellation)

        // Hard-link publication is atomic and refuses to replace an existing entry.
        guard Darwin.linkat(stageDirectory, names.partialName, stageDirectory, names.finalName, 0) == 0 else {
            throw ScarecrowMacAudioFileImportError.ioFailure
        }
        finalCreated = true
        guard Darwin.unlinkat(stageDirectory, names.partialName, 0) == 0,
              Darwin.fsync(stageDirectory) == 0 else {
            throw ScarecrowMacAudioFileImportError.ioFailure
        }
        tempCreated = false
        try Self.checkCancellation(cancellation)
        let output = try ScarecrowMacAudioImportFileIO.inspectOutput(
            stagedURL, expectedFrameCount: decodedFrameCount, cancellation: cancellation)
        guard output.byteCount <= reservationBytes else {
            throw ScarecrowMacAudioFileImportError.outputTooLarge
        }
        try ScarecrowMacAudioImportFileIO.verifySourceUnchanged(
            sourceFD: sourceFD,
            sourceURL: sourceURL,
            initialIdentity: sourceIdentity,
            expectedDigest: sourceDigest,
            cancellation: cancellation)

        guard let reservationID = reservation else { throw ScarecrowMacAudioFileImportError.ioFailure }
        let manifest = ScarecrowMacAudioImportStageStore.Manifest(
            schemaVersion: 1,
            stageID: stageID.uuidString.lowercased(),
            sourceSHA256: sourceDigest,
            sourceByteCount: sourceIdentity.byteCount,
            sourceFormat: expectedFormat,
            audioSHA256: output.digest,
            audioByteCount: output.byteCount,
            frameCount: decodedFrameCount,
            sampleRate: Self.outputSampleRate,
            channels: Self.outputChannels,
            sampleFormat: "s16le")
        try ScarecrowMacAudioImportStageStore.write(manifest, to: stageDirectory)
        lock.withLock {
            reservations[stageID] = StageReservation(
                quotaReservationID: reservationID,
                quota: quota,
                recordingsRoot: root,
                manifest: manifest)
        }
        reservation = nil
        finalCreated = false
        return Self.stageReceipt(manifest, recordingsRoot: root, quotaReservationID: reservationID)
    }

    static func checkCancellation(_ cancellation: ScarecrowMacAudioImportCancellation) throws {
        if cancellation.isCancelled { throw ScarecrowMacAudioFileImportError.cancelled }
    }
}
