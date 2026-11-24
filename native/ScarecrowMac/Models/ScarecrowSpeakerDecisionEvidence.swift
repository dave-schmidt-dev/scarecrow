import Foundation
import CoreFoundation

private func audioSeekWireInt64(_ value: Any?) -> Int64? {
    guard let number = value as? NSNumber,
          CFGetTypeID(number) != CFBooleanGetTypeID(),
          number.stringValue.range(of: #"^(0|[1-9][0-9]*)$"#, options: .regularExpression) != nil else { return nil }
    return Int64(number.stringValue)
}

private func audioSeekWireInt(_ value: Any?) -> Int? {
    audioSeekWireInt64(value).flatMap { Int(exactly: $0) }
}

public struct ScarecrowSpeakerSplitCandidate: Equatable, Sendable, Identifiable {
    public let entryID: String
    public let sourceDigest: String
    public let text: String
    public let words: [String]
    public var id: String { entryID }

    public init(entryID: String, sourceDigest: String, text: String, words: [String]) {
        self.entryID = entryID; self.sourceDigest = sourceDigest; self.text = text; self.words = words
    }

    static func decode(_ raw: [String: Any]) -> Self? {
        guard let entryID = raw["entry_id"] as? String, !entryID.isEmpty, entryID.utf8.count <= 256,
              let digest = raw["source_digest"] as? String, digest.count == 64,
              digest.allSatisfy({ "0123456789abcdef".contains($0) }),
              let text = raw["text"] as? String, !text.isEmpty, text.utf8.count <= 20_000,
              let words = raw["words"] as? [String], words.count <= 4_000,
              words == text.split(whereSeparator: \.isWhitespace).map(String.init) else { return nil }
        return .init(entryID: entryID, sourceDigest: digest, text: text, words: words)
    }

    public static func words(in text: String) -> [String] {
        text.split(whereSeparator: \.isWhitespace).map(String.init)
    }
}

/// The only mutation representation for a human speaker correction.
public struct ScarecrowRecordingSpeakerSplitItem: Equatable, Sendable {
    public let entryID: String
    public let expectedDigest: String
    public let atWords: [Int]
    public let speakers: [String]

    public init(entryID: String, expectedDigest: String, atWords: [Int], speakers: [String]) {
        self.entryID = entryID; self.expectedDigest = expectedDigest
        self.atWords = atWords; self.speakers = speakers
    }

    public var toDictionary: [String: Any] {
        ["entry_id": entryID, "expected_digest": expectedDigest,
         "at_words": atWords, "speakers": speakers]
    }
}

public struct ScarecrowRecordingSpeakerSplitDraft: Equatable, Sendable {
    public let sourceDigest: String
    public let sourceSHA256: String
    public let boundary: Int?
    public let speakers: [String]

    public init(sourceDigest: String, sourceSHA256: String, boundary: Int?, speakers: [String]) {
        self.sourceDigest = sourceDigest; self.sourceSHA256 = sourceSHA256
        self.boundary = boundary; self.speakers = speakers
    }
}

public struct ScarecrowSpeakerSplitDecision: Equatable, Sendable {
    public let expectedRevision: Int
    public let expectedSourceSHA256: String
    public let items: [ScarecrowRecordingSpeakerSplitItem]

    public var wireValue: String? {
        let value: [String: Any] = ["action": "two_people", "expected_revision": expectedRevision,
            "expected_source_sha256": expectedSourceSHA256, "items": items.map(\.toDictionary)]
        guard let data = try? JSONSerialization.data(withJSONObject: value, options: [.sortedKeys, .withoutEscapingSlashes]) else { return nil }
        return String(data: data, encoding: .utf8)
    }

    public init?(evidence: ScarecrowSpeakerDecisionEvidence, firstName: String, secondName: String,
                 assignments: [ScarecrowTwoPeopleCandidateDraft]) {
        guard let revision = evidence.expectedRevision, revision >= 0,
              let source = evidence.expectedSourceSHA256 else { return nil }
        let first = firstName.trimmingCharacters(in: .whitespacesAndNewlines)
        let second = secondName.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !first.isEmpty, !second.isEmpty, first.unicodeScalars.count <= 80,
              second.unicodeScalars.count <= 80, first.caseInsensitiveCompare(second) != .orderedSame,
              !assignments.isEmpty, Set(assignments.map(\.id)).count == assignments.count else { return nil }
        let items = assignments.compactMap { row -> ScarecrowRecordingSpeakerSplitItem? in
            guard row.included else { return nil }
            switch row.assignment {
            case .first:
                return .init(entryID: row.candidate.entryID, expectedDigest: row.candidate.sourceDigest,
                             atWords: [], speakers: [first])
            case .second:
                return .init(entryID: row.candidate.entryID, expectedDigest: row.candidate.sourceDigest,
                             atWords: [], speakers: [second])
            case .split:
                guard row.candidate.words.count > 1, row.boundary >= 1, row.boundary < row.candidate.words.count else { return nil }
                return .init(entryID: row.candidate.entryID, expectedDigest: row.candidate.sourceDigest,
                             atWords: [row.boundary], speakers: [first, second])
            }
        }
        let assignedNames = Set(items.flatMap(\.speakers).map { $0.lowercased() })
        guard !items.isEmpty, items.count == assignments.filter({ $0.included }).count,
              assignedNames.count == 2 else { return nil }
        self.expectedRevision = revision; expectedSourceSHA256 = source; self.items = items
    }
}

public enum ScarecrowTwoPeopleAssignment: String, CaseIterable, Identifiable, Sendable {
    case first, second, split
    public var id: String { rawValue }
    public var title: String {
        switch self { case .first: "First person"; case .second: "Second person"; case .split: "Split here" }
    }
}

public struct ScarecrowTwoPeopleCandidateDraft: Equatable, Sendable, Identifiable {
    public let candidate: ScarecrowSpeakerSplitCandidate
    public var included: Bool
    public var assignment: ScarecrowTwoPeopleAssignment
    /// Number of left-side tokens, an index between adjacent words.
    public var boundary: Int
    public var id: String { candidate.entryID }

    public init(candidate: ScarecrowSpeakerSplitCandidate, included: Bool = true,
                assignment: ScarecrowTwoPeopleAssignment = .first, boundary: Int? = nil) {
        self.candidate = candidate; self.included = included; self.assignment = assignment
        self.boundary = boundary ?? max(1, candidate.words.count / 2)
    }
}

/// What the owner needs to tell who an unnamed speaker is: how long they talked,
/// on which source, and a few of their transcript lines.
///
/// Decoded from a speaker `decision_request` context (`duration_s`, `source`,
/// `samples`). Every field is optional and bounded, so a malformed context shows
/// less, never fails the decision.
public struct ScarecrowSpeakerDecisionEvidence: Equatable, Sendable {
    public static let maxSamples = 3
    public static let maxSampleCharacters = 600

    public let talkSeconds: Double?
    public let source: String?
    public let samples: [String]
    public let sampleAudio: [ScarecrowSpeakerAudioSample?]
    public let recordingID: String?
    public let expectedRevision: Int?
    public let expectedSourceSHA256: String?
    public let splitCandidates: [ScarecrowSpeakerSplitCandidate]

    public init(talkSeconds: Double?, source: String?, samples: [String],
                expectedRevision: Int? = nil, expectedSourceSHA256: String? = nil,
                splitCandidates: [ScarecrowSpeakerSplitCandidate] = [],
                sampleAudio: [ScarecrowSpeakerAudioSample?] = [], recordingID: String? = nil) {
        self.talkSeconds = talkSeconds
        self.source = source
        self.samples = samples
        self.sampleAudio = sampleAudio
        self.recordingID = recordingID
        self.expectedRevision = expectedRevision
        self.expectedSourceSHA256 = expectedSourceSHA256
        self.splitCandidates = splitCandidates
    }

    public static func decode(_ context: [String: Any]?) -> ScarecrowSpeakerDecisionEvidence? {
        guard let context else { return nil }
        let seconds = (context["duration_s"] as? NSNumber)?.doubleValue
        let talkSeconds = seconds.flatMap { $0.isFinite && $0 > 0 ? $0 : nil }
        let rawAudio = context["sample_audio"] as? [Any] ?? []
        let rows = (context["samples"] as? [Any] ?? []).enumerated().compactMap { index, raw -> (String, ScarecrowSpeakerAudioSample?)? in
            guard let text = raw as? String else { return nil }
            let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !trimmed.isEmpty else { return nil }
            let audio = rawAudio.indices.contains(index)
                ? ScarecrowSpeakerAudioSample.decode(rawAudio[index], source: context["source"] as? String) : nil
            return (String(trimmed.prefix(maxSampleCharacters)), audio)
        }.prefix(maxSamples)
        let samples = rows.map { $0.0 }
        let recording = context["recording_id"] as? String
        let recordingID = recording.flatMap { value in
            !value.isEmpty && value != "." && value != ".." && value.utf8.count <= 256
                && !value.contains("/") && !value.contains("\\") ? value : nil
        }
        let rawCandidates = context["split_candidates"] as? [[String: Any]] ?? []
        let candidates = rawCandidates.count <= 32 ? rawCandidates.compactMap(ScarecrowSpeakerSplitCandidate.decode) : []
        let uniqueCandidates = Set(candidates.map(\.entryID)).count == candidates.count ? candidates : []
        let revision = recordingWireInteger(context["expected_revision"])
        let sourceSHA = context["expected_source_sha256"] as? String
        let validSHA = sourceSHA.flatMap { value in
            value.count == 64 && value.allSatisfy({ "0123456789abcdef".contains($0) }) ? value : nil
        }
        let evidence = Self(talkSeconds: talkSeconds, source: context["source"] as? String, samples: samples,
            expectedRevision: revision, expectedSourceSHA256: validSHA, splitCandidates: uniqueCandidates,
            sampleAudio: rows.map { $0.1 }, recordingID: recordingID)
        return evidence.summaryLabel == nil && samples.isEmpty && uniqueCandidates.isEmpty ? nil : evidence
    }

    public var supportsTwoPeople: Bool {
        expectedRevision.map { $0 >= 0 } == true && expectedSourceSHA256 != nil && !splitCandidates.isEmpty
    }

    /// "52 min of speech · System", or nil when neither part is known.
    public var summaryLabel: String? {
        let parts = [talkTimeLabel, sourceLabel].compactMap { $0 }
        return parts.isEmpty ? nil : parts.joined(separator: " · ")
    }

    var talkTimeLabel: String? {
        guard let talkSeconds else { return nil }
        let seconds = Int(talkSeconds.rounded())
        return seconds < 60 ? "\(max(seconds, 1)) s of speech" : "\(Int((talkSeconds / 60).rounded())) min of speech"
    }

    var sourceLabel: String? {
        switch source {
        case "sys": "System"
        case "mic": "Mic"
        default: nil
        }
    }
}

public struct ScarecrowRecordingSpeakerSplitPart: Equatable, Sendable {
    public let start: Int
    public let end: Int
    public let speaker: String
    public let text: String

    public init(start: Int, end: Int, speaker: String, text: String) {
        self.start = start; self.end = end; self.speaker = speaker; self.text = text
    }
}

extension ScarecrowRecordingDocument {
    /// Returns only source-bound ranges for an unchanged parent entry.
    public func speakerSplitParts(for entry: ScarecrowRecordingEntry) -> [ScarecrowRecordingSpeakerSplitPart] {
        guard documentVersion >= 4, !entry.isDeleted, !entry.isModified,
              entry.text == entry.originalText,
              let feature = try? JSONSerialization.jsonObject(with: featureMetadataData) as? [String: Any],
              let wrapper = feature["__human_speaker_splits_v1__"] as? [String: Any],
              recordingWireInteger(wrapper["metadata_version"]) == 1,
              let value = wrapper["value"] as? [String: Any],
              recordingWireInteger(value["version"]) == 1,
              let splits = value["splits"] as? [String: Any],
              let row = splits[entry.id] as? [String: Any], row["source_digest"] as? String == entry.sourceDigest,
              let rawParts = row["parts"] as? [[String: Any]], !rawParts.isEmpty else { return [] }
        let scalars = Array(entry.originalText.unicodeScalars)
        var parts: [ScarecrowRecordingSpeakerSplitPart] = [], nextStart = 0
        for raw in rawParts {
            guard Set(raw.keys) == Set(["start", "end", "speaker"]),
                  let start = recordingWireInteger(raw["start"]), let end = recordingWireInteger(raw["end"]),
                  start == nextStart, end > start, end <= scalars.count,
                  let speaker = raw["speaker"] as? String, !speaker.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return [] }
            let text = String(String.UnicodeScalarView(scalars[start..<end]))
            parts.append(.init(start: start, end: end, speaker: speaker, text: text))
            nextStart = end
        }
        guard nextStart == scalars.count else { return [] }
        return parts
    }
}

