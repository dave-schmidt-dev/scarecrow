import AVFoundation
import Foundation
import ScarecrowShared

/// Half-open sample-frame interval on the immutable 16 kHz mono WAV timeline.
public struct ScarecrowSavedLineFrameRange: Equatable, Sendable {
    public let startFrame: Int64
    public let endFrame: Int64

    public init(startFrame: Int64, endFrame: Int64) {
        self.startFrame = startFrame
        self.endFrame = endFrame
    }

    public var frameCount: Int64 { max(0, endFrame - startFrame) }
}

/// Whether a saved transcript line may seek into the original WAV.
public enum ScarecrowSavedLineSeekability: Equatable, Sendable {
    /// Proven endpoints on the common WAV timeline.
    case seekable(ScarecrowSavedLineFrameRange)
    /// Readable text without proven endpoints (untimed, legacy, or incomplete).
    case untimed
    /// Readable text whose range crosses a discontinuity or coverage gap.
    case ambiguous
}

/// One final transcript line from the library-owned event sidecar.
public struct ScarecrowSavedTranscriptLine: Identifiable, Equatable, Sendable {
    public let id: String
    public let text: String
    public let seekability: ScarecrowSavedLineSeekability

    public init(id: String, text: String, seekability: ScarecrowSavedLineSeekability) {
        self.id = id
        self.text = text
        self.seekability = seekability
    }

    public var canSeek: Bool {
        if case .seekable = seekability { return true }
        return false
    }

    public var provenFrameRange: ScarecrowSavedLineFrameRange? {
        if case .seekable(let range) = seekability { return range }
        return nil
    }
}

/// Verified saved detail for Recordings playback.
public struct ScarecrowSavedRecordingDetail: Equatable, Sendable {
    public let sessionID: String
    public let audioURL: URL
    public let audioSHA256: String
    public let audioByteCount: Int64
    public let eventsSHA256: String?
    public let derivedEventsFileName: String?
    public let wavFrameCount: Int64
    public let lines: [ScarecrowSavedTranscriptLine]
    public let isIncomplete: Bool

    public init(
        sessionID: String,
        audioURL: URL,
        audioSHA256: String,
        audioByteCount: Int64,
        eventsSHA256: String?,
        derivedEventsFileName: String?,
        wavFrameCount: Int64,
        lines: [ScarecrowSavedTranscriptLine],
        isIncomplete: Bool
    ) {
        self.sessionID = sessionID
        self.audioURL = audioURL
        self.audioSHA256 = audioSHA256
        self.audioByteCount = audioByteCount
        self.eventsSHA256 = eventsSHA256
        self.derivedEventsFileName = derivedEventsFileName
        self.wavFrameCount = wavFrameCount
        self.lines = lines
        self.isIncomplete = isIncomplete
    }
}

public enum ScarecrowSavedLinePlaybackError: Error, Equatable, LocalizedError, Sendable {
    case invalidWAV
    case sourceMismatch
    case rangeUnavailable
    case captureActive
    case playbackUnavailable(String)

    public var errorDescription: String? {
        switch self {
        case .invalidWAV: return "Saved audio is not a valid 16 kHz mono WAV."
        case .sourceMismatch: return "Saved audio no longer matches the library identity."
        case .rangeUnavailable: return "This line has no proven audio range."
        case .captureActive: return "Stop recording before playing a saved line."
        case .playbackUnavailable(let message): return message
        }
    }
}

/// Pure timeline proof for Batch A sample-frame ranges (`range_*_ms` × 16).
public enum ScarecrowSavedLineTimeline {
    public static let sampleRate: Int64 = 16_000
    public static let samplesPerMillisecond: Int64 = 16

    public static func frames(fromMilliseconds milliseconds: Int64) -> Int64 {
        let (frames, overflow) = milliseconds.multipliedReportingOverflow(by: samplesPerMillisecond)
        guard !overflow else { return milliseconds < 0 ? .min : .max }
        return frames
    }

    /// Decodes the mono Int16 PCM frame count from a closed Scarecrow WAV.
    public static func decodeMono16kFrameCount(wavData: Data) throws -> Int64 {
        guard wavData.count >= 44 else { throw ScarecrowSavedLinePlaybackError.invalidWAV }
        let header = wavData.prefix(44)
        return try decodeMono16kFrameCount(wavHeader: Data(header), fileByteCount: Int64(wavData.count))
    }

    public static func decodeMono16kFrameCount(wavHeader: Data, fileByteCount: Int64) throws -> Int64 {
        guard wavHeader.count >= 44 else { throw ScarecrowSavedLinePlaybackError.invalidWAV }
        let header = wavHeader.prefix(44)
        guard String(data: header[0..<4], encoding: .ascii) == "RIFF",
              String(data: header[8..<12], encoding: .ascii) == "WAVE",
              String(data: header[12..<16], encoding: .ascii) == "fmt ",
              readUInt16(header, 20) == 1,
              readUInt16(header, 22) == 1,
              readUInt32(header, 24) == 16_000,
              readUInt16(header, 32) == 2,
              readUInt16(header, 34) == 16,
              String(data: header[36..<40], encoding: .ascii) == "data" else {
            throw ScarecrowSavedLinePlaybackError.invalidWAV
        }
        let pcmBytes = Int64(readUInt32(header, 40))
        guard pcmBytes >= 0,
              pcmBytes % 2 == 0,
              fileByteCount >= 44 + pcmBytes else {
            throw ScarecrowSavedLinePlaybackError.invalidWAV
        }
        return pcmBytes / 2
    }

