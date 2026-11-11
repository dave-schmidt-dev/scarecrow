import CoreFoundation
import Darwin
import Foundation

/// The bounded audio and metadata checks shared by recorded-session catalog admission.
enum ScarecrowMacRecoveryCaptureEvidence {
    struct WAVLayout: Equatable {
        let segmentCount: Int
        let systemAudioEnabled: Bool
    }

    /// The durable WAV layout of the capture audio, or nil when it cannot be
    /// proven — including for a recording whose state directory is mid-migration.
    static func durableWAVLayout(in directory: URL) -> WAVLayout? {
        let entries: (root: [String], state: [String])
        do {
            entries = try ScarecrowSessionLayout.entryNames(in: directory)
        } catch {
            return nil
        }
        for name in entries.root + entries.state {
            if hasUnrepresentableSegmentNumber(in: name, stem: "audio")
                || hasUnrepresentableSegmentNumber(in: name, stem: "audio_sys") {
                return nil
            }
        }
        var microphone: [Int: URL] = [:]
        var system: [Int: URL] = [:]
        // Capture audio is recording-root content under either layout.
        for name in entries.root {
            let url = directory.appendingPathComponent(name)
            if let segment = segmentNumber(in: name, stem: "audio") {
                guard isRegularFile(url) else { return nil }
                microphone[segment] = url
            } else if let segment = segmentNumber(in: name, stem: "audio_sys") {
                guard isRegularFile(url) else { return nil }
                system[segment] = url
            }
        }
        let microphoneNumbers = microphone.keys.sorted()
        guard !microphoneNumbers.isEmpty,
              microphoneNumbers.enumerated().allSatisfy({ $0.element == $0.offset + 1 }) else {
            return nil
        }
        let expected = Set(microphoneNumbers)
        guard system.isEmpty || Set(system.keys) == expected else { return nil }
        guard microphone.values.allSatisfy(isDurablyClosedReadableWAV),
              system.values.allSatisfy(isDurablyClosedReadableWAV) else { return nil }
        return WAVLayout(
            segmentCount: microphoneNumbers.count,
            systemAudioEnabled: !system.isEmpty)
    }

    static func hasValidNativeV2PipelineCheckpoint(
        at url: URL,
        matching layout: WAVLayout
    ) -> Bool {
        guard let byteCount = regularFileByteCount(url),
              byteCount > 0, byteCount <= 8 * 1_024 * 1_024,
              let checkpoint = jsonObject(at: url),
              integer(checkpoint["version"]) == 2,
              checkpoint["completed"] as? [String] == [],
              let summaryJob = checkpoint["summary_job"] as? [String: Any], !summaryJob.isEmpty,
              let admission = checkpoint["admission"] as? [String: Any],
              let admissionID = admission["admission_id"] as? String,
              !admissionID.isEmpty, admissionID.utf8.count <= 128,
              admissionID.utf8.allSatisfy({
                  ($0 >= 48 && $0 <= 57) || ($0 >= 65 && $0 <= 90)
                      || ($0 >= 97 && $0 <= 122) || $0 == 45 || $0 == 95
              }),
              let admissionDigest = admission["admission_digest"] as? String,
              admissionDigest.utf8.count == 64,
              admissionDigest.utf8.allSatisfy({
                  ($0 >= 48 && $0 <= 57) || ($0 >= 97 && $0 <= 102)
              }),
              let metadata = captureMetadata(checkpoint), metadata == layout,
              let skipSummary = boolean(checkpoint["skip_summary"]), !skipSummary else {
            return false
        }
        return true
    }

    static func hasValidProcessingControl(at url: URL, matching layout: WAVLayout) -> Bool {
        guard regularFileByteCount(url) != nil,
              let control = jsonObject(at: url),
              integer(control["version"]) == 1,
              let action = control["action"] as? String,
              action == "skip" || action == "discard",
              let metadata = captureMetadata(control), metadata == layout else {
            return false
        }
        return true
    }

    private static func captureMetadata(_ object: [String: Any]) -> WAVLayout? {
        guard let segmentCount = integer(object["n_segments"]), segmentCount > 0,
              let systemAudioEnabled = boolean(object["sys_audio_enabled"]) else { return nil }
        return WAVLayout(segmentCount: segmentCount, systemAudioEnabled: systemAudioEnabled)
    }

