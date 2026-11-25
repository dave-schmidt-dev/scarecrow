import AVFAudio
import CryptoKit
import Darwin
import Foundation

public struct ScarecrowRecordingAssetVerification: Equatable, Sendable {
    public let url: URL
    public let audioSHA256: String
    public let assetFrames: Int64
    public let sampleRate: Int
    public let byteCount: Int64?
    public let modifiedNanoseconds: Int64?

    public init(url: URL, audioSHA256: String, assetFrames: Int64, sampleRate: Int,
                byteCount: Int64? = nil, modifiedNanoseconds: Int64? = nil) {
        self.url = url
        self.audioSHA256 = audioSHA256
        self.assetFrames = assetFrames
        self.sampleRate = sampleRate
        self.byteCount = byteCount
        self.modifiedNanoseconds = modifiedNanoseconds
    }
}

public struct ScarecrowRecordingAudioSegment: Equatable, Sendable {
    public let number: Int
    public let url: URL
    public let duration: Double?
    public let byteCount: Int64
    public let modifiedAt: Date?
    public let expectedSHA256: String?
    public let expectedFrames: Int64?
    public let expectedSampleRate: Int?
    public let expectedByteCount: Int64?
    public let verifiedIdentity: [Int64]?
    public init(number: Int, url: URL, duration: Double?, byteCount: Int64 = 0, modifiedAt: Date? = nil,
                expectedSHA256: String? = nil, expectedFrames: Int64? = nil,
                expectedSampleRate: Int? = nil, expectedByteCount: Int64? = nil,
                verifiedIdentity: [Int64]? = nil) {
        self.number = number; self.url = url; self.duration = duration
        self.byteCount = byteCount; self.modifiedAt = modifiedAt; self.expectedSHA256 = expectedSHA256
        self.expectedFrames = expectedFrames; self.expectedSampleRate = expectedSampleRate
        self.expectedByteCount = expectedByteCount; self.verifiedIdentity = verifiedIdentity
    }
    public func isCurrent() -> Bool {
        if let verifiedIdentity {
            guard url.standardizedFileURL.path == url.resolvingSymlinksInPath().standardizedFileURL.path else {
                return false
            }
            var current = Darwin.stat()
            return Darwin.lstat(url.path, &current) == 0
                && (current.st_mode & S_IFMT) == S_IFREG
                && Int64(current.st_size) == byteCount
                && ScarecrowMacRecordingAudioInventory.identity(current) == verifiedIdentity
        }
        guard ScarecrowMacRecordingAudioInventory.regular(url),
              let attrs = try? FileManager.default.attributesOfItem(atPath: url.path),
              (attrs[.size] as? NSNumber)?.int64Value == byteCount,
              attrs[.modificationDate] as? Date == modifiedAt else { return false }
        return true
    }
}

public struct ScarecrowRecordingAudioChannel: Equatable, Sendable {
    public let name: String
    public let segments: [ScarecrowRecordingAudioSegment]
    public let unavailableReason: String?
    public static func displayName(for name: String) -> String {
        switch name {
        case "mic": "Mic"
        case "sys": "System Audio"
        case "imported": "Imported"
        case ScarecrowRecordingMixedAlignment.channelName: "Mixed"
        default: "Audio"
        }
    }
    public init(name: String, segments: [ScarecrowRecordingAudioSegment] = [], unavailableReason: String? = nil) {
        self.name = name; self.segments = segments; self.unavailableReason = unavailableReason
    }
    public var prefixDurations: [Double]? {
        guard unavailableReason == nil, !segments.isEmpty else { return nil }
        var result: [Double] = []; var sum = 0.0
        for segment in segments {
            guard let duration = segment.duration, duration.isFinite, duration > 0 else { return nil }
            result.append(sum); sum += duration
        }
        return result
    }
    public var duration: Double? {
        guard let prefixes = prefixDurations, let duration = segments.last?.duration else { return nil }
        return prefixes.last.map { $0 + duration }
    }
    public func locate(_ position: Double) -> (index: Int, offset: Double)? {
        guard position.isFinite, let prefixes = prefixDurations, let duration, position >= 0, position <= duration else { return nil }
        let index = prefixes.lastIndex(where: { $0 <= position }) ?? 0
        return (index, min(position - prefixes[index], segments[index].duration ?? 0))
    }
    public func globalPosition(index: Int, localTime: Double) -> Double? {
        guard let prefixes = prefixDurations, prefixes.indices.contains(index), localTime.isFinite else { return nil }
        return prefixes[index] + max(0, min(localTime, segments[index].duration ?? 0))
    }
}

