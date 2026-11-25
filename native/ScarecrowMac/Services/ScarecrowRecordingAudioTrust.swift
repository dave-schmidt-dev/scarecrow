import CryptoKit
import Darwin
import Foundation

struct ScarecrowRecordingTrustedDigest {
    let sha256: String
    let byteCount: Int64
    let frames: Int64
    let sampleRate: Int
}

struct ScarecrowRecordingCompactionEntry {
    let original: ScarecrowRecordingTrustedDigest
    let flac: ScarecrowRecordingTrustedDigest
}

/// Bounded, descriptor-pinned reads and strict parsing for saved audio proofs.
enum ScarecrowRecordingAudioTrust {
    private static func sameSnapshot(_ lhs: stat, _ rhs: stat) -> Bool {
        (lhs.st_mode & S_IFMT) == S_IFREG && (rhs.st_mode & S_IFMT) == S_IFREG
            && lhs.st_dev == rhs.st_dev && lhs.st_ino == rhs.st_ino
            && lhs.st_size == rhs.st_size
            && lhs.st_mtimespec.tv_sec == rhs.st_mtimespec.tv_sec
            && lhs.st_mtimespec.tv_nsec == rhs.st_mtimespec.tv_nsec
            && lhs.st_ctimespec.tv_sec == rhs.st_ctimespec.tv_sec
            && lhs.st_ctimespec.tv_nsec == rhs.st_ctimespec.tv_nsec
    }

    private static func pinnedDescriptor(_ url: URL, maximumBytes: Int64) -> (Int32, stat)? {
        let descriptor = Darwin.open(url.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC)
        guard descriptor >= 0 else { return nil }
        var before = stat()
        var named = stat()
        guard Darwin.fstat(descriptor, &before) == 0,
              before.st_size >= 0, before.st_size <= maximumBytes,
              Darwin.lstat(url.path, &named) == 0, sameSnapshot(before, named) else {
            Darwin.close(descriptor)
            return nil
        }
        return (descriptor, before)
    }

    static func boundedData(_ url: URL, limit: Int) -> Data? {
        guard limit >= 0, limit < Int.max,
              let (descriptor, before) = pinnedDescriptor(url, maximumBytes: Int64(limit)) else { return nil }
        let handle = FileHandle(fileDescriptor: descriptor, closeOnDealloc: true)
        defer { try? handle.close() }
        var data = Data()
        do {
            while let chunk = try handle.read(upToCount: min(1_048_576, limit + 1 - data.count)), !chunk.isEmpty {
                guard data.count + chunk.count <= limit else { return nil }
                data.append(chunk)
            }
            var after = stat()
            var named = stat()
            guard data.count == before.st_size,
                  Darwin.fstat(descriptor, &after) == 0,
                  Darwin.lstat(url.path, &named) == 0,
                  sameSnapshot(before, after), sameSnapshot(before, named) else { return nil }
        } catch { return nil }
        return data
    }

    static func verifiedDigest(
        _ url: URL, expectedBytes: Int64? = nil
    ) -> (sha256: String, bytes: Int64, identity: [Int64])? {
        guard let (descriptor, before) = pinnedDescriptor(
            url, maximumBytes: ScarecrowMacRecordingAudioInventory.maxVerifiedAudioBytes
        ) else { return nil }
        guard expectedBytes == nil || expectedBytes == Int64(before.st_size) else {
            Darwin.close(descriptor)
            return nil
        }
        let handle = FileHandle(fileDescriptor: descriptor, closeOnDealloc: true)
        defer { try? handle.close() }
        var hasher = SHA256()
        var remaining = Int64(before.st_size)
        do {
            while remaining > 0 {
                guard let data = try handle.read(upToCount: Int(min(1_048_576, remaining))), !data.isEmpty else { return nil }
                hasher.update(data: data)
                remaining -= Int64(data.count)
            }
            guard (try handle.read(upToCount: 1) ?? Data()).isEmpty else { return nil }
        } catch { return nil }
        var after = stat()
        var named = stat()
        guard Darwin.fstat(descriptor, &after) == 0,
              Darwin.lstat(url.path, &named) == 0,
              sameSnapshot(before, after), sameSnapshot(before, named) else { return nil }
        return (hasher.finalize().map { String(format: "%02x", $0) }.joined(),
                Int64(before.st_size), ScarecrowMacRecordingAudioInventory.identity(before))
    }

