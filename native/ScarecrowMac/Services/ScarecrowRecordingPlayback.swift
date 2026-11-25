import AVFoundation
import Combine
import CryptoKit
import Darwin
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
    private var verificationTask: Task<[(String?, (frames: Int64, rate: Int)?)], Never>?
    private var verificationTimeoutTask: Task<Void, Never>?
    private var verificationTimeoutNanoseconds: UInt64 = 60_000_000_000
    private var assetVerifier: @Sendable (ScarecrowRecordingAssetVerification) -> (String?, (frames: Int64, rate: Int)?) = {
        (ScarecrowRecordingPlayback.fileSHA256($0), ScarecrowRecordingMixedAlignment.audioFrames($0.url))
    }
    private var readLease: ScarecrowRecordingArchiveOperations.ReadLease?
    private var segmentPlayer: ((ScarecrowRecordingAudioSegment, Double, @escaping (Result<Void, Error>) -> Void) -> (() -> Void))?
    private var injectedCancel: (() -> Void)?
    public init() {}
    init(playerFactory: @escaping (AVPlayerItem) -> AVPlayer) { self.playerFactory = playerFactory }
    init(segmentPlayer: @escaping (ScarecrowRecordingAudioSegment, Double, @escaping (Result<Void, Error>) -> Void) -> (() -> Void)) {
        self.segmentPlayer = segmentPlayer
    }
    init(segmentPlayer: @escaping (ScarecrowRecordingAudioSegment, Double, @escaping (Result<Void, Error>) -> Void) -> (() -> Void),
         verificationTimeout: TimeInterval,
         assetVerifier: @escaping @Sendable (ScarecrowRecordingAssetVerification) -> (String?, (frames: Int64, rate: Int)?)) {
        self.segmentPlayer = segmentPlayer
        verificationTimeoutNanoseconds = UInt64(max(0.001, min(600, verificationTimeout)) * 1_000_000_000)
        self.assetVerifier = assetVerifier
    }
    init(verificationTimeout: TimeInterval = 60,
         assetVerifier: (@Sendable (ScarecrowRecordingAssetVerification) -> (String?, (frames: Int64, rate: Int)?))? = nil) {
        verificationTimeoutNanoseconds = UInt64(max(0.001, min(600, verificationTimeout)) * 1_000_000_000)
        self.assetVerifier = assetVerifier ?? {
            (ScarecrowRecordingPlayback.fileSHA256($0), ScarecrowRecordingMixedAlignment.audioFrames($0.url))
        }
    }
    func playVerifiedChannel(_ channel: ScarecrowRecordingAudioChannel, recordingID: String,
                             mix: ScarecrowRecordingMix? = nil, startingAt position: Double = 0,
                             verification: ScarecrowRecordingAssetVerification? = nil,
                             libraryRoot: URL? = nil) {
        playVerifiedChannelSetup(channel, recordingID: recordingID, mix: mix, libraryRoot: libraryRoot)
        guard let location = channel.locate(position) else {
            fail("Audio position is unavailable.")
            return
        }
        loadSegment(location.index, offset: location.offset, token: generation,
                    verification: verification)
    }
    private func playVerifiedChannelSetup(_ channel: ScarecrowRecordingAudioChannel, recordingID: String,
                                          mix: ScarecrowRecordingMix? = nil, libraryRoot: URL? = nil) {
        stop()
        let assetDirectory = channel.segments.first?.url.deletingLastPathComponent()
        let session: URL?
        let root: URL?
        if let libraryRoot {
            let candidate = libraryRoot.appendingPathComponent(recordingID, isDirectory: true).standardizedFileURL
            session = candidate
            root = libraryRoot.standardizedFileURL
        } else if assetDirectory?.lastPathComponent == ScarecrowSessionLayout.stateDirectoryName {
            session = assetDirectory?.deletingLastPathComponent()
            root = session?.deletingLastPathComponent()
        } else {
            session = assetDirectory
            root = assetDirectory?.deletingLastPathComponent()
        }
        if let session, let root {
            do { try admit(root: root, session: session) }
            catch { self.error = error.localizedDescription; return }
        }
        self.channel = channel; self.mix = mix; self.recordingID = recordingID; channelName = channel.name; duration = channel.duration
    }
    func playVerifiedMix(_ mix: ScarecrowRecordingMix, recordingID: String,
                         startingAt position: Double = 0,
                         verification: ScarecrowRecordingAssetVerification? = nil,
                         libraryRoot: URL? = nil) {
        playVerifiedChannel(mix.channel, recordingID: recordingID, mix: mix,
                           startingAt: position, verification: verification, libraryRoot: libraryRoot)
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
                    let url: URL
                    if range.file.hasPrefix(ScarecrowSessionLayout.supportAudioPrefix) {
                        let assetID = String(range.file.dropLast(".wav".count))
                        guard range.file.hasSuffix(".wav"),
                              let supportURL = try? ScarecrowSessionLayout.supportAudioURL(
                                for: session, assetID: assetID) else { return nil }
                        url = supportURL
                    } else {
                        url = session.appendingPathComponent(range.file) // layout-ok: quote audio file bound to the verified decision evidence
                    }
                    guard url.lastPathComponent == range.file,
                          ScarecrowMacRecordingAudioInventory.regular(url),
                          let attrs = try? FileManager.default.attributesOfItem(atPath: url.path),
                          let date = attrs[.modificationDate] as? Date,
                          (attrs[.size] as? NSNumber)?.int64Value == range.byteCount,
                          abs(date.timeIntervalSince1970 - range.modified) < 0.00001 else { return nil }
                    if let frames = range.assetFrames, let rate = range.sampleRate {
                        guard let audio = ScarecrowRecordingMixedAlignment.audioFrames(url),
                              audio.frames == frames, audio.rate == rate,
                              abs(Double(audio.frames) / Double(audio.rate) - range.duration) < 1 / Double(audio.rate) else {
                            return nil
                        }
                    } else if range.assetFrames != nil || range.sampleRate != nil || range.audioSHA256 != nil {
                        // New evidence is all-or-nothing. Legacy excerpts retain their existing
                        // size/date checks, while SHA/frame-bound quotes require WAV/FLAC metadata.
                        return nil
                    }
                    return .init(number: index + 1, url: url, duration: range.duration,
                                 byteCount: range.byteCount, modifiedAt: date,
                                 expectedSHA256: range.audioSHA256,
                                 expectedFrames: range.assetFrames,
                                 expectedSampleRate: range.sampleRate)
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
            playVerifiedExcerpts(channel, bounds: sample.ranges.map { ($0.start, $0.end) },
                                 recordingID: recordingID, libraryRoot: libraryRoot)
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
                              bounds: [(start: Double, end: Double)], recordingID: String,
                              libraryRoot: URL? = nil) {
        playVerifiedChannelSetup(channel, recordingID: recordingID, libraryRoot: libraryRoot)
        guard self.channel != nil, !bounds.isEmpty, bounds.count == channel.segments.count,
              zip(bounds, channel.segments).allSatisfy({ bound, segment in
                  bound.start.isFinite && bound.end.isFinite && bound.start >= 0
                      && bound.end > bound.start && bound.end <= (segment.duration ?? 0) + 0.0001
              }) else { stop(); error = "Quote audio range is unavailable."; return }
        excerptBounds = bounds
        loadSegment(0, offset: bounds[0].start, token: generation)
    }
    public var canSeek: Bool { duration != nil && error == nil && excerptBounds.isEmpty }
    public var isBoundedQuotePlayback: Bool { !excerptBounds.isEmpty }
    func reportUnavailable(_ message: String, recordingID: String? = nil) {
        stop()
        self.recordingID = recordingID
        error = message
    }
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
        else if player == nil && injectedCancel == nil, let location = channel?.locate(position) {
            let offset = excerptBounds.indices.contains(location.index)
                ? min(max(location.offset, excerptBounds[location.index].start), excerptBounds[location.index].end)
                : location.offset
            loadSegment(location.index, offset: offset, token: generation)
        }
        else { player?.play(); isPlaying = true }
    }
    public func seek(to target: Double, verification: ScarecrowRecordingAssetVerification? = nil) {
        guard let location = channel?.locate(target), canSeek else { return }
        loadSegment(location.index, offset: location.offset, token: generation,
                    verification: verification)
    }
    public func stop() {
        generation += 1
        loadTask?.cancel(); loadTask = nil
        verificationTask?.cancel(); verificationTask = nil
        verificationTimeoutTask?.cancel(); verificationTimeoutTask = nil
        isPreparing = false; excerptBounds = []; tearDownPlayer()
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
    private func loadSegment(_ index: Int, offset: Double, token: Int,
                             verification: ScarecrowRecordingAssetVerification? = nil) {
        guard token == generation, let channel, channel.segments.indices.contains(index) else { return }
        loadTask?.cancel()
        loadTask = nil
        verificationTask?.cancel(); verificationTask = nil
        verificationTimeoutTask?.cancel(); verificationTimeoutTask = nil
        tearDownPlayer()
        let itemToken = itemGeneration
        let segment = channel.segments[index]
        guard (try? readLease?.validate()) != nil, segment.isCurrent(), mix?.isCurrent() ?? true else {
            fail("Audio segment changed or is unavailable."); return
        }
        segmentIndex = index
        position = channel.globalPosition(index: index, localTime: offset) ?? offset
        let segmentVerifications: [ScarecrowRecordingAssetVerification]
        if let mix {
            guard let micSHA = mix.mic.expectedSHA256, let micFrames = mix.mic.expectedFrames,
                  let micRate = mix.mic.expectedSampleRate,
                  let systemSHA = mix.system.expectedSHA256, let systemFrames = mix.system.expectedFrames,
                  let systemRate = mix.system.expectedSampleRate else {
                fail("Mixed audio could not be verified."); return
            }
            segmentVerifications = [
                .init(url: mix.mic.url, audioSHA256: micSHA, assetFrames: micFrames,
                      sampleRate: micRate, byteCount: mix.mic.expectedByteCount ?? mix.mic.byteCount),
                .init(url: mix.system.url, audioSHA256: systemSHA, assetFrames: systemFrames,
                      sampleRate: systemRate, byteCount: mix.system.expectedByteCount ?? mix.system.byteCount)
            ]
        } else if let verification {
            segmentVerifications = [verification]
        } else if let digest = segment.expectedSHA256,
                  let frames = segment.expectedFrames,
                  let rate = segment.expectedSampleRate {
            segmentVerifications = [.init(url: segment.url, audioSHA256: digest,
                                          assetFrames: frames, sampleRate: rate,
                                          byteCount: segment.expectedByteCount ?? segment.byteCount)]
        } else {
            segmentVerifications = []
        }
        if !segmentVerifications.isEmpty {
            guard segmentVerifications.allSatisfy({
                Self.verificationURL($0.url, belongsTo: segment, mix: mix)
            }) else {
                fail("Audio position does not match this recording."); return
            }
            isPreparing = true
            isPlaying = false
            let assetVerifier = self.assetVerifier
            verificationTask = Task.detached(priority: .utility) {
                segmentVerifications.map { assetVerifier($0) }
            }
            guard let verificationTask else { fail("Audio verification could not start."); return }
            loadTask = Task { [weak self] in
                let measured = await verificationTask.value
                guard let self, token == generation, itemToken == itemGeneration,
                      !Task.isCancelled else { return }
                loadTask = nil
                self.verificationTask = nil
                verificationTimeoutTask?.cancel(); verificationTimeoutTask = nil
                isPreparing = false
                let verified = zip(segmentVerifications, measured).allSatisfy { expected, actual in
                    actual.0 == expected.audioSHA256
                        && actual.1?.frames == expected.assetFrames
                        && actual.1?.rate == expected.sampleRate
                        && ScarecrowMacRecordingAudioInventory.regular(expected.url)
                }
                guard measured.count == segmentVerifications.count, verified,
                      segment.isCurrent(), mix?.isCurrent() ?? true,
                      (try? readLease?.validate()) != nil else {
                    fail("Audio changed since this position was recorded.")
                    return
                }
                startSegment(segment, index: index, offset: offset, token: token,
                             itemToken: itemToken)
            }
            let timeoutNanoseconds = verificationTimeoutNanoseconds
            verificationTimeoutTask = Task { [weak self] in
                do { try await Task.sleep(nanoseconds: timeoutNanoseconds) }
                catch { return }
                guard let self, token == generation, itemToken == itemGeneration, isPreparing else { return }
                self.verificationTask?.cancel(); self.verificationTask = nil
                self.loadTask?.cancel(); self.loadTask = nil
                self.verificationTimeoutTask = nil
                isPreparing = false
                fail("Audio verification timed out. Try again.")
            }
            return
        }
        startSegment(segment, index: index, offset: offset, token: token,
                     itemToken: itemToken)
    }

    private func startSegment(_ segment: ScarecrowRecordingAudioSegment, index: Int,
                              offset: Double, token: Int, itemToken: Int) {
        guard token == generation, itemToken == itemGeneration,
              let channel, channel.segments.indices.contains(index) else { return }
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

    nonisolated private static func verificationURL(_ url: URL,
                                                     belongsTo segment: ScarecrowRecordingAudioSegment,
                                                     mix: ScarecrowRecordingMix?) -> Bool {
        let candidate = url.standardizedFileURL
        if let mix {
            return candidate == mix.mic.url.standardizedFileURL
                || candidate == mix.system.url.standardizedFileURL
        }
        return candidate == segment.url.standardizedFileURL
    }

    nonisolated private static func fileSHA256(_ verification: ScarecrowRecordingAssetVerification) -> String? {
        let url = verification.url
        let descriptor = Darwin.open(url.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC)
        guard descriptor >= 0 else { return nil }
        let handle = FileHandle(fileDescriptor: descriptor, closeOnDealloc: true)
        defer { try? handle.close() }
        var before = Darwin.stat()
        guard Darwin.fstat(descriptor, &before) == 0,
              (before.st_mode & S_IFMT) == S_IFREG, before.st_size >= 0,
              before.st_size <= 2 * 1024 * 1024 * 1024,
              verification.byteCount == nil || Int64(before.st_size) == verification.byteCount else { return nil }
        var openedPath = Darwin.stat()
        guard Darwin.lstat(url.path, &openedPath) == 0,
              ScarecrowMacRecordingAudioInventory.identity(openedPath)
                == ScarecrowMacRecordingAudioInventory.identity(before) else { return nil }
        if let expected = verification.modifiedNanoseconds,
           !ScarecrowMacRecordingAudioInventory.fileSizeAndModificationMatch(
                url, byteCount: Int64(before.st_size), modifiedNanoseconds: expected) { return nil }
        var hasher = SHA256()
        var remaining = Int64(before.st_size)
        do {
            while remaining > 0 {
                guard let data = try handle.read(upToCount: Int(min(1_048_576, remaining))), !data.isEmpty else { return nil }
                guard !Task.isCancelled else { return nil }
                hasher.update(data: data)
                remaining -= Int64(data.count)
            }
            guard (try handle.read(upToCount: 1) ?? Data()).isEmpty else { return nil }
        } catch {
            return nil
        }
        var after = Darwin.stat()
        var named = Darwin.stat()
        guard Darwin.fstat(descriptor, &after) == 0,
              Darwin.lstat(url.path, &named) == 0,
              ScarecrowMacRecordingAudioInventory.identity(before)
                == ScarecrowMacRecordingAudioInventory.identity(after),
              ScarecrowMacRecordingAudioInventory.identity(before)
                == ScarecrowMacRecordingAudioInventory.identity(named) else { return nil }
        return hasher.finalize().map { String(format: "%02x", $0) }.joined()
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
