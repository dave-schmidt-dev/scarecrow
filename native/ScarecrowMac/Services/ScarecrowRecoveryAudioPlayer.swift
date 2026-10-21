import AVFoundation
import Combine
import Foundation

/// Plays an interrupted recording's original audio without touching the original files.
///
/// A capture WAV whose writer died has a header that claims no audio, so it is
/// copied (header corrected) into a private temporary folder and the copy is
/// played. The copy is deleted when playback stops, the player is replaced, and
/// on the next launch.
@MainActor
public final class ScarecrowRecoveryAudioPlayer: ObservableObject {
    public enum Phase: Equatable {
        case idle
        /// Preparing a playable copy, with the fraction written.
        case preparing(Double)
        case playing
        case paused
        case failed(String)
    }

    @Published public private(set) var phase: Phase = .idle
    @Published public private(set) var recordingID: String?
    @Published public private(set) var channel: String?
    @Published public private(set) var position = 0.0
    @Published public private(set) var duration = 0.0
    /// Runs before audio starts, so other playback can stand down.
    var willPlay: (() -> Void)?

    private let scratchRoot: URL
    private var generation = 0
    private var task: Task<Void, Never>?
    private var scratch: URL?
    private var player: AVQueuePlayer?
    private var items: [AVPlayerItem] = []
    private var starts: [Double] = []
    private var clockObserver: Any?
    private var observers: [NSObjectProtocol] = []

    public static var defaultScratchRoot: URL {
        FileManager.default.temporaryDirectory.appendingPathComponent("ScarecrowRecoveryPreview", isDirectory: true)
    }

    public init(scratchRoot: URL = ScarecrowRecoveryAudioPlayer.defaultScratchRoot) {
        self.scratchRoot = scratchRoot
        // Anything left here is from a previous run that quit mid-playback.
        try? FileManager.default.removeItem(at: scratchRoot)
    }

    public func isActive(recordingID: String, channel: String) -> Bool {
        self.recordingID == recordingID && self.channel == channel && phase != .idle
    }

    public func play(_ source: ScarecrowRecoveryEvidence.Source, recordingID: String) {
        stop()
        willPlay?()
        self.recordingID = recordingID
        channel = source.channel
        duration = source.duration
        phase = .preparing(0)
        let token = generation
        let folder = scratchRoot.appendingPathComponent(UUID().uuidString, isDirectory: true)
        let segments = source.segments
        let name = source.channel
        task = Task.detached(priority: .userInitiated) { [weak self] in
            do {
                try FileManager.default.createDirectory(
                    at: folder, withIntermediateDirectories: true, attributes: [.posixPermissions: 0o700])
                var copies: [URL] = []
                for (index, segment) in segments.enumerated() {
                    let copy = folder.appendingPathComponent("\(name)-\(index + 1).wav")
                    try ScarecrowRecoveryWAV.writePlayableCopy(of: segment.url, info: segment.info, to: copy) { fraction in
                        let overall = (Double(index) + fraction) / Double(segments.count)
                        Task { @MainActor in self?.reportProgress(overall, token: token) }
                    }
                    copies.append(copy)
                }
                await self?.begin(copies, folder: folder, durations: segments.map(\.info.duration), token: token)
            } catch {
                try? FileManager.default.removeItem(at: folder)
                if !(error is CancellationError) {
                    await self?.fail("This audio could not be prepared for playback.", token: token)
                }
            }
        }
    }

    public func pause() {
        guard phase == .playing else { return }
        player?.pause()
        phase = .paused
    }

    public func resume() {
        guard phase == .paused else { return }
        player?.play()
        phase = .playing
    }

    public func stop() {
        generation += 1
        task?.cancel()
        task = nil
        tearDown()
        if let scratch { try? FileManager.default.removeItem(at: scratch) }
        scratch = nil
        recordingID = nil
        channel = nil
        position = 0
        duration = 0
        phase = .idle
    }

    private func reportProgress(_ fraction: Double, token: Int) {
        guard token == generation, case .preparing = phase else { return }
        phase = .preparing(min(1, fraction))
    }

    private func fail(_ message: String, token: Int) {
        guard token == generation else { return }
        tearDown()
        if let scratch { try? FileManager.default.removeItem(at: scratch) }
        scratch = nil
        phase = .failed(message)
    }

    private func begin(_ copies: [URL], folder: URL, durations: [Double], token: Int) {
        guard token == generation else {
            try? FileManager.default.removeItem(at: folder)
            return
        }
        scratch = folder
        items = copies.map { AVPlayerItem(url: $0) }
        var offset = 0.0
        starts = []
        for length in durations {
            starts.append(offset)
            offset += length
        }
        let queue = AVQueuePlayer(items: items)
        player = queue
        if let last = items.last {
            observers.append(NotificationCenter.default.addObserver(
                forName: .AVPlayerItemDidPlayToEndTime, object: last, queue: .main) { [weak self] _ in
                Task { @MainActor in self?.finished(token: token) }
            })
        }
        for item in items {
            observers.append(NotificationCenter.default.addObserver(
                forName: .AVPlayerItemFailedToPlayToEndTime, object: item, queue: .main) { [weak self] _ in
                Task { @MainActor in self?.fail("Audio playback failed.", token: token) }
            })
        }
        clockObserver = queue.addPeriodicTimeObserver(
            forInterval: CMTime(seconds: 0.25, preferredTimescale: 600), queue: .main) { [weak self] time in
            Task { @MainActor in self?.tick(time.seconds, token: token) }
        }
        queue.play()
        phase = .playing
    }

    private func tick(_ seconds: Double, token: Int) {
        guard token == generation, seconds.isFinite, let current = player?.currentItem,
              let index = items.firstIndex(of: current), starts.indices.contains(index) else { return }
        position = min(duration, starts[index] + max(0, seconds))
    }

    private func finished(token: Int) {
        guard token == generation else { return }
        stop()
    }

    private func tearDown() {
        if let clockObserver { player?.removeTimeObserver(clockObserver) }
        clockObserver = nil
        observers.forEach { NotificationCenter.default.removeObserver($0) }
        observers = []
        player?.pause()
        player?.removeAllItems()
        player = nil
        items = []
        starts = []
    }
}