/// Verified per-source channels; Mixed is offered separately, only for a qualified Mic/System pair.
public struct ScarecrowMacRecordingAudioInventory: Equatable, Sendable {
    public let channels: [ScarecrowRecordingAudioChannel]
    public let unavailableReason: String?
    /// Nil unless the recording has both a Mic and a System channel.
    public let mixed: ScarecrowRecordingMixedAvailability?
    public let blockedReason: String?
    public init(channels: [ScarecrowRecordingAudioChannel] = [], unavailableReason: String? = nil,
                mixed: ScarecrowRecordingMixedAvailability? = nil, blockedReason: String? = nil) {
        self.channels = channels; self.unavailableReason = unavailableReason; self.mixed = mixed
        self.blockedReason = blockedReason
    }
    static let maxVerifiedAudioBytes: Int64 = 2 * 1024 * 1024 * 1024
    static func regular(_ url: URL) -> Bool {
        guard let values = try? url.resourceValues(forKeys: [.isRegularFileKey, .isSymbolicLinkKey]) else { return false }
        return values.isRegularFile == true && values.isSymbolicLink != true
            && url.standardizedFileURL.path == url.resolvingSymlinksInPath().standardizedFileURL.path
    }
    static func directory(_ url: URL) -> Bool {
        guard let values = try? url.resourceValues(forKeys: [.isDirectoryKey, .isSymbolicLinkKey]) else { return false }
        return values.isDirectory == true && values.isSymbolicLink != true
            && url.standardizedFileURL.path == url.resolvingSymlinksInPath().standardizedFileURL.path
    }
    static func verification(for range: ScarecrowRecordingAudioSeekRange,
                             segment: ScarecrowRecordingAudioSegment) -> ScarecrowRecordingAssetVerification? {
        guard segment.url.lastPathComponent == range.file,
              segment.url.deletingPathExtension().lastPathComponent == range.audioAssetID,
              regular(segment.url), segment.byteCount == range.byteCount,
              fileSizeAndModificationMatch(segment.url, byteCount: range.byteCount,
                                           modifiedNanoseconds: range.modifiedNanoseconds) else { return nil }
        return .init(url: segment.url, audioSHA256: range.audioSHA256,
                     assetFrames: Int64(range.assetFrames), sampleRate: range.sampleRate,
                     byteCount: range.byteCount, modifiedNanoseconds: range.modifiedNanoseconds)
    }
    static func fileSizeAndModificationMatch(_ url: URL, byteCount: Int64,
                                             modifiedNanoseconds: Int64) -> Bool {
        var info = Darwin.stat()
        guard Darwin.lstat(url.path, &info) == 0,
              (info.st_mode & S_IFMT) == S_IFREG,
              Int64(info.st_size) == byteCount,
              info.st_mtimespec.tv_sec >= 0,
              info.st_mtimespec.tv_sec <= Int64.max / 1_000_000_000 else { return false }
        let seconds = Int64(info.st_mtimespec.tv_sec) * 1_000_000_000
        let (actual, overflow) = seconds.addingReportingOverflow(Int64(info.st_mtimespec.tv_nsec))
        return !overflow && actual == modifiedNanoseconds
    }
    static func identity(_ value: stat) -> [Int64] {
        [Int64(value.st_dev), Int64(value.st_ino), Int64(value.st_size),
         Int64(value.st_mtimespec.tv_sec), Int64(value.st_mtimespec.tv_nsec),
         Int64(value.st_ctimespec.tv_sec), Int64(value.st_ctimespec.tv_nsec)]
    }
    public static func scan(session: URL, libraryRoot: URL,
                            durationReader: @Sendable (URL) -> Double? = audioDuration,
                            frameReader: ScarecrowRecordingMixedAlignment.FrameReader = ScarecrowRecordingMixedAlignment.audioFrames) -> Self {
        scan(session: session, libraryRoot: libraryRoot, durationReader: durationReader,
             frameReader: frameReader, verifiedAudioImportReceipt: nil)
    }
    static func scan(session: URL, libraryRoot: URL,
                     durationReader: @Sendable (URL) -> Double?,
                     frameReader: ScarecrowRecordingMixedAlignment.FrameReader,
                     verifiedAudioImportReceipt: ScarecrowMacAudioImportReceipt?) -> Self {
        let root = libraryRoot.standardizedFileURL; let session = session.standardizedFileURL
        guard directory(root), directory(session), session.deletingLastPathComponent() == root else {
            return .init(unavailableReason: "Audio is outside this library.")
        }
        let entries: (root: [String], state: [String])
        let stateDirectory: URL
        do {
            entries = try ScarecrowSessionLayout.entryNames(in: session)
            stateDirectory = try ScarecrowSessionLayout.stateDirectory(for: session)
        } catch ScarecrowSessionLayout.LayoutError.inTransition {
            return .init(unavailableReason: "Recording audio is unavailable while its state folder is mid-migration.")
        } catch {
            return .init(unavailableReason: "Audio inventory is unavailable.")
        }
        // Capture audio is recording-root content; support audio and its temps
        // follow the state directory, so both listings feed the scans below.
        let files = entries.root.map { session.appendingPathComponent($0) } // layout-ok: root entry name from the layout listing
        let stateFiles = entries.state.map { stateDirectory.appendingPathComponent($0) }
        guard entries.root.count + entries.state.count <= 10_000 else { return .init(unavailableReason: "Audio inventory exceeds its safety limit.") }
        let names = Set(entries.root + entries.state)
        guard let supportTemps = typedSupportTempNames(files: files + stateFiles, session: session) else {
            return .init(unavailableReason: "Recording audio inventory is unavailable.")
        }
        guard names.isDisjoint(with: [".active", ".incomplete", ".resume", ".discarded"]),
              !names.contains(where: {
                  $0.hasSuffix(".incomplete") || $0.hasSuffix(".partial")
                      || ($0.hasSuffix(".tmp") && !supportTemps.contains($0))
              }) else {
            return .init(unavailableReason: "Recording audio is incomplete or still owned by processing.")
        }
        if names.contains("phone_import.json") || session.lastPathComponent.hasSuffix("_phone") {
            guard verifiedPhone(session: session, root: root) else { return .init(unavailableReason: "Phone audio receipt could not be verified.") }
            let url = session.appendingPathComponent("audio.wav")
            return .init(channels: [.init(name: "mic", segments: [segment(url, number: 1, durationReader: durationReader)])])
        }
        if names.contains("audio_import.json") {
            guard let receipt = verifiedAudioImportReceipt ?? ScarecrowMacAudioImportReceipt.loadAndVerify(session: session),
                  receipt.recordingID == session.lastPathComponent else {
                return .init(unavailableReason: "Imported audio receipt could not be verified.")
            }
            let url = session.appendingPathComponent("audio_sys.wav")
            guard let measured = frameReader(url), measured.frames == Int64(receipt.frames),
                  measured.rate == 16_000 else {
                return .init(unavailableReason: "Imported audio timing could not be verified.")
            }
            let imported = segment(url, number: 1, durationReader: durationReader,
                                   expectedSHA256: receipt.audioSHA256,
                                   expectedFrames: Int64(receipt.frames), expectedSampleRate: measured.rate,
                                   expectedByteCount: Int64(receipt.audioBytes))
            return .init(channels: [.init(name: "imported", segments: [imported])])
        }
        guard !names.contains("iphone_events.jsonl"), regular(session.appendingPathComponent("transcript.jsonl")) else { return .init(unavailableReason: "Recording source is unavailable.") }
        guard let compactionURL = try? ScarecrowSessionLayout.url(.audioCompaction, in: session),
              !ScarecrowRecordingAudioTrust.pathExists(compactionURL)
                || ScarecrowRecordingAudioTrust.compactionRecord(compactionURL) != nil else {
            let reason = "Audio verification record could not be read."
            return .init(
                channels: ["mic", "sys"].map { .init(name: $0, unavailableReason: reason) },
                unavailableReason: reason, blockedReason: reason)
        }
        let compaction = ScarecrowRecordingAudioTrust.pathExists(compactionURL)
            ? ScarecrowRecordingAudioTrust.compactionRecord(compactionURL) : nil
        guard let archiveURL = try? ScarecrowSessionLayout.url(.archiveSpans, in: session) else {
            return .init(unavailableReason: "Audio verification record could not be read.")
        }
        let archivePresent = ScarecrowRecordingAudioTrust.pathExists(archiveURL)
        let archive = archivePresent
            ? ScarecrowRecordingAudioTrust.archiveDigests(archiveURL, recordingID: session.lastPathComponent) : [:]
        guard let archive else {
            let reason = "Audio verification record could not be read."
            return .init(
                channels: ["mic", "sys"].map { .init(name: $0, unavailableReason: reason) },
                unavailableReason: reason, blockedReason: reason)
        }
        var channels: [ScarecrowRecordingAudioChannel] = []
        var blockedReason: String?
        for channel in ["mic", "sys"] {
            let base = channel == "mic" ? "audio" : "audio_sys"
            let expression = try! NSRegularExpression(pattern: "^" + base + "(?:_seg([1-9][0-9]*))?\\.(wav|flac)$")
            var buckets: [Int: [URL]] = [:]
            var invalid = false
            for file in files {
                let name = file.lastPathComponent
                guard let match = expression.firstMatch(in: name, range: NSRange(name.startIndex..., in: name)) else { continue }
                let number: Int
                if let range = Range(match.range(at: 1), in: name) {
                    guard let parsed = Int(name[range]), parsed > 0 else { invalid = true; continue }; number = parsed
                } else { number = 1 }
                buckets[number, default: []].append(file)
                if !regular(file) { invalid = true }
            }
            guard !buckets.isEmpty else { continue }
            let keys = buckets.keys.sorted()
            if invalid || keys != Array(1...keys.count) || buckets.values.contains(where: { group in
                group.count > 2 || Set(group.map(\.pathExtension)).count != group.count
            }) {
                channels.append(.init(name: channel, unavailableReason: "Audio segments are missing, duplicated or unsafe.")); continue
            }
            var segments: [ScarecrowRecordingAudioSegment] = []
            var channelError: String?
            for number in keys {
                let candidates = buckets[number]!
                let assetID = candidates[0].deletingPathExtension().lastPathComponent
                let rawEntry = compaction?.assets[assetID]
                let entry = ScarecrowRecordingAudioTrust.compactionEntry(rawEntry)
                if rawEntry != nil && entry == nil {
                    channelError = "Audio source could not be verified."
                    break
                }
                let savedBlock = compaction?.blocked[assetID]
                if let savedBlock { blockedReason = savedBlock }
                func expectedDigest(for url: URL) -> ScarecrowRecordingTrustedDigest? {
                    let expected: ScarecrowRecordingTrustedDigest?
                    if url.pathExtension == "flac" {
                        expected = entry?.flac ?? archive[assetID]
                    } else {
                        expected = entry?.original ?? archive[assetID]
                    }
                    return expected
                }
                if candidates.count > 1 || savedBlock != nil {
                    let matching: [(URL, ScarecrowRecordingTrustedDigest, [Int64])] = candidates.compactMap { url in
                        guard let expected = expectedDigest(for: url),
                              let measured = frameReader(url),
                              measured.frames == expected.frames, measured.rate == expected.sampleRate,
                              let proof = ScarecrowRecordingAudioTrust.verifiedDigest(
                                url, expectedBytes: expected.byteCount
                              ), proof.sha256 == expected.sha256 else { return nil }
                        return (url, expected, proof.identity)
                    }
                    guard !matching.isEmpty else {
                        channelError = "Audio source could not be verified."
                        break
                    }
                    let chosen = matching.first(where: { $0.0.pathExtension == "flac" }) ?? matching[0]
                    segments.append(segment(
                        chosen.0, number: number, durationReader: durationReader,
                        expectedSHA256: chosen.1.sha256, expectedFrames: chosen.1.frames,
                        expectedSampleRate: chosen.1.sampleRate, expectedByteCount: chosen.1.byteCount,
                        verifiedIdentity: chosen.2))
                } else {
                    let chosen = candidates[0]
                    let expected = expectedDigest(for: chosen)
                    if let expected {
                        let currentByteCount = ((try? FileManager.default.attributesOfItem(atPath: chosen.path))?[.size]
                            as? NSNumber)?.int64Value
                        guard currentByteCount == expected.byteCount else {
                            channelError = "Audio source could not be verified."
                            break
                        }
                    }
                    segments.append(segment(
                        chosen, number: number, durationReader: durationReader,
                        expectedSHA256: expected?.sha256, expectedFrames: expected?.frames,
                        expectedSampleRate: expected?.sampleRate, expectedByteCount: expected?.byteCount))
                }
            }
            if let channelError {
                channels.append(.init(name: channel, unavailableReason: channelError))
            } else {
                channels.append(.init(name: channel, segments: segments))
            }
        }
        let mixed = ScarecrowRecordingMixedAlignment.availability(
            session: session, mic: channels.first { $0.name == "mic" }, system: channels.first { $0.name == "sys" },
            frameReader: frameReader)
        return .init(channels: channels, unavailableReason: channels.isEmpty ? "No verified playable audio." : nil,
                     mixed: mixed, blockedReason: blockedReason)
    }
    private static func segment(_ url: URL, number: Int, durationReader: (URL) -> Double?,
                                expectedSHA256: String? = nil, expectedFrames: Int64? = nil,
                                expectedSampleRate: Int? = nil, expectedByteCount: Int64? = nil,
                                verifiedIdentity: [Int64]? = nil) -> ScarecrowRecordingAudioSegment {
        let attrs = try? FileManager.default.attributesOfItem(atPath: url.path)
        let duration = durationReader(url)
        return .init(number: number, url: url, duration: duration.flatMap { $0.isFinite && $0 > 0 ? $0 : nil },
                     byteCount: (attrs?[.size] as? NSNumber)?.int64Value ?? -1,
                     modifiedAt: attrs?[.modificationDate] as? Date,
                     expectedSHA256: expectedSHA256, expectedFrames: expectedFrames,
                     expectedSampleRate: expectedSampleRate, expectedByteCount: expectedByteCount,
                     verifiedIdentity: verifiedIdentity)
    }
    private static func typedSupportTempNames(files: [URL], session: URL) -> Set<String>? {
        let expression = try! NSRegularExpression(
            pattern: "^(aec_near_input(?:_seg([2-9]|[1-9][0-9]+))?)(?:\\.(?:wav|flac)|\\.provenance\\.jsonl)$")
        let tempExpression = try! NSRegularExpression(
            pattern: "^\\.(aec_near_input(?:_seg([2-9]|[1-9][0-9]+))?)\\.(wav|provenance\\.jsonl)\\.([0-9a-f]{32})\\.tmp$")
        var fileIDs: [String: [URL]] = [:]
        var tempIDs: [String: [(url: URL, kind: String, nonce: String)]] = [:]
        for file in files {
            let name = file.lastPathComponent
            if let match = expression.firstMatch(
                in: name, range: NSRange(name.startIndex..., in: name)),
               let idRange = Range(match.range(at: 1), in: name) {
                fileIDs[String(name[idRange]), default: []].append(file)
            } else if let match = tempExpression.firstMatch(
                in: name, range: NSRange(name.startIndex..., in: name)),
                      let idRange = Range(match.range(at: 1), in: name),
                      let kindRange = Range(match.range(at: 3), in: name),
                      let nonceRange = Range(match.range(at: 4), in: name) {
                let rawKind = String(name[kindRange])
                tempIDs[String(name[idRange]), default: []].append(
                    (file, rawKind == "wav" ? "audio" : "provenance", String(name[nonceRange])))
            }
        }
        guard let registryURL = try? ScarecrowSessionLayout.url(.archiveSpans, in: session) else { return nil }
        guard FileManager.default.fileExists(atPath: registryURL.path) else {
            return fileIDs.isEmpty && tempIDs.isEmpty ? [] : nil
        }
        guard let registry = json(registryURL, limit: 1_048_576),
              registry["schema_version"] as? Int == 1,
              let recordingID = registry["recording_id"] as? String,
              let assets = registry["assets"] as? [[String: Any]] else { return nil }
        let supportRows = assets.filter { $0["asset_role"] as? String == "aec_near_support" }
        guard !supportRows.isEmpty || (fileIDs.isEmpty && tempIDs.isEmpty) else { return nil }
        let allRowsByID = Dictionary(grouping: assets) {
            $0["audio_asset_id"] as? String ?? ""
        }
        let rowsByID = Dictionary(grouping: supportRows) {
            $0["audio_asset_id"] as? String ?? ""
        }
        var allowedTemps = Set<String>()
        for row in supportRows {
            guard let id = row["audio_asset_id"] as? String,
                  id == "aec_near_input" || id.range(
                    of: #"^aec_near_input_seg([2-9]|[1-9][0-9]+)$"#,
                    options: .regularExpression) != nil,
                  rowsByID[id]?.count == 1,
                  allRowsByID[id]?.count == 1,
                  row["source"] as? String == "mic",
                  let segment = row["segment_id"] as? String,
                  segment == (id == "aec_near_input" ? "1" : String(id.dropFirst("aec_near_input_seg".count))),
                  row["sample_rate"] as? Int == 16_000,
                  row["channel_layout"] as? [String] == ["ch0"],
                  let writtenFrames = row["written_frames"] as? Int, writtenFrames >= 0,
                  let status = row["terminal_status"] as? String,
                  let contexts = row["contexts"] as? [[String: Any]], !contexts.isEmpty,
                  contexts.allSatisfy({ context in
                      context["recording_id"] as? String == recordingID
                          && context["source"] as? String == "mic"
                          && context["segment_id"] as? String == segment
                          && context["audio_asset_id"] as? String == id
                          && context["sample_rate"] as? Int == 16_000
                          && context["channel_layout"] as? [String] == ["ch0"]
                          && (context["capture_generation"] as? Int ?? -1) >= 0
                          && (context["clock_epoch_id"] as? String)?.isEmpty == false
                          && (context["config_digest"] as? String)?.range(
                              of: #"^[0-9a-f]{64}$"#, options: .regularExpression) != nil
                          && context["routing_revision"] as? NSNull != nil
                          && context["aec_revision"] as? String == "webrtc-aec3-near-input-v1"
                  }),
                  let unknown = row["unknown_reason"],
                  let digestValue = row["provenance_sha256"],
                  row["provenance_file"] as? String == id + ".provenance.jsonl" else { return nil }
            let matchedFiles = fileIDs[id] ?? []
            let matchedTemps = tempIDs[id] ?? []
            let finalKinds = matchedFiles.map { $0.pathExtension == "jsonl" ? "provenance" : "audio" }
            let tempKinds = matchedTemps.map { $0.kind }
            guard matchedFiles.count <= 2, matchedFiles.allSatisfy(regular),
                  Set(finalKinds).count == finalKinds.count,
                  matchedTemps.count <= 2, matchedTemps.allSatisfy({ regular($0.url) }),
                  Set(tempKinds).count == matchedTemps.count,
                  Set(finalKinds).isDisjoint(with: tempKinds),
                  Set(matchedTemps.map { $0.nonce }).count <= 1 else { return nil }
            if status == "complete" {
                guard unknown is NSNull, matchedTemps.isEmpty, matchedFiles.count == 2,
                      matchedFiles.contains(where: { ["wav", "flac"].contains($0.pathExtension) }),
                      matchedFiles.contains(where: { $0.lastPathComponent == id + ".provenance.jsonl" }),
                      let expected = digestValue as? String,
                      expected.range(of: #"^[0-9a-f]{64}$"#, options: .regularExpression) != nil,
                      let provenanceURL = try? ScarecrowSessionLayout.supportProvenanceURL(for: session, assetID: id),
                      supportDigest(provenanceURL) == expected else { return nil }
            } else if status == "writing" || status == "incomplete" {
                guard !(unknown is NSNull), (unknown as? String)?.isEmpty == false,
                      digestValue is NSNull else { return nil }
                for temp in matchedTemps { allowedTemps.insert(temp.url.lastPathComponent) }
            } else {
                return nil
            }
        }
        let observedIDs = Array(fileIDs.keys) + Array(tempIDs.keys)
        guard observedIDs.allSatisfy({ rowsByID[$0]?.count == 1 }) else { return nil }
        return allowedTemps
    }
    private static func supportDigest(_ url: URL) -> String? {
        let descriptor = Darwin.open(url.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC)
        guard descriptor >= 0 else { return nil }
        let handle = FileHandle(fileDescriptor: descriptor, closeOnDealloc: true)
        defer { try? handle.close() }
        var before = stat()
        guard Darwin.fstat(descriptor, &before) == 0,
              (before.st_mode & S_IFMT) == S_IFREG,
              before.st_size > 0, before.st_size <= 128 * 1024 * 1024 else { return nil }
        var hasher = SHA256()
        var remaining = Int64(before.st_size)
        do {
            while remaining > 0 {
                guard let data = try handle.read(upToCount: Int(min(1_048_576, remaining))),
                      !data.isEmpty else { return nil }
                hasher.update(data: data)
                remaining -= Int64(data.count)
            }
            guard (try handle.read(upToCount: 1) ?? Data()).isEmpty else { return nil }
            var after = stat()
            guard Darwin.fstat(descriptor, &after) == 0,
                  before.st_dev == after.st_dev, before.st_ino == after.st_ino,
                  before.st_size == after.st_size,
                  before.st_mtimespec.tv_sec == after.st_mtimespec.tv_sec,
                  before.st_mtimespec.tv_nsec == after.st_mtimespec.tv_nsec,
                  before.st_ctimespec.tv_sec == after.st_ctimespec.tv_sec,
                  before.st_ctimespec.tv_nsec == after.st_ctimespec.tv_nsec else { return nil }
        } catch { return nil }
        return hasher.finalize().map { String(format: "%02x", $0) }.joined()
    }
    public static func audioDuration(_ url: URL) -> Double? {
        guard let file = try? AVAudioFile(forReading: url), file.processingFormat.sampleRate > 0 else { return nil }
        return Double(file.length) / file.processingFormat.sampleRate
    }
    static func json(_ url: URL, limit: Int = 4 * 1024 * 1024) -> [String: Any]? {
        ScarecrowRecordingAudioTrust.json(url, limit: limit)
    }
    private static func hash(_ url: URL, bytes: Int64, digest: String) -> Bool {
        guard bytes >= 0, bytes <= maxVerifiedAudioBytes,
              let result = ScarecrowRecordingAudioTrust.verifiedDigest(url, expectedBytes: bytes) else { return false }
        return result.sha256 == digest
    }
    private static func verifiedPhone(session: URL, root: URL) -> Bool {
        guard let receipt = json(session.appendingPathComponent("phone_import.json"), limit: 256 * 1024),
              recordingWireInteger(receipt["v"]) == 1, receipt["status"] as? String == "imported",
              let id = receipt["session_id"] as? String, let index = json(root.appendingPathComponent(".native-import-index.json")),
              let item = index[id] as? [String: Any], item["directory"] as? String == session.lastPathComponent,
              let manifest = receipt["manifest_digest"] as? String, !manifest.isEmpty, item["manifest_digest"] as? String == manifest,
              let count = recordingWireInteger(receipt["audio_byte_count"]), let digest = receipt["audio_sha256"] as? String,
              recordingWireInteger(item["audio_bytes"]) == count, item["audio_sha256"] as? String == digest,
              hash(session.appendingPathComponent("audio.wav"), bytes: Int64(count), digest: digest),
              regular(session.appendingPathComponent("transcript.jsonl")) else { return false }
        if let count = recordingWireInteger(receipt["events_byte_count"]), let digest = receipt["events_sha256"] as? String {
            return recordingWireInteger(item["events_bytes"]) == count && item["events_sha256"] as? String == digest
                && hash(session.appendingPathComponent("iphone_events.jsonl"), bytes: Int64(count), digest: digest)
        }
        return hash(session.appendingPathComponent("iphone_events.jsonl"), bytes: 0,
                    digest: SHA256.hash(data: Data()).map { String(format: "%02x", $0) }.joined())
    }
}