/// File-relative bounds, never elapsed transcript-clock guesses.
public struct ScarecrowSpeakerAudioRange: Equatable, Sendable {
    public let file: String
    public let start: Double
    public let end: Double
    public let duration: Double
    public let byteCount: Int64
    public let modified: Double
    public let audioSHA256: String?
    public let assetFrames: Int64?
    public let sampleRate: Int?

    public init(file: String, start: Double, end: Double, duration: Double,
                byteCount: Int64, modified: Double, audioSHA256: String? = nil,
                assetFrames: Int64? = nil, sampleRate: Int? = nil) {
        self.file = file; self.start = start; self.end = end; self.duration = duration
        self.byteCount = byteCount; self.modified = modified; self.audioSHA256 = audioSHA256
        self.assetFrames = assetFrames; self.sampleRate = sampleRate
    }

    static func decode(_ value: Any, source: String?) -> Self? {
        guard let raw = value as? [String: Any], let file = raw["file"] as? String,
              let start = raw["start_s"] as? Double, let end = raw["end_s"] as? Double,
              let duration = raw["duration_s"] as? Double,
              let bytes = raw["byte_count"] as? Int64, bytes > 0,
              let modified = raw["modified_s"] as? Double,
              [start, end, duration, modified].allSatisfy(\.isFinite),
              start >= 0, end > start, end <= duration + 0.0001 else { return nil }
        let digest = raw["audio_sha256"] as? String
        if let digest, digest.range(of: #"^[0-9a-f]{64}$"#, options: .regularExpression) == nil { return nil }
        let assetFrames = recordingWireInteger(raw["asset_frames"]).flatMap(Int64.init(exactly:))
        let sampleRate = recordingWireInteger(raw["sample_rate"])
        if digest == nil {
            guard assetFrames == nil, sampleRate == nil else { return nil }
        } else {
            guard let assetFrames, assetFrames > 0,
                  let sampleRate, sampleRate > 0 else { return nil }
        }
        let base: String
        switch source {
        case "sys": base = "audio_sys"
        case "mic": base = "(?:audio|aec_near_input)"
        default: return nil
        }
        guard file.range(of: "^" + base + "(?:_seg[1-9][0-9]*)?\\.(?:wav|flac)$",
                         options: .regularExpression) != nil else { return nil }
        return .init(file: file, start: start, end: end, duration: duration, byteCount: bytes, modified: modified,
                     audioSHA256: digest, assetFrames: assetFrames, sampleRate: sampleRate)
    }

    static func fromSeekRange(_ range: ScarecrowRecordingAudioSeekRange) -> Self {
        .init(file: range.file, start: range.startSeconds, end: range.endSeconds,
              duration: range.durationSeconds, byteCount: range.byteCount,
              modified: Double(range.modifiedNanoseconds) / 1_000_000_000,
              audioSHA256: range.audioSHA256, assetFrames: Int64(range.assetFrames),
              sampleRate: range.sampleRate)
    }
}

public struct ScarecrowSpeakerAudioSample: Equatable, Sendable {
    public let isExactQuote: Bool
    public let ranges: [ScarecrowSpeakerAudioRange]

