import AVFAudio
import CryptoKit
import Foundation

public struct ScarecrowRecordingAudioSegment: Equatable, Sendable {
    public let number: Int
    public let url: URL
    public let duration: Double?
    public let byteCount: Int64
    public let modifiedAt: Date?
    public init(number: Int, url: URL, duration: Double?, byteCount: Int64 = 0, modifiedAt: Date? = nil) {
        self.number = number; self.url = url; self.duration = duration
        self.byteCount = byteCount; self.modifiedAt = modifiedAt
    }
    public func isCurrent() -> Bool {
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
    public init(channels: [ScarecrowRecordingAudioChannel] = [], unavailableReason: String? = nil,
                mixed: ScarecrowRecordingMixedAvailability? = nil) {
        self.channels = channels; self.unavailableReason = unavailableReason; self.mixed = mixed
    }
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
    public static func scan(session: URL, libraryRoot: URL,
                            durationReader: @Sendable (URL) -> Double? = audioDuration,
                            frameReader: ScarecrowRecordingMixedAlignment.FrameReader = ScarecrowRecordingMixedAlignment.audioFrames) -> Self {
        let root = libraryRoot.standardizedFileURL; let session = session.standardizedFileURL
        guard directory(root), directory(session), session.deletingLastPathComponent() == root else {
            return .init(unavailableReason: "Audio is outside this library.")
        }
        guard let files = try? FileManager.default.contentsOfDirectory(at: session, includingPropertiesForKeys: nil) else {
            return .init(unavailableReason: "Audio inventory is unavailable.")
        }
        guard files.count <= 10_000 else { return .init(unavailableReason: "Audio inventory exceeds its safety limit.") }
        let names = Set(files.map(\.lastPathComponent))
        guard names.isDisjoint(with: [".active", ".incomplete", ".resume", ".discarded"]),
              !names.contains(where: { $0.hasSuffix(".incomplete") || $0.hasSuffix(".partial") || $0.hasSuffix(".tmp") }) else {
            return .init(unavailableReason: "Recording audio is incomplete or still owned by processing.")
        }
        if names.contains("phone_import.json") || session.lastPathComponent.hasSuffix("_phone") {
            guard verifiedPhone(session: session, root: root) else { return .init(unavailableReason: "Phone audio receipt could not be verified.") }
            let url = session.appendingPathComponent("audio.wav")
            return .init(channels: [.init(name: "mic", segments: [segment(url, number: 1, durationReader: durationReader)])])
        }
        guard !names.contains("iphone_events.jsonl"), regular(session.appendingPathComponent("transcript.jsonl")) else { return .init(unavailableReason: "Recording source is unavailable.") }
        var channels: [ScarecrowRecordingAudioChannel] = []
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
            if invalid || keys != Array(1...keys.count) || buckets.values.contains(where: { $0.count != 1 }) {
                channels.append(.init(name: channel, unavailableReason: "Audio segments are missing, duplicated or unsafe.")); continue
            }
            channels.append(.init(name: channel, segments: keys.map { segment(buckets[$0]![0], number: $0, durationReader: durationReader) }))
        }
        let mixed = ScarecrowRecordingMixedAlignment.availability(
            session: session, mic: channels.first { $0.name == "mic" }, system: channels.first { $0.name == "sys" },
            frameReader: frameReader)
        return .init(channels: channels, unavailableReason: channels.isEmpty ? "No verified playable audio." : nil, mixed: mixed)
    }
    private static func segment(_ url: URL, number: Int, durationReader: (URL) -> Double?) -> ScarecrowRecordingAudioSegment {
        let attrs = try? FileManager.default.attributesOfItem(atPath: url.path)
        let duration = durationReader(url)
        return .init(number: number, url: url, duration: duration.flatMap { $0.isFinite && $0 > 0 ? $0 : nil },
                     byteCount: (attrs?[.size] as? NSNumber)?.int64Value ?? -1, modifiedAt: attrs?[.modificationDate] as? Date)
    }
    public static func audioDuration(_ url: URL) -> Double? {
        guard let file = try? AVAudioFile(forReading: url), file.processingFormat.sampleRate > 0 else { return nil }
        return Double(file.length) / file.processingFormat.sampleRate
    }
    static func json(_ url: URL, limit: Int = 4 * 1024 * 1024) -> [String: Any]? {
        guard regular(url), let size = try? url.resourceValues(forKeys: [.fileSizeKey]).fileSize, size <= limit,
              let data = try? Data(contentsOf: url), data.count <= limit else { return nil }
        return (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
    }
    private static func hash(_ url: URL, bytes: Int64, digest: String) -> Bool {
        guard regular(url), bytes >= 0, bytes <= 2 * 1024 * 1024 * 1024,
              let handle = try? FileHandle(forReadingFrom: url) else { return false }
        defer { try? handle.close() }
        var hasher = SHA256(); var size: Int64 = 0
        do {
            while let data = try handle.read(upToCount: 1024 * 1024), !data.isEmpty {
                size += Int64(data.count); guard size <= bytes else { return false }; hasher.update(data: data)
            }
        } catch { return false }
        return size == bytes && hasher.finalize().map { String(format: "%02x", $0) }.joined() == digest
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
