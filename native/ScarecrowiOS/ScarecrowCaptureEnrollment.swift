import CryptoKit
import Foundation
import ScarecrowShared

/// Capture-local intent survives both a failed library write and process loss.
/// Closing intents never authorize an audio read; finalized intents carry explicit proof.
struct ScarecrowCaptureEnrollmentIntent: Codable, Equatable, Sendable, Identifiable {
    enum Stage: String, Codable { case closing, finalized }
    let sessionID: String
    let createdAt: Date
    let audioURL: URL
    var stage: Stage
    var eventsAsset: ScarecrowEventsAsset
    let displayTitle: String?
    let details: String?
    var audioProvenClosed: Bool
    var speechFinalized: Bool
    var speechFailure: String?
    var id: String { sessionID }
}

@MainActor
final class ScarecrowCaptureEnrollment {
    private let directory: URL
    private let durability: ScarecrowRecordingDurability
    private(set) var intents: [String: ScarecrowCaptureEnrollmentIntent] = [:]
    private var saving: Set<String> = []

    init(directory: URL, durability: ScarecrowRecordingDurability = .init()) {
        self.directory = directory
        self.durability = durability
    }

    func restore() throws {
        guard FileManager.default.fileExists(atPath: directory.path) else { return }
        for url in try FileManager.default.contentsOfDirectory(at: directory, includingPropertiesForKeys: nil)
            where url.pathExtension == "enrollment" {
            let intent = try JSONDecoder().decode(ScarecrowCaptureEnrollmentIntent.self, from: Data(contentsOf: url))
            _ = try ScarecrowCanonicalSessionID.validate(intent.sessionID)
            guard intent.audioURL.deletingLastPathComponent().standardizedFileURL == directory.standardizedFileURL,
                  url == intent.audioURL.appendingPathExtension("enrollment") else {
                throw ScarecrowRecordingLibraryError.storage("invalid capture intent path")
            }
            intents[intent.sessionID] = intent
        }
    }

    func persist(_ intent: ScarecrowCaptureEnrollmentIntent) throws {
        // Retain the original in-memory evidence even when disk persistence fails.
        intents[intent.sessionID] = intent
        try durability.write(try JSONEncoder().encode(intent), to: intent.audioURL.appendingPathExtension("enrollment"))
    }

    func finalize(_ intent: ScarecrowCaptureEnrollmentIntent, outcome: ScarecrowSpeechCloseOutcome,
                  eventsAsset: ScarecrowEventsAsset) throws -> ScarecrowCaptureEnrollmentIntent {
        guard outcome.isAudioProvenClosed else {
            throw ScarecrowRecordingLibraryError.storage("audio closure was not proven")
        }
        var finalized = intent
        finalized.stage = .finalized
        finalized.audioProvenClosed = true
        finalized.eventsAsset = eventsAsset
        switch outcome.speech {
        case .finalized:
            let hasGap = (outcome.preResumeCaptureOffsetSeconds ?? 0) > 0 || outcome.audioCoverage?.uncoveredAudioRange != nil
            finalized.speechFinalized = !hasGap
            finalized.speechFailure = hasGap ? "Part of the recovered audio has no speech coverage." : nil
        case .incomplete(let reason): finalized.speechFinalized = false; finalized.speechFailure = reason
        }
        try persist(finalized)
        return finalized
    }