    static func decode(_ value: Any, source: String?) -> Self? {
        guard let raw = value as? [String: Any], let kind = raw["kind"] as? String,
              ["quote", "excerpt"].contains(kind), let rows = raw["ranges"] as? [Any],
              !rows.isEmpty, rows.count <= 64 else { return nil }
        let ranges = rows.compactMap { ScarecrowSpeakerAudioRange.decode($0, source: source) }
        guard ranges.count == rows.count else { return nil }
        return .init(isExactQuote: kind == "quote", ranges: ranges)
    }
}

/// A transcript entry's verified position in one archived audio asset.
public struct ScarecrowRecordingAudioSeekRange: Equatable, Sendable {
    public let audioAssetID: String
    public let file: String
    public let startFrame: Int
    public let endFrame: Int
    public let sampleRate: Int
    public let assetFrames: Int
    public let audioSHA256: String
    public let byteCount: Int64
    public let modifiedNanoseconds: Int64

    public var startSeconds: Double { Double(startFrame) / Double(sampleRate) }
    public var endSeconds: Double { Double(endFrame) / Double(sampleRate) }
    public var durationSeconds: Double { Double(assetFrames) / Double(sampleRate) }

    static func decode(_ value: Any, source: String) -> Self? {
        guard let raw = value as? [String: Any],
              Set(raw.keys) == ["audio_asset_id", "file", "start_frame", "end_frame", "sample_rate",
                                "asset_frames", "audio_sha256", "byte_count", "modified_ns"],
              let assetID = raw["audio_asset_id"] as? String,
              let file = raw["file"] as? String,
              let start = audioSeekWireInt(raw["start_frame"]),
              let end = audioSeekWireInt(raw["end_frame"]),
              let rate = audioSeekWireInt(raw["sample_rate"]),
              let frames = audioSeekWireInt(raw["asset_frames"]),
              let digest = raw["audio_sha256"] as? String,
              digest.range(of: #"^[0-9a-f]{64}$"#, options: .regularExpression) != nil,
              let bytes = audioSeekWireInt64(raw["byte_count"]), bytes > 0,
              let modified = audioSeekWireInt64(raw["modified_ns"]),
              start >= 0, end > start, rate > 0, frames > 0, end <= frames,
              validAsset(assetID, file: file, source: source) else { return nil }
        return .init(audioAssetID: assetID, file: file, startFrame: start, endFrame: end,
                     sampleRate: rate, assetFrames: frames, audioSHA256: digest,
                     byteCount: bytes, modifiedNanoseconds: modified)
    }

    private static func validAsset(_ assetID: String, file: String, source: String) -> Bool {
        guard let ext = file.split(separator: ".").last, ["wav", "flac"].contains(String(ext)),
              file == "\(assetID).\(ext)" else { return false }
        switch source {
        case "mic":
            return assetID.range(of: #"^(audio|aec_near_input)(?:_seg[2-9]|_seg[1-9][0-9]+)?$"#,
                                 options: .regularExpression) != nil
        case "sys":
            return assetID.range(of: #"^audio_sys(?:_seg[2-9]|_seg[1-9][0-9]+)?$"#,
                                 options: .regularExpression) != nil
        default:
            return false
        }
    }
}

/// Optional, source-bound replay evidence projected for one transcript entry.
public struct ScarecrowRecordingAudioSeek: Equatable, Sendable {
    public enum Status: String, Sendable { case seekable, quoteOnly = "quote_only", unavailable }
    public enum Precision: String, Sendable { case exact, sttChunk = "stt_chunk" }