    /// Extracts the exact Int16 PCM for a proven half-open frame range.
    public static func pcmSlice(wavData: Data, range: ScarecrowSavedLineFrameRange) throws -> Data {
        let frameCount = try decodeMono16kFrameCount(wavData: wavData)
        guard range.startFrame >= 0,
              range.endFrame > range.startFrame,
              range.endFrame <= frameCount else {
            throw ScarecrowSavedLinePlaybackError.rangeUnavailable
        }
        let start = 44 + Int(range.startFrame) * 2
        let end = 44 + Int(range.endFrame) * 2
        return wavData.subdata(in: start..<end)
    }

    /// Resolves displayable rows without asserting library-side sidecar identity.
    public static func resolveLines(
        events: [ScarecrowSessionEvent],
        wavFrameCount: Int64,
        allowSeek: Bool
    ) -> [ScarecrowSavedTranscriptLine] {
        resolveLinesWithProof(events: events, wavFrameCount: wavFrameCount, allowSeek: allowSeek)
    }

    public static func buildDetail(
        sessionID: String,
        audioURL: URL,
        audioData: Data,
        expectedAudioSHA256: String,
        expectedAudioByteCount: Int64,
        eventsData: Data?,
        eventsSHA256: String?,
        derivedEventsFileName: String?,
        isIncomplete: Bool
    ) throws -> ScarecrowSavedRecordingDetail {
        guard Int64(audioData.count) == expectedAudioByteCount,
              ScarecrowRecordingLibrary.sha256(audioData) == expectedAudioSHA256 else {
            throw ScarecrowSavedLinePlaybackError.sourceMismatch
        }
        let wavFrameCount = try decodeMono16kFrameCount(wavData: audioData)
        let events: [ScarecrowSessionEvent]
        if let eventsData {
            if let eventsSHA256 {
                guard ScarecrowRecordingLibrary.sha256(eventsData) == eventsSHA256 else {
                    throw ScarecrowSavedLinePlaybackError.sourceMismatch
                }
            }
            events = try ScarecrowEventsAsset.decodeCanonicalJSONL(eventsData).events
        } else {
            events = []
        }
        let lines = resolveLinesWithProof(
            events: events,
            wavFrameCount: wavFrameCount,
            allowSeek: !isIncomplete && wavFrameCount > 0,
            sidecarVerified: eventsData != nil && eventsSHA256 != nil,
            audioSHA256: expectedAudioSHA256,
            derivedEventsFileName: derivedEventsFileName)
        return ScarecrowSavedRecordingDetail(
            sessionID: sessionID,
            audioURL: audioURL,
            audioSHA256: expectedAudioSHA256,
            audioByteCount: expectedAudioByteCount,
            eventsSHA256: eventsSHA256,
            derivedEventsFileName: derivedEventsFileName,
            wavFrameCount: wavFrameCount,
            lines: lines,
            isIncomplete: isIncomplete)
    }

    private static func readUInt16(_ data: Data, _ offset: Int) -> UInt16 {
        data.withUnsafeBytes { raw in
            raw.loadUnaligned(fromByteOffset: offset, as: UInt16.self).littleEndian
        }
    }

    private static func readUInt32(_ data: Data, _ offset: Int) -> UInt32 {
        data.withUnsafeBytes { raw in
            raw.loadUnaligned(fromByteOffset: offset, as: UInt32.self).littleEndian
        }
    }
}

/// Single playback owner for saved transcript lines.
@MainActor
public final class ScarecrowSavedLinePlaybackOwner: NSObject, ObservableObject, AVAudioPlayerDelegate {
    @Published public private(set) var playingLineID: String?
    @Published public private(set) var preparingLineID: String?
    @Published public private(set) var isPlaying = false
    @Published public private(set) var lastError: String?

    private var player: AVAudioPlayer?
    private var sliceDirectory: URL?
    private var generation = 0
    private var preparationTask: Task<URL, Error>?
    private var audioSessionActive = false
    private var currentLineSessionID: String?
    private var interruptionObserver: NSObjectProtocol?
    private var routeObserver: NSObjectProtocol?
    private var captureBlocksPlayback = false

    public override init() {
        super.init()
        observeSessionEvents()
    }

    public func setCaptureActive(_ active: Bool) {
        captureBlocksPlayback = active
        if active { relinquish(reason: nil) }
    }