    /// Retries only durable enrollment. It never reopens the microphone.
    /// Release staging only after the real adapter durably journals library-owned bytes.
    func enroll(_ intent: ScarecrowCaptureEnrollmentIntent,
                uploader: any ScarecrowiOSUploadProviding,
                prepareDelivery: @MainActor () async throws -> Void = {}) async throws -> Bool {
        guard intents[intent.sessionID] == intent, !saving.contains(intent.sessionID) else { return false }
        guard intent.stage == .finalized, intent.audioProvenClosed else {
            throw ScarecrowRecordingLibraryError.storage("capture requires explicit recovery")
        }
        saving.insert(intent.sessionID)
        defer { saving.remove(intent.sessionID) }
        // A previous finalized-intent write may have failed after close. Retry
        // it before allowing the library to read any bytes.
        try persist(intent)
        try await uploader.commitRecordingToLibrary(
            sessionID: intent.sessionID, createdAt: intent.createdAt, audioURL: intent.audioURL,
            displayTitle: intent.displayTitle, details: intent.details,
            isIncomplete: !intent.speechFinalized, eventsAsset: intent.eventsAsset)
        guard intent.speechFinalized else {
            // An incomplete row is useful evidence, but it is not an enrolled
            // recording. Keep its source, journal, and intent for catch-up.
            return false
        }
        // Keep the exact intent and existing per-session reservation until
        // delivery packaging succeeds; retries never reconstruct its events.
        try await prepareDelivery()
        let captureJournal = ScarecrowCaptureJournal(
            audioURL: intent.audioURL, sessionID: intent.sessionID,
            createdAt: intent.createdAt, durability: durability)
        try captureJournal.restore()
        if uploader.canReleaseCaptureStaging {
            // The uploader has durably committed both the library and outbox.
            // Validate that exact archive before releasing local capture bytes.
            let libraryURL = try await uploader.recordingAssetURL(sessionID: intent.sessionID)
            guard intent.audioURL.deletingLastPathComponent().standardizedFileURL == directory.standardizedFileURL,
                  intent.audioURL.pathExtension == "wav",
                  libraryURL.standardizedFileURL != intent.audioURL.standardizedFileURL else {
                throw ScarecrowRecordingLibraryError.storage("invalid capture cleanup path")
            }
            if FileManager.default.fileExists(atPath: intent.audioURL.path) {
                guard try filesAreEqual(intent.audioURL, libraryURL) else {
                    throw ScarecrowRecordingLibraryError.corruptAsset(intent.sessionID)
                }
                try durability.remove(intent.audioURL)
            }
        }
        // Retain the journal and replay generation through incomplete speech,
        // package failures, and staging validation failures above.
        try captureJournal.cleanup()
        try durability.remove(intent.audioURL.appendingPathExtension("incomplete"))
        try durability.remove(intent.audioURL.appendingPathExtension("enrollment"))
        intents[intent.sessionID] = nil
        return true
    }

    /// Compares complete audio files without holding both recordings in memory.
    private func filesAreEqual(_ firstURL: URL, _ secondURL: URL) throws -> Bool {
        let first = try FileHandle(forReadingFrom: firstURL)
        defer { try? first.close() }
        let second = try FileHandle(forReadingFrom: secondURL)
        defer { try? second.close() }
        while true {
            let firstChunk = try first.read(upToCount: 64 * 1024) ?? Data()
            let secondChunk = try second.read(upToCount: 64 * 1024) ?? Data()
            guard firstChunk == secondChunk else { return false }
            if firstChunk.isEmpty { return true }
        }
    }

    /// Explicit discard owns only this capture's staging and intent. Admission
    /// is released by the caller only after every removal is durably recorded.
    func discard(_ audioURL: URL) throws {
        guard audioURL.deletingLastPathComponent().standardizedFileURL == directory.standardizedFileURL,
              audioURL.pathExtension.lowercased() == "wav" else {
            throw ScarecrowRecordingLibraryError.storage("invalid capture discard path")
        }
        try durability.remove(audioURL)
        try durability.remove(audioURL.appendingPathExtension("incomplete"))
        try durability.remove(audioURL.appendingPathExtension("enrollment"))
        for key in intents.keys.filter({ intents[$0]?.audioURL == audioURL }) {
            intents[key] = nil
        }
    }

    var pendingSaves: [ScarecrowCaptureEnrollmentIntent] {
        intents.values.filter { $0.audioProvenClosed && $0.stage == .finalized }
            .sorted { $0.createdAt < $1.createdAt }
    }
}
