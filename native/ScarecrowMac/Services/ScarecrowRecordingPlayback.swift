import AVFoundation
import Combine
import Foundation

/// One selected channel owns a sequential player and its recorded-audio clock.
@MainActor
public final class ScarecrowRecordingPlayback: ObservableObject {
    @Published public private(set) var recordingID: String?
    @Published public private(set) var channelName: String?
    @Published public private(set) var position = 0.0
    @Published public private(set) var duration: Double?
    @Published public private(set) var isPlaying = false
    @Published public private(set) var error: String?
    private var generation = 0
    private var itemGeneration = 0
    private var segmentIndex = 0
    private var channel: ScarecrowRecordingAudioChannel?
    private var mix: ScarecrowRecordingMix?
    private var mixTask: Task<Void, Never>?
    private var player: AVPlayer?
    private var clockObserver: Any?
    private var finishObserver: NSObjectProtocol?
    private var failureObserver: NSObjectProtocol?
    private var loadTask: Task<Void, Never>?
    private var readLease: ScarecrowRecordingArchiveOperations.ReadLease?
    private var segmentPlayer: ((ScarecrowRecordingAudioSegment, Double, @escaping (Result<Void, Error>) -> Void) -> (() -> Void))?
    private var injectedCancel: (() -> Void)?
    public init() {}
    init(segmentPlayer: @escaping (ScarecrowRecordingAudioSegment, Double, @escaping (Result<Void, Error>) -> Void) -> (() -> Void)) {
        self.segmentPlayer = segmentPlayer
    }
    func playVerifiedChannel(_ channel: ScarecrowRecordingAudioChannel, recordingID: String, mix: ScarecrowRecordingMix? = nil) {
        stop()
        if let session = channel.segments.first?.url.deletingLastPathComponent() {
            do { try admit(root: session.deletingLastPathComponent(), session: session) }
            catch { self.error = error.localizedDescription; return }
        }
        self.channel = channel; self.mix = mix; self.recordingID = recordingID; channelName = channel.name; duration = channel.duration
        loadSegment(0, offset: 0, token: generation)
    }
    func playVerifiedMix(_ mix: ScarecrowRecordingMix, recordingID: String) {
        playVerifiedChannel(mix.channel, recordingID: recordingID, mix: mix)
    }
    public var canSeek: Bool { duration != nil && error == nil }
    public func play(recordingID: String, session: URL, libraryRoot: URL, channelName: String) {
        stop(); let token = generation
        do { try admit(root: libraryRoot, session: session) }
        catch { self.error = error.localizedDescription; return }
        self.recordingID = recordingID; self.channelName = channelName
        loadTask = Task { [weak self] in
            let inventory = await Task.detached(priority: .userInitiated) {
                // Inventory I/O has its own lease, retained even if stop cancels its awaiting task.
                guard let scan = try? ScarecrowRecordingArchiveOperations.beginRead(
                    root: libraryRoot, recordingID: session.lastPathComponent) else {
                    return ScarecrowMacRecordingAudioInventory(unavailableReason: "Recording recovery is pending.")
                }
                defer { scan.close() }
                guard (try? scan.validate()) != nil else { return ScarecrowMacRecordingAudioInventory(unavailableReason: "Recording recovery is pending.") }
                return ScarecrowMacRecordingAudioInventory.scan(session: session, libraryRoot: libraryRoot)
            }.value
            guard let self, token == generation, !Task.isCancelled else { return }
            if channelName == ScarecrowRecordingMixedAlignment.channelName {
                guard inventory.unavailableReason == nil, let mix = inventory.mixed?.mix else {
                    error = inventory.unavailableReason ?? inventory.mixed?.unavailableReason ?? "Mixed playback is unavailable."
                    return
                }
                self.mix = mix; self.channel = mix.channel; duration = mix.duration; loadSegment(0, offset: 0, token: token)
                return
            }
            guard inventory.unavailableReason == nil,
                  let channel = inventory.channels.first(where: { $0.name == channelName }),
                  channel.unavailableReason == nil, !channel.segments.isEmpty else {
                error = inventory.unavailableReason ?? inventory.channels.first(where: { $0.name == channelName })?.unavailableReason ?? "Channel audio is unavailable."
                return
            }
            self.channel = channel; duration = channel.duration; loadSegment(0, offset: 0, token: token)
        }
    }
    public func pause() { player?.pause(); isPlaying = false }
    public func resume() {
        guard error == nil, channel != nil else { return }
        if mixTask != nil && player == nil { isPlaying = true }
        else if player == nil && injectedCancel == nil { loadSegment(0, offset: 0, token: generation) }
        else { player?.play(); isPlaying = true }
    }
    public func seek(to target: Double) {
        guard let location = channel?.locate(target), canSeek else { return }
        loadSegment(location.index, offset: location.offset, token: generation)
    }
    public func stop() {
        generation += 1; loadTask?.cancel(); loadTask = nil; tearDownPlayer()
        readLease?.close(); readLease = nil
        channel = nil; mix = nil; recordingID = nil; channelName = nil; position = 0; duration = nil; isPlaying = false; error = nil
    }
    private func admit(root: URL, session: URL) throws {
        readLease = try ScarecrowRecordingArchiveOperations.beginRead(root: root, recordingID: session.lastPathComponent) { [weak self] in
            await self?.stop()
        }
    }
    private func tearDownPlayer() {
        itemGeneration += 1; injectedCancel?(); injectedCancel = nil
        mixTask?.cancel(); mixTask = nil
        player?.pause()
        if let clockObserver { player?.removeTimeObserver(clockObserver) }; clockObserver = nil
        if let finishObserver { NotificationCenter.default.removeObserver(finishObserver) }; finishObserver = nil
        if let failureObserver { NotificationCenter.default.removeObserver(failureObserver) }; failureObserver = nil
        player?.currentItem?.asset.cancelLoading()
        player?.replaceCurrentItem(with: nil)
        player = nil
    }
    private func loadSegment(_ index: Int, offset: Double, token: Int) {
        guard token == generation, let channel, channel.segments.indices.contains(index) else { return }
        tearDownPlayer()
        let itemToken = itemGeneration
        let segment = channel.segments[index]
        guard (try? readLease?.validate()) != nil, segment.isCurrent(), mix?.isCurrent() ?? true else {
            fail("Audio segment changed or is unavailable."); return
        }
        segmentIndex = index
        position = channel.globalPosition(index: index, localTime: offset) ?? offset
        if let segmentPlayer {
            isPlaying = true
            injectedCancel = segmentPlayer(segment, offset) { [weak self] result in
                guard let self, token == generation, itemToken == itemGeneration else { return }
                switch result { case .success: segmentFinished(token: token, index: index)
                case .failure: fail("Audio playback failed. Try the channel again.") }
            }
            return
        }
        if let mix {
            isPlaying = true  // Pause during the composition load is honoured below.
            mixTask = Task { [weak self] in
                let composition = try? await ScarecrowRecordingMixedAlignment.composition(mix)
                guard let self, token == generation, itemToken == itemGeneration, !Task.isCancelled else { return }
                guard let composition else { fail("Mixed playback failed. Try Mic or System."); return }
                startPlayer(AVPlayerItem(asset: composition), offset: offset, token: token, itemToken: itemToken, index: index,
                            play: isPlaying)
            }
            return
        }
        startPlayer(AVPlayerItem(url: segment.url), offset: offset, token: token, itemToken: itemToken, index: index)
    }
    private func startPlayer(_ item: AVPlayerItem, offset: Double, token: Int, itemToken: Int, index: Int, play: Bool = true) {
        guard let channel else { return }
        let player = AVPlayer(playerItem: item); self.player = player
        finishObserver = NotificationCenter.default.addObserver(forName: .AVPlayerItemDidPlayToEndTime, object: item, queue: .main) { [weak self] _ in
            Task { @MainActor [weak self] in guard let self, itemToken == self.itemGeneration else { return }; self.segmentFinished(token: token, index: index) }
        }
        failureObserver = NotificationCenter.default.addObserver(forName: .AVPlayerItemFailedToPlayToEndTime, object: item, queue: .main) { [weak self] _ in
            Task { @MainActor [weak self] in guard let self, token == self.generation, itemToken == self.itemGeneration else { return }; self.fail("Audio playback failed. Try the channel again.") }
        }
        clockObserver = player.addPeriodicTimeObserver(forInterval: CMTime(seconds: 0.1, preferredTimescale: 600), queue: .main) { [weak self] time in
            let local = time.seconds
            Task { @MainActor [weak self] in
                guard let self, token == generation, itemToken == itemGeneration, index == segmentIndex, local.isFinite else { return }
                position = channel.globalPosition(index: index, localTime: local) ?? max(0, local)
            }
        }
        player.seek(to: CMTime(seconds: offset, preferredTimescale: 600), toleranceBefore: .zero, toleranceAfter: .zero)
        if play { player.play(); isPlaying = true }
    }
    private func segmentFinished(token: Int, index: Int) {
        guard token == generation, index == segmentIndex, let channel else { return }
        if index + 1 < channel.segments.count { loadSegment(index + 1, offset: 0, token: token) }
        else { position = duration ?? position; tearDownPlayer(); isPlaying = false }
    }
    private func fail(_ message: String) { tearDownPlayer(); isPlaying = false; error = message }
}