    public func play(
        line: ScarecrowSavedTranscriptLine,
        detail: ScarecrowSavedRecordingDetail
    ) async throws {
        guard !captureBlocksPlayback else {
            throw ScarecrowSavedLinePlaybackError.captureActive
        }
        guard case .seekable(let range) = line.seekability else {
            throw ScarecrowSavedLinePlaybackError.rangeUnavailable
        }
        if currentLineSessionID == detail.sessionID,
           (preparingLineID == line.id || playingLineID == line.id) {
            return
        }
        stopCurrentPlayer(clearError: true)
        let requestGeneration = generation
        preparingLineID = line.id
        currentLineSessionID = detail.sessionID
        let task = Task.detached(priority: .userInitiated) {
            try ScarecrowSavedLineAudioSlice.prepare(detail: detail, range: range)
        }
        preparationTask = task
        let sliceURL: URL
        do {
            sliceURL = try await task.value
        } catch {
            if requestGeneration == generation {
                preparationTask = nil
                preparingLineID = nil
                currentLineSessionID = nil
            }
            throw error
        }
        guard requestGeneration == generation else {
            ScarecrowSavedLineAudioSlice.remove(sliceURL)
            throw CancellationError()
        }
        preparationTask = nil
        preparingLineID = nil
        do {
            let audioSession = AVAudioSession.sharedInstance()
            try audioSession.setCategory(.playback, mode: .default, options: [])
            audioSessionActive = true
            try audioSession.setActive(true)
            sliceDirectory = sliceURL.deletingLastPathComponent()
            guard requestGeneration == generation else { throw CancellationError() }
        } catch {
            ScarecrowSavedLineAudioSlice.remove(sliceURL)
            currentLineSessionID = nil
            deactivateAudioSession()
            throw ScarecrowSavedLinePlaybackError.playbackUnavailable(error.localizedDescription)
        }
        do {
            let player = try AVAudioPlayer(contentsOf: sliceURL)
            player.delegate = self
            guard player.prepareToPlay(), player.play() else {
                throw ScarecrowSavedLinePlaybackError.playbackUnavailable("Saved line playback could not start.")
            }
            self.player = player
            playingLineID = line.id
            isPlaying = true
            lastError = nil
        } catch {
            ScarecrowSavedLineAudioSlice.remove(sliceURL)
            sliceDirectory = nil
            currentLineSessionID = nil
            deactivateAudioSession()
            if let playbackError = error as? ScarecrowSavedLinePlaybackError { throw playbackError }
            throw ScarecrowSavedLinePlaybackError.playbackUnavailable(error.localizedDescription)
        }
    }

    public nonisolated func audioPlayerDidFinishPlaying(_ player: AVAudioPlayer, successfully flag: Bool) {
        Task { @MainActor in
            guard self.player === player else { return }
            self.relinquish(reason: flag ? nil : "Saved line playback failed to finish.")
        }
    }

    public nonisolated func audioPlayerDecodeErrorDidOccur(_ player: AVAudioPlayer, error: Error?) {
        Task { @MainActor in
            guard self.player === player else { return }
            self.relinquish(reason: error?.localizedDescription ?? "Saved line playback failed to decode.")
        }
    }

    public func stop() {
        relinquish(reason: nil)
    }

    public func relinquish(reason: String?) {
        stopCurrentPlayer(clearError: reason == nil)
        if let reason {
            lastError = reason
        }
    }

    private func stopCurrentPlayer(clearError: Bool) {
        generation += 1
        preparationTask?.cancel()
        preparationTask = nil
        preparingLineID = nil
        player?.delegate = nil
        player?.stop()
        player = nil
        playingLineID = nil
        isPlaying = false
        currentLineSessionID = nil
        if clearError {
            lastError = nil
        }
        if let sliceDirectory {
            ScarecrowSavedLineAudioSlice.remove(sliceDirectory.appendingPathComponent("slice.wav"))
            self.sliceDirectory = nil
        }
        deactivateAudioSession()
    }

    private func deactivateAudioSession() {
        guard audioSessionActive else { return }
        audioSessionActive = false
        try? AVAudioSession.sharedInstance().setActive(false, options: .notifyOthersOnDeactivation)
    }

    private func observeSessionEvents() {
        interruptionObserver = NotificationCenter.default.addObserver(
            forName: AVAudioSession.interruptionNotification,
            object: AVAudioSession.sharedInstance(),
            queue: .main
        ) { [weak self] notification in
            guard let info = notification.userInfo,
                  let typeValue = info[AVAudioSessionInterruptionTypeKey] as? UInt,
                  let type = AVAudioSession.InterruptionType(rawValue: typeValue),
                  type == .began else { return }
            Task { @MainActor in
                self?.relinquish(reason: "Playback stopped for an audio interruption.")
            }
        }
        routeObserver = NotificationCenter.default.addObserver(
            forName: AVAudioSession.routeChangeNotification,
            object: AVAudioSession.sharedInstance(),
            queue: .main
        ) { [weak self] notification in
            guard let info = notification.userInfo,
                  let reasonValue = info[AVAudioSessionRouteChangeReasonKey] as? UInt,
                  let reason = AVAudioSession.RouteChangeReason(rawValue: reasonValue),
                  reason == .oldDeviceUnavailable else { return }
            Task { @MainActor in
                self?.relinquish(reason: "Playback stopped after an audio route change.")
            }
        }
    }

}