    public let status: Status
    public let reason: String?
    public let entryID: String
    public let sourceDigest: String?
    public let source: String
    public let precision: Precision
    public let ranges: [ScarecrowRecordingAudioSeekRange]

    static func decode(_ value: Any?, entryID: String, sourceDigest: String, source: String) -> Self? {
        guard let raw = value as? [String: Any],
              Set(raw.keys) == ["status", "entry_id", "source_digest", "source", "precision", "ranges"]
                || Set(raw.keys) == ["status", "reason", "entry_id", "source_digest", "source", "precision", "ranges"],
              let rawStatus = raw["status"] as? String, let status = Status(rawValue: rawStatus),
              let rawEntryID = raw["entry_id"] as? String, rawEntryID == entryID,
              let rawSource = raw["source"] as? String, rawSource == source,
              ["mic", "sys"].contains(rawSource),
              let rawPrecision = raw["precision"] as? String, let precision = Precision(rawValue: rawPrecision),
              let rawRanges = raw["ranges"] as? [Any], rawRanges.count <= 64 else { return nil }
        let digest = raw["source_digest"] as? String
        guard raw["source_digest"] is NSNull || digest != nil else { return nil }
        if let digest {
            guard digest == sourceDigest,
                  digest.range(of: #"^[0-9a-f]{64}$"#, options: .regularExpression) != nil else { return nil }
        }
        if let rawReason = raw["reason"] {
            guard let value = rawReason as? String, !value.isEmpty, value.utf8.count <= 256 else { return nil }
        }
        let reason = raw["reason"] as? String
        if let reason, reason.isEmpty || reason.utf8.count > 256 { return nil }
        let ranges = rawRanges.compactMap { ScarecrowRecordingAudioSeekRange.decode($0, source: rawSource) }
        guard ranges.count == rawRanges.count else { return nil }
        switch status {
        case .seekable:
            guard digest != nil, reason == nil, ranges.count == 1,
                  !ranges[0].audioAssetID.hasPrefix("aec_near_input") else { return nil }
        case .quoteOnly:
            guard digest != nil, reason == "aec_support_only", rawSource == "mic",
                  !ranges.isEmpty, ranges.allSatisfy({ $0.audioAssetID.hasPrefix("aec_near_input") }) else { return nil }
        case .unavailable:
            guard ranges.isEmpty, let reason, !reason.isEmpty else { return nil }
        }
        return .init(status: status, reason: reason, entryID: rawEntryID, sourceDigest: digest,
                     source: rawSource, precision: precision, ranges: ranges)
    }

    public var isApproximate: Bool { precision == .sttChunk }
}