    private static func jsonObject(at url: URL) -> [String: Any]? {
        guard let count = regularFileByteCount(url), count > 0, count <= 8 * 1_024 * 1_024,
              let data = try? Data(contentsOf: url, options: .mappedIfSafe),
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return nil
        }
        return object
    }

    private static func integer(_ value: Any?) -> Int? {
        guard let number = value as? NSNumber,
              CFGetTypeID(number) != CFBooleanGetTypeID(),
              number.doubleValue.isFinite,
              number.doubleValue.rounded(.towardZero) == number.doubleValue,
              number.doubleValue >= Double(Int.min), number.doubleValue <= Double(Int.max) else {
            return nil
        }
        return number.intValue
    }

    private static func boolean(_ value: Any?) -> Bool? {
        guard let number = value as? NSNumber,
              CFGetTypeID(number) == CFBooleanGetTypeID() else { return nil }
        return number.boolValue
    }

    private static func segmentNumber(in name: String, stem: String) -> Int? {
        if name == "\(stem).wav" { return 1 }
        let prefix = "\(stem)_seg"
        guard name.hasPrefix(prefix), name.hasSuffix(".wav") else { return nil }
        let digits = name.dropFirst(prefix.count).dropLast(".wav".count)
        guard let first = digits.utf8.first, first >= 49, first <= 57,
              digits.utf8.allSatisfy({ $0 >= 48 && $0 <= 57 }),
              let segment = Int(digits), segment > 1 else { return nil }
        return segment
    }

    private static func hasUnrepresentableSegmentNumber(in name: String, stem: String) -> Bool {
        let prefix = "\(stem)_seg"
        guard name.hasPrefix(prefix), name.hasSuffix(".wav") else { return false }
        let digits = name.dropFirst(prefix.count).dropLast(".wav".count)
        guard let first = digits.utf8.first, first >= 49, first <= 57,
              digits.utf8.allSatisfy({ $0 >= 48 && $0 <= 57 }) else { return false }
        return Int(digits) == nil
    }

    private static func isDurablyClosedReadableWAV(_ url: URL) -> Bool {
        let incomplete = url.appendingPathExtension("incomplete")
        let partial = url.appendingPathExtension("partial")
        guard !FileManager.default.fileExists(atPath: incomplete.path),
              !FileManager.default.fileExists(atPath: partial.path),
              let fileSize = regularFileByteCount(url), fileSize >= 12,
              let handle = try? FileHandle(forReadingFrom: url) else { return false }
        defer { try? handle.close() }
        do {
            guard let header = try handle.read(upToCount: 12), header.count == 12,
                  header.prefix(4) == Data("RIFF".utf8),
                  header.suffix(4) == Data("WAVE".utf8),
                  let riffSize = littleEndianUInt32(header, at: 4),
                  UInt64(riffSize) + 8 == fileSize else { return false }
            var offset: UInt64 = 12
            var hasFormat = false
            var hasData = false
            while offset < fileSize {
                guard let chunk = try handle.read(upToCount: 8), chunk.count == 8,
                      let chunkSize = littleEndianUInt32(chunk, at: 4) else { return false }
                let dataEnd = offset + 8 + UInt64(chunkSize)
                let paddedEnd = dataEnd + UInt64(chunkSize & 1)
                guard dataEnd <= fileSize, paddedEnd <= fileSize else { return false }
                if chunk.prefix(4) == Data("fmt ".utf8) {
                    guard chunkSize >= 16 else { return false }
                    hasFormat = true
                } else if chunk.prefix(4) == Data("data".utf8) {
                    hasData = true
                }
                try handle.seek(toOffset: paddedEnd)
                offset = paddedEnd
            }
            return offset == fileSize && hasFormat && hasData
        } catch {
            return false
        }
    }

    private static func littleEndianUInt32(_ data: Data, at offset: Int) -> UInt32? {
        guard offset >= 0, data.count >= offset + 4 else { return nil }
        return UInt32(data[offset])
            | (UInt32(data[offset + 1]) << 8)
            | (UInt32(data[offset + 2]) << 16)
            | (UInt32(data[offset + 3]) << 24)
    }

    private static func regularFileByteCount(_ url: URL) -> UInt64? {
        var info = stat()
        guard lstat(url.path, &info) == 0, (info.st_mode & S_IFMT) == S_IFREG,
              info.st_size >= 0 else { return nil }
        return UInt64(info.st_size)
    }

    private static func isRegularFile(_ url: URL) -> Bool {
        regularFileByteCount(url) != nil
    }
}