    static func digestString(_ value: Any?) -> String? {
        guard let digest = value as? String,
              digest.range(of: #"^[0-9a-f]{64}$"#, options: .regularExpression) != nil else { return nil }
        return digest
    }

    static func pathExists(_ url: URL) -> Bool {
        var info = stat()
        return Darwin.lstat(url.path, &info) == 0
    }

    static func compactionRecord(_ url: URL) -> (assets: [String: Any], blocked: [String: String])? {
        guard let record = json(url, limit: 1_048_576),
              Set(record.keys) == ["schema", "assets", "blocked"],
              record["schema"] as? String == "scarecrow.audio_compaction.v1",
              let assets = record["assets"] as? [String: Any],
              let rawBlocked = record["blocked"] as? [String: Any] else { return nil }
        var blocked: [String: String] = [:]
        for (asset, reasonValue) in rawBlocked {
            guard let reason = reasonValue as? String, !reason.isEmpty else { return nil }
            blocked[asset] = reason
        }
        return (assets, blocked)
    }

    static func compactionEntry(_ value: Any?) -> ScarecrowRecordingCompactionEntry? {
        guard let entry = value as? [String: Any],
              Set(entry.keys) == ["original", "pcm_sha256", "frames", "sample_rate", "channels", "subtype", "flac"],
              let original = entry["original"] as? [String: Any], Set(original.keys) == ["sha256", "descriptor", "byte_count"],
              let flac = entry["flac"] as? [String: Any], Set(flac.keys) == ["sha256", "byte_count"],
              digestString(entry["pcm_sha256"]) != nil,
              let frames = recordingWireInteger(entry["frames"]), frames > 0,
              let rate = recordingWireInteger(entry["sample_rate"]), rate > 0,
              let channels = recordingWireInteger(entry["channels"]), channels > 0,
              ["PCM_16", "PCM_24"].contains(entry["subtype"] as? String ?? ""),
              let descriptor = original["descriptor"] as? [Any], descriptor.count == 5,
              descriptor.allSatisfy({ recordingWireInteger($0) != nil }),
              let originalBytes = recordingWireInteger(original["byte_count"]), originalBytes > 0,
              let flacBytes = recordingWireInteger(flac["byte_count"]), flacBytes > 0,
              recordingWireInteger(descriptor[2]) == originalBytes,
              let originalSHA = digestString(original["sha256"]),
              let flacSHA = digestString(flac["sha256"]) else { return nil }
        return .init(
            original: .init(sha256: originalSHA, byteCount: Int64(originalBytes), frames: Int64(frames), sampleRate: rate),
            flac: .init(sha256: flacSHA, byteCount: Int64(flacBytes), frames: Int64(frames), sampleRate: rate))
    }

    static func archiveDigests(_ url: URL, recordingID: String) -> [String: ScarecrowRecordingTrustedDigest]? {
        guard let registry = json(url, limit: 1_048_576),
              Set(registry.keys) == ["schema_version", "recording_id", "assets"],
              recordingWireInteger(registry["schema_version"]) == 1,
              registry["recording_id"] as? String == recordingID,
              let assets = registry["assets"] as? [[String: Any]], assets.count <= 512 else { return nil }
        var result: [String: ScarecrowRecordingTrustedDigest] = [:]
        var seen = Set<String>()
        for asset in assets {
            guard let id = asset["audio_asset_id"] as? String, !id.isEmpty, seen.insert(id).inserted else { return nil }
            guard let digestValue = asset["audio_sha256"], !(digestValue is NSNull) else { continue }
            let support = isSupportAssetID(id)
            if support || asset["asset_role"] != nil {
                guard support, asset["asset_role"] as? String == "aec_near_support" else { return nil }
                continue
            }
            let idMatch = try! NSRegularExpression(
                pattern: #"\A(audio(?:_sys)?)(?:_seg([2-9]|[1-9][0-9]+))?\z"#)
                .firstMatch(in: id, range: NSRange(id.startIndex..., in: id))
            guard let idMatch, let stemRange = Range(idMatch.range(at: 1), in: id) else { return nil }
            let expectedSource = String(id[stemRange]).contains("_sys") ? "sys" : "mic"
            let expectedSegment = Range(idMatch.range(at: 2), in: id).map { String(id[$0]) } ?? "1"
            let rawKeys: Set<String> = ["audio_asset_id", "source", "segment_id", "sample_rate", "channel_layout",
                                        "written_frames", "terminal_status", "unknown_reason", "contexts",
                                        "audio_sha256", "audio_identity"]
            guard Set(asset.keys) == rawKeys,
                  let source = asset["source"] as? String, source == expectedSource,
                  let segmentID = asset["segment_id"] as? String, segmentID == expectedSegment,
                  let rate = recordingWireInteger(asset["sample_rate"]), rate > 0,
                  let frames = recordingWireInteger(asset["written_frames"]), frames > 0,
                  asset["terminal_status"] as? String == "complete",
                  asset["unknown_reason"] is NSNull,
                  let layout = asset["channel_layout"] as? [String], !layout.isEmpty,
                  let contexts = asset["contexts"] as? [[String: Any]], !contexts.isEmpty,
                  contexts.allSatisfy({
                      $0["recording_id"] as? String == recordingID
                          && $0["source"] as? String == source
                          && $0["segment_id"] as? String == segmentID
                          && $0["audio_asset_id"] as? String == id
                  }),
                  let identityValue = asset["audio_identity"] as? [Any], identityValue.count == 5,
                  identityValue.allSatisfy({ recordingWireInteger($0) != nil }),
                  let device = recordingWireInteger(identityValue[0]), device >= 0,
                  let inode = recordingWireInteger(identityValue[1]), inode >= 0,
                  let bytes = recordingWireInteger(identityValue[2]), bytes > 0,
                  let digest = digestString(digestValue) else { return nil }
            result[id] = .init(sha256: digest, byteCount: Int64(bytes), frames: Int64(frames), sampleRate: rate)
        }
        return result
    }

    static func isSupportAssetID(_ id: String) -> Bool {
        id.range(
            of: #"\Aaec_near_input(?:_seg(?:[2-9]|[1-9][0-9]+))?\z"#,
            options: .regularExpression) != nil
    }

    static func json(_ url: URL, limit: Int) -> [String: Any]? {
        guard let data = boundedData(url, limit: limit) else { return nil }
        return (try? JSONSerialization.jsonObject(with: data)) as? [String: Any]
    }
}
