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
    @Published public private(set) var isPreparing = false
    private var excerptBounds: [(start: Double, end: Double)] = []
    private var generation = 0
    private var itemGeneration = 0
    private var segmentIndex = 0
    private var channel: ScarecrowRecordingAudioChannel?
    private var mix: ScarecrowRecordingMix?
    private var mixTask: Task<Void, Never>?
    private var player: AVPlayer?
    private var playerFactory: (AVPlayerItem) -> AVPlayer = { AVPlayer(playerItem: $0) }
    private var clockObserver: Any?
    private var finishObserver: NSObjectProtocol?
    private var failureObserver: NSObjectProtocol?
    private var loadTask: Task<Void, Never>?
    private var readLease: ScarecrowRecordingArchiveOperations.ReadLease?
    private var segmentPlayer: ((ScarecrowRecordingAudioSegment, Double, @escaping (Result<Void, Error>) -> Void) -> (() -> Void))?
    private var injectedCancel: (() -> Void)?
    public init() {}
    init(playerFactory: @escaping (AVPlayerItem) -> AVPlayer) { self.playerFactory = playerFactory }
    init(segmentPlayer: @escaping (ScarecrowRecordingAudioSegment, Double, @escaping (Result<Void, Error>) -> Void) -> (() -> Void)) {
        self.segmentPlayer = segmentPlayer
    }
    func playVerifiedChannel(_ channel: ScarecrowRecordingAudioChannel, recordingID: String, mix: ScarecrowRecordingMix? = nil) {
        playVerifiedChannelSetup(channel, recordingID: recordingID, mix: mix)
        loadSegment(0, offset: 0, token: generation)
    }
    private func playVerifiedChannelSetup(_ channel: ScarecrowRecordingAudioChannel, recordingID: String, mix: ScarecrowRecordingMix? = nil) {
        stop()
        if let session = channel.segments.first?.url.deletingLastPathComponent() {
            do { try admit(root: session.deletingLastPathComponent(), session: session) }
            catch { self.error = error.localizedDescription; return }
        }
        self.channel = channel; self.mix = mix; self.recordingID = recordingID; channelName = channel.name; duration = channel.duration
    }
    func playVerifiedMix(_ mix: ScarecrowRecordingMix, recordingID: String) {
        playVerifiedChannel(mix.channel, recordingID: recordingID, mix: mix)
    }
    /// Prepare only files bound to this quote, even while post-stop processing owns the recording.
    public func playSpeakerSample(_ sample: ScarecrowSpeakerAudioSample, recordingID: String, libraryRoot: URL, requestID: String? = nil) {
        stop()
        let token = generation
        isPreparing = true
        self.recordingID = recordingID
        loadTask = Task { [weak self] in
            let channel = await Task.detached(priority: .userInitiated) { () -> ScarecrowRecordingAudioChannel? in
                let root = libraryRoot.standardizedFileURL
                let session = root.appendingPathComponent(recordingID).standardizedFileURL
                guard session.deletingLastPathComponent() == root,
                      ScarecrowMacRecordingAudioInventory.directory(root),
                      ScarecrowMacRecordingAudioInventory.directory(session),
                      Self.speakerReviewReadable(session: session, recordingID: recordingID, requestID: requestID) else { return nil }
                let segments = sample.ranges.enumerated().compactMap { index, range -> ScarecrowRecordingAudioSegment? in
                    let url = session.appendingPathComponent(range.file) // layout-ok: quote audio file bound to the verified decision evidence
                    guard url.deletingLastPathComponent() == session,
                          ScarecrowMacRecordingAudioInventory.regular(url),
                          let attrs = try? FileManager.default.attributesOfItem(atPath: url.path),
                          let date = attrs[.modificationDate] as? Date,
                          (attrs[.size] as? NSNumber)?.int64Value == range.byteCount,
                          abs(date.timeIntervalSince1970 - range.modified) < 0.00001 else { return nil }
                    return .init(number: index + 1, url: url, duration: range.duration,
                                 byteCount: range.byteCount, modifiedAt: date)
                }
                guard !segments.isEmpty, segments.count == sample.ranges.count else { return nil }
                return .init(name: "speaker", segments: segments)
            }.value
            guard let self, token == generation, !Task.isCancelled else { return }
            isPreparing = false
            // Setup stops any prior player. This completed preparation must not
            // cancel itself: archive read leases correctly reject cancelled tasks.
            loadTask = nil
            guard let channel else { error = "This quote’s audio changed or is unavailable."; return }
            playVerifiedExcerpts(channel, bounds: sample.ranges.map { ($0.start, $0.end) }, recordingID: recordingID)
        }
    }

    /// A post-stop wait retains .active; only this exact speaker request may read it.
    nonisolated private static func speakerReviewReadable(session: URL, recordingID: String, requestID: String?) -> Bool {
        let marker = session.appendingPathComponent(".active")
        let linked = (try? marker.resourceValues(forKeys: [.isSymbolicLinkKey]))?.isSymbolicLink == true
        if !FileManager.default.fileExists(atPath: marker.path) && !linked { return true }
        guard let requestID, ScarecrowMacRecordingAudioInventory.regular(marker),
              let attrs = try? FileManager.default.attributesOfItem(atPath: marker.path),
              let size = (attrs[.size] as? NSNumber)?.intValue, size <= 262_144,
              let bytes = try? Data(contentsOf: marker),
              let raw = try? JSONSerialization.jsonObject(with: bytes) as? [String: Any],
              raw["phase"] as? String == "awaiting-decision",
              let decision = raw["decision"] as? [String: Any],
              decision["kind"] as? String == "speaker",
              decision["request_id"] as? String == requestID,
              let context = decision["context"] as? [String: Any],
              context["recording_id"] as? String == recordingID else { return false }
        return true
    }

    /// Shares the normal player's ownership, stale-callback fencing and teardown.
    func playVerifiedExcerpts(_ channel: ScarecrowRecordingAudioChannel,
                              bounds: [(start: Double, end: Double)], recordingID: String) {
        playVerifiedChannelSetup(channel, recordingID: recordingID)
        guard self.channel != nil, !bounds.isEmpty, bounds.count == channel.segments.count,
              zip(bounds, channel.segments).allSatisfy({ bound, segment in
                  bound.start.isFinite && bound.end.isFinite && bound.start >= 0
                      && bound.end > bound.start && bound.end <= (segment.duration ?? 0) + 0.0001
              }) else { stop(); error = "Quote audio range is unavailable."; return }
        excerptBounds = bounds
        loadSegment(0, offset: bounds[0].start, token: generation)
    }
    public var canSeek: Bool { duration != nil && error == nil && excerptBounds.isEmpty }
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
        generation += 1; loadTask?.cancel(); loadTask = nil; isPreparing = false; excerptBounds = []; tearDownPlayer()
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
        if excerptBounds.indices.contains(index) {
            item.forwardPlaybackEndTime = CMTime(seconds: excerptBounds[index].end, preferredTimescale: 600)
        }
        let player = playerFactory(item); self.player = player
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
        if index + 1 < channel.segments.count { loadSegment(index + 1, offset: excerptBounds.indices.contains(index + 1) ? excerptBounds[index + 1].start : 0, token: token) }
        else { position = duration ?? position; tearDownPlayer(); isPlaying = false }
    }
    private func fail(_ message: String) { tearDownPlayer(); isPlaying = false; error = message }
}
