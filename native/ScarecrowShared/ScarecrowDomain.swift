import CryptoKit
import Foundation

public enum ScarecrowAudioFormat: String, Codable, CaseIterable, Sendable {
    case wavLPCM16000MonoInt16 = "wav-lpcm-16000-mono-int16-le"
}
public enum ScarecrowEventKind: String, Codable, CaseIterable, Sendable {
    case transcriptSegment = "transcript_segment"
    case note = "note"
    case context = "context"
    case task = "task"
    case speakerHint = "speaker_hint"
    case lifecycle = "lifecycle"
}

/// Stable metadata names shared by the event JSONL producers and consumers.
public enum ScarecrowEventMetadataKey {
    public static let rangeStartMilliseconds = "range_start_ms"
    public static let rangeEndMilliseconds = "range_end_ms"
    public static let captureOffsetMilliseconds = "capture_offset_ms"
    public static let commitSequence = "commit_sequence"
    public static let annotationSourceID = "annotation_source_id"
    public static let wavFrameTimelineVersion = "wav_frame_timeline_version"

    static let legacySourceID = "source_id"
    static let legacySource = "source"
}

public enum ScarecrowEventDecodingError: Error, Equatable, Sendable {
    case invalidMetadata(String)
    case invalidAnnotationSourceID
    case invalidAnnotationText
}

public struct ScarecrowSessionEvent: Codable, Equatable, Sendable, Identifiable {
    public let id: String
    public let kind: ScarecrowEventKind
    public let timestamp: Date
    public let text: String?
    public let speakerLabel: String?
    public let speakerName: String?
    public let lifecycleEvent: String?
    public let metadata: [String: String]?

    enum CodingKeys: String, CodingKey {
        case id
        case kind
        case timestamp
        case text
        case speakerLabel = "speaker_label"
        case speakerName = "speaker_name"
        case lifecycleEvent = "lifecycle_event"
        case metadata
    }

    public init(
        id: String = UUID().uuidString.lowercased(),
        kind: ScarecrowEventKind,
        timestamp: Date,
        text: String? = nil,
        speakerLabel: String? = nil,
        speakerName: String? = nil,
        lifecycleEvent: String? = nil,
        metadata: [String: String]? = nil
    ) {
        self.id = id
        self.kind = kind
        self.timestamp = timestamp
        self.text = text
        self.speakerLabel = speakerLabel
        self.speakerName = speakerName
        self.lifecycleEvent = lifecycleEvent
        self.metadata = metadata
    }

    public static func note(
        text: String,
        timestamp: Date = Date(),
        id: String = UUID().uuidString.lowercased()
    ) -> ScarecrowSessionEvent {
        .init(id: id, kind: .note, timestamp: timestamp, text: text)
    }

    public static func transcriptSegment(
        text: String,
        rangeStartMilliseconds: Int64,
        rangeEndMilliseconds: Int64,
        captureOffsetMilliseconds: Int64,
        commitSequence: Int64,
        sourceID: String? = nil,
        wavFrameTimelineVersion: Int? = nil,
        timestamp: Date = Date(),
        id: String = UUID().uuidString.lowercased()
    ) -> ScarecrowSessionEvent {
        var metadata = [
            ScarecrowEventMetadataKey.rangeStartMilliseconds: String(rangeStartMilliseconds),
            ScarecrowEventMetadataKey.rangeEndMilliseconds: String(rangeEndMilliseconds),
            ScarecrowEventMetadataKey.captureOffsetMilliseconds: String(captureOffsetMilliseconds),
            ScarecrowEventMetadataKey.commitSequence: String(commitSequence),
        ]
        if let sourceID {
            metadata[ScarecrowEventMetadataKey.annotationSourceID] = sourceID
        }
        if let wavFrameTimelineVersion {
            metadata[ScarecrowEventMetadataKey.wavFrameTimelineVersion] = String(wavFrameTimelineVersion)
        }
        return .init(
            id: id,
            kind: .transcriptSegment,
            timestamp: timestamp,
            text: text,
            metadata: metadata)
    }

    public static func context(
        text: String,
        key: String? = nil,
        timestamp: Date = Date(),
        id: String = UUID().uuidString.lowercased()
    ) -> ScarecrowSessionEvent {
        var meta: [String: String]? = nil
        if let key { meta = ["key": key] }
        return .init(id: id, kind: .context, timestamp: timestamp, text: text, metadata: meta)
    }

    public static func task(
        text: String,
        completed: Bool = false,
        timestamp: Date = Date(),
        id: String = UUID().uuidString.lowercased()
    ) -> ScarecrowSessionEvent {
        .init(
            id: id,
            kind: .task,
            timestamp: timestamp,
            text: text,
            metadata: ["completed": completed ? "true" : "false"]
        )
    }

    public static func speakerHint(
        label: String,
        name: String,
        timestamp: Date = Date(),
        id: String = UUID().uuidString.lowercased()
    ) -> ScarecrowSessionEvent {
        .init(
            id: id,
            kind: .speakerHint,
            timestamp: timestamp,
            speakerLabel: label,
            speakerName: name
        )
    }

    public static func lifecycle(
        event: String,
        metadata: [String: String]? = nil,
        timestamp: Date = Date(),
        id: String = UUID().uuidString.lowercased()
    ) -> ScarecrowSessionEvent {
        .init(
            id: id,
            kind: .lifecycle,
            timestamp: timestamp,
            lifecycleEvent: event,
            metadata: metadata
        )
    }

    /// Returns an event safe for an annotation projection.
    ///
    /// Source IDs are user-controlled at the cross-runtime boundary.  Normalize
    /// the accepted value here so every projection sees the same bounded ID.
    public func projectedForAnnotation() throws -> ScarecrowSessionEvent {
        var projectedMetadata = metadata
        for key in [
            ScarecrowEventMetadataKey.annotationSourceID,
            ScarecrowEventMetadataKey.legacySourceID,
            ScarecrowEventMetadataKey.legacySource,
        ] {
            guard let raw = projectedMetadata?[key] else { continue }
            let sourceID = try Self.normalizedAnnotationSourceID(raw)
            projectedMetadata?[key] = sourceID
        }
        try Self.validateTimingMetadata(projectedMetadata)
        if [.note, .context, .task].contains(kind) {
            _ = try Self.normalizedAnnotationSourceID(
                projectedMetadata?[ScarecrowEventMetadataKey.annotationSourceID] ?? id)
            guard let text = text?.trimmingCharacters(in: .whitespacesAndNewlines),
                  !text.isEmpty else {
                throw ScarecrowEventDecodingError.invalidAnnotationText
            }
        }
        return .init(
            id: id,
            kind: kind,
            timestamp: timestamp,
            text: text,
            speakerLabel: speakerLabel,
            speakerName: speakerName,
            lifecycleEvent: lifecycleEvent,
            metadata: projectedMetadata)
    }

    public static func normalizedAnnotationSourceID(_ raw: String) throws -> String {
        let normalized = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !normalized.isEmpty, normalized.count <= 128 else {
            throw ScarecrowEventDecodingError.invalidAnnotationSourceID
        }
        return normalized
    }

    private static func validateTimingMetadata(_ metadata: [String: String]?) throws {
        guard let metadata else { return }
        let timingKeys = [
            ScarecrowEventMetadataKey.rangeStartMilliseconds,
            ScarecrowEventMetadataKey.rangeEndMilliseconds,
            ScarecrowEventMetadataKey.captureOffsetMilliseconds,
            ScarecrowEventMetadataKey.commitSequence,
        ]
        for key in timingKeys {
            guard let value = metadata[key] else { continue }
            guard !value.isEmpty, value.allSatisfy(\.isNumber), Int64(value) != nil else {
                throw ScarecrowEventDecodingError.invalidMetadata(key)
            }
        }
        if let start = metadata[ScarecrowEventMetadataKey.rangeStartMilliseconds],
           let end = metadata[ScarecrowEventMetadataKey.rangeEndMilliseconds],
           let startMilliseconds = Int64(start), let endMilliseconds = Int64(end),
           startMilliseconds > endMilliseconds {
            throw ScarecrowEventDecodingError.invalidMetadata("millisecond range")
        }
    }
}

public struct ScarecrowEventsAsset: Codable, Equatable, Sendable {
    public static let version: Int64 = 1

    public let version: Int64
    public let events: [ScarecrowSessionEvent]

    public init(version: Int64 = ScarecrowEventsAsset.version, events: [ScarecrowSessionEvent]) {
        self.version = version
        self.events = events
    }

    public func canonicalJSONLData() throws -> Data {
        var combined = Data()
        for event in events {
            combined.append(try Self.canonicalEventData(event))
            combined.append(0x0A)
        }
        return combined
    }

    public static func decodeCanonicalJSONL(_ data: Data) throws -> ScarecrowEventsAsset {
        guard !data.isEmpty else {
            return ScarecrowEventsAsset(version: version, events: [])
        }

        let string = String(decoding: data, as: UTF8.self)
        var events: [ScarecrowSessionEvent] = []
        let rawLines = string.split(separator: "\n", omittingEmptySubsequences: true)
        for (index, rawLine) in rawLines.enumerated() {
            let lineData = Data(rawLine.utf8)
            guard let event = try decodeKnownEvent(lineData, legacyLineIndex: index) else {
                continue
            }
            events.append(try event.projectedForAnnotation())
        }
        return ScarecrowEventsAsset(version: version, events: events)
    }

    public func eventCounts() -> [String: Int] {
        var counts: [String: Int] = [:]
        for kind in ScarecrowEventKind.allCases {
            counts[kind.rawValue] = 0
        }
        for event in events {
            counts[event.kind.rawValue, default: 0] += 1
        }
        return counts
    }

    public func sha256() throws -> String {
        let data = try canonicalJSONLData()
        return SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }

    /// Deterministically projects the immutable phone event sidecar into the
    /// historical Python transcript schema. This is deliberately one-way: the
    /// result is a compatibility view, never an asset used for receipt or
    /// replay identity.
    public func legacyTranscriptJSONL(sessionDirectory: String) throws -> Data {
        var rows: [[String: Any]] = []
        var annotationSources: [String: ScarecrowSessionEvent] = [:]
        var duration = 0
        var wordCount = 0

        func elapsed(_ event: ScarecrowSessionEvent) -> Int {
            let metadata = event.metadata ?? [:]
            let start = metadata[ScarecrowEventMetadataKey.rangeStartMilliseconds]
                ?? metadata[ScarecrowEventMetadataKey.captureOffsetMilliseconds]
            return max(0, (Int(start ?? "0") ?? 0) / 1_000)
        }
        func endElapsed(_ event: ScarecrowSessionEvent) -> Int {
            let metadata = event.metadata ?? [:]
            return max(elapsed(event), (Int(metadata[ScarecrowEventMetadataKey.rangeEndMilliseconds] ?? "0") ?? 0) / 1_000)
        }
        func timestamp(_ event: ScarecrowSessionEvent) -> String {
            ISO8601DateFormatter().string(from: event.timestamp)
        }
        func append(_ row: [String: Any]) throws {
            rows.append(row)
        }

        for event in events {
            let at = elapsed(event)
            duration = max(duration, endElapsed(event))
            switch event.kind {
            case .lifecycle:
                if event.lifecycleEvent == "recording_started" {
                    try append(["type": "session_start", "schema_version": 1, "timestamp": timestamp(event), "session_dir": sessionDirectory])
                } else if event.lifecycleEvent == "recording_stopped" {
                    try append(["type": "session_end", "timestamp": timestamp(event)])
                } else if event.lifecycleEvent == "transcript_coverage_gap" {
                    let metadata = event.metadata ?? [:]
                    let start = metadata[ScarecrowEventMetadataKey.rangeStartMilliseconds] ?? "unknown"
                    let end = metadata[ScarecrowEventMetadataKey.rangeEndMilliseconds] ?? "unknown"
                    try append([
                        "type": "note",
                        "tag": "NOTE",
                        "elapsed": at,
                        "timestamp": timestamp(event),
                        "text": "Transcript coverage unavailable from \(start)ms to \(end)ms."
                    ])
                }
            case .transcriptSegment:
                guard let text = event.text?.trimmingCharacters(in: .whitespacesAndNewlines), !text.isEmpty else { continue }
                wordCount += text.split(whereSeparator: { $0.isWhitespace }).count
                try append(["type": "transcript", "elapsed": at, "timestamp": timestamp(event), "text": text, "source": "mic"])
            case .note, .context, .task:
                guard let text = event.text?.trimmingCharacters(in: .whitespacesAndNewlines), !text.isEmpty else { continue }
                let rawSource = event.metadata?[ScarecrowEventMetadataKey.annotationSourceID] ?? event.id
                let source = try ScarecrowSessionEvent.normalizedAnnotationSourceID(rawSource)
                if let prior = annotationSources[source] {
                    if prior != event {
                        throw ScarecrowEventDecodingError.invalidMetadata(
                            "conflicting annotation source")
                    }
                    continue
                }
                annotationSources[source] = event
                if event.kind == .context, event.metadata?["key"] == "recording_name" {
                    let slug = text.lowercased()
                        .replacingOccurrences(of: " ", with: "-")
                        .unicodeScalars.filter { CharacterSet.alphanumerics.contains($0) || $0 == "-" }
                        .map(String.init).joined()
                    if !slug.isEmpty {
                        try append(["type": "session_renamed", "timestamp": timestamp(event), "name": text, "slug": slug, "session_dir": sessionDirectory])
                    }
                    continue
                }
                let tag: String
                switch event.kind {
                case .note: tag = "NOTE"
                case .context: tag = "CONTEXT"
                case .task: tag = "TASK"
                default: fatalError("unreachable")
                }
                var row: [String: Any] = ["type": "note", "tag": tag, "elapsed": at, "timestamp": timestamp(event), "text": text]
                row["annotation_id"] = source
                try append(row)
            case .speakerHint:
                guard let name = event.speakerName?.trimmingCharacters(in: .whitespacesAndNewlines),
                      !name.isEmpty, !name.contains(":"), !name.contains("\n"), !name.contains("\r") else { continue }
                try append([
                    "type": "note",
                    "tag": "NOTE",
                    "elapsed": at,
                    "timestamp": timestamp(event),
                    "text": "Phone speaker hint: \(name)"
                ])
            }
        }
        try append(["type": "session_metrics", "elapsed": duration, "timestamp": "1970-01-01T00:00:00Z", "word_count": wordCount])
        return try rows.reduce(into: Data()) { data, row in
            data.append(try JSONSerialization.data(withJSONObject: row, options: [.sortedKeys, .withoutEscapingSlashes]))
            data.append(0x0A)
        }
    }

    private static func canonicalEventData(_ event: ScarecrowSessionEvent) throws -> Data {
        var value: [String: Any] = [
            "id": event.id,
            "kind": event.kind.rawValue,
            "timestamp": ISO8601DateFormatter().string(from: event.timestamp),
        ]
        if let text = event.text { value["text"] = text }
        if let speakerLabel = event.speakerLabel { value["speaker_label"] = speakerLabel }
        if let speakerName = event.speakerName { value["speaker_name"] = speakerName }
        if let lifecycleEvent = event.lifecycleEvent { value["lifecycle_event"] = lifecycleEvent }
        if let metadata = event.metadata { value["metadata"] = metadata }
        return try JSONSerialization.data(
            withJSONObject: value,
            options: [.sortedKeys, .withoutEscapingSlashes])
    }

    private static func decodeKnownEvent(_ data: Data, legacyLineIndex: Int) throws -> ScarecrowSessionEvent? {
        guard let object = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw ScarecrowEventDecodingError.invalidMetadata("event row")
        }
        let rawKind = object["kind"] as? String ?? object["type"] as? String
        guard let rawKind, let kind = knownKind(for: rawKind) else {
            // Future rows are durable data, but this runtime must not invent a
            // projection for an event kind it does not understand.
            return nil
        }
        if object["kind"] == nil || rawKind != kind.rawValue {
            return try decodeLegacyEvent(object, kind: kind, lineIndex: legacyLineIndex)
        }
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601
        let decoded = try decoder.decode(ScarecrowSessionEvent.self, from: data)
        var metadata = decoded.metadata ?? [:]
        for key in [
            ScarecrowEventMetadataKey.rangeStartMilliseconds,
            ScarecrowEventMetadataKey.rangeEndMilliseconds,
            ScarecrowEventMetadataKey.captureOffsetMilliseconds,
            ScarecrowEventMetadataKey.commitSequence,
            ScarecrowEventMetadataKey.annotationSourceID,
            ScarecrowEventMetadataKey.wavFrameTimelineVersion,
            ScarecrowEventMetadataKey.legacySourceID,
            ScarecrowEventMetadataKey.legacySource,
        ] {
            if let value = object[key] as? String {
                metadata[key] = value
            }
        }
        return .init(
            id: decoded.id,
            kind: decoded.kind,
            timestamp: decoded.timestamp,
            text: decoded.text,
            speakerLabel: decoded.speakerLabel,
            speakerName: decoded.speakerName,
            lifecycleEvent: decoded.lifecycleEvent,
            metadata: metadata.isEmpty ? nil : metadata)
    }

    private static func knownKind(for rawKind: String) -> ScarecrowEventKind? {
        // The pre-materialization wire profile used `transcript`.  Preserve
        // its decode path while every newly written event is unambiguously a
        // `transcript_segment` row.
        ScarecrowEventKind(rawValue: rawKind)
            ?? (rawKind == "transcript" ? .transcriptSegment : nil)
    }

    private static func decodeLegacyEvent(
        _ object: [String: Any], kind: ScarecrowEventKind, lineIndex: Int
    ) throws -> ScarecrowSessionEvent {
        let timestamp: Date
        if let rawTimestamp = object["timestamp"] as? String {
            let decoder = JSONDecoder()
            decoder.dateDecodingStrategy = .iso8601
            timestamp = try decoder.decode(Date.self, from: Data("\"\(rawTimestamp)\"".utf8))
        } else {
            timestamp = Date(timeIntervalSince1970: 0)
        }
        var metadata: [String: String] = [:]
        if let source = object["source"] as? String {
            metadata[ScarecrowEventMetadataKey.legacySource] = source
        }
        if let elapsed = object["elapsed"] as? Int {
            // Peer-supplied: a trapping multiply would let one row crash the app.
            let (milliseconds, overflow) = elapsed.multipliedReportingOverflow(by: 1_000)
            guard !overflow else {
                throw ScarecrowEventDecodingError.invalidMetadata("elapsed")
            }
            metadata[ScarecrowEventMetadataKey.captureOffsetMilliseconds] = String(milliseconds)
        }
        return .init(
            id: object["id"] as? String ?? "legacy-\(lineIndex + 1)",
            kind: kind,
            timestamp: timestamp,
            text: object["text"] as? String,
            metadata: metadata.isEmpty ? nil : metadata)
    }
}

public struct PhoneImportReceipt: Codable, Equatable, Sendable {
    public static let currentVersion: Int64 = 1

    public let version: Int64
    public let sessionID: String
    public let manifestDigest: String
    public let audioSHA256: String
    public let eventsSHA256: String?
    public let audioByteCount: Int64
    public let eventsByteCount: Int64?
    public let importedAt: Date
    public let eventCounts: [String: Int]
    public let status: String

    enum CodingKeys: String, CodingKey {
        case version = "v"
        case sessionID = "session_id"
        case manifestDigest = "manifest_digest"
        case audioSHA256 = "audio_sha256"
        case eventsSHA256 = "events_sha256"
        case audioByteCount = "audio_byte_count"
        case eventsByteCount = "events_byte_count"
        case importedAt = "imported_at"
        case eventCounts = "event_counts"
        case status
    }

    public init(
        version: Int64 = PhoneImportReceipt.currentVersion,
        sessionID: String,
        manifestDigest: String,
        audioSHA256: String,
        eventsSHA256: String? = nil,
        audioByteCount: Int64,
        eventsByteCount: Int64? = nil,
        importedAt: Date,
        eventCounts: [String: Int],
        status: String = "imported"
    ) {
        self.version = version
        self.sessionID = sessionID
        self.manifestDigest = manifestDigest
        self.audioSHA256 = audioSHA256
        self.eventsSHA256 = eventsSHA256
        self.audioByteCount = audioByteCount
        self.eventsByteCount = eventsByteCount
        self.importedAt = importedAt
        self.eventCounts = Self.normalizedEventCounts(eventCounts)
        self.status = status
    }

    public init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        version = try container.decode(Int64.self, forKey: .version)
        sessionID = try container.decode(String.self, forKey: .sessionID)
        manifestDigest = try container.decode(String.self, forKey: .manifestDigest)
        audioSHA256 = try container.decode(String.self, forKey: .audioSHA256)
        eventsSHA256 = try container.decodeIfPresent(String.self, forKey: .eventsSHA256)
        audioByteCount = try container.decode(Int64.self, forKey: .audioByteCount)
        eventsByteCount = try container.decodeIfPresent(Int64.self, forKey: .eventsByteCount)
        importedAt = try container.decode(Date.self, forKey: .importedAt)
        eventCounts = Self.normalizedEventCounts(
            try container.decode([String: Int].self, forKey: .eventCounts))
        status = try container.decode(String.self, forKey: .status)
    }

    private static func normalizedEventCounts(_ supplied: [String: Int]) -> [String: Int] {
        var normalized = Dictionary(
            uniqueKeysWithValues: ScarecrowEventKind.allCases.map { ($0.rawValue, 0) })
        for kind in ScarecrowEventKind.allCases {
            if let count = supplied[kind.rawValue] {
                normalized[kind.rawValue] = count
            }
        }
        return normalized
    }

    public func canonicalData() throws -> Data {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        encoder.dateEncodingStrategy = .iso8601
        return try encoder.encode(self)
    }

    public func receiptDigest() throws -> String {
        let data = try canonicalData()
        return SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }

    public static func decodeCanonical(_ data: Data) throws -> PhoneImportReceipt {
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601
        return try decoder.decode(PhoneImportReceipt.self, from: data)
    }

    public func validate(
        expectedSessionID: String,
        expectedManifestDigest: String,
        expectedAudioSHA256: String,
        expectedAudioByteCount: Int64,
        expectedEventsSHA256: String? = nil,
        expectedEventsByteCount: Int64? = nil
    ) throws {
        guard sessionID == expectedSessionID else {
            throw ScarecrowCloudError.receiptMismatch(expected: expectedSessionID, actual: sessionID)
        }
        guard manifestDigest == expectedManifestDigest else {
            throw ScarecrowCloudError.receiptMismatch(expected: expectedManifestDigest, actual: manifestDigest)
        }
        guard audioSHA256 == expectedAudioSHA256 else {
            throw ScarecrowCloudError.receiptMismatch(expected: expectedAudioSHA256, actual: audioSHA256)
        }
        guard audioByteCount == expectedAudioByteCount else {
            throw ScarecrowCloudError.receiptMismatch(expected: "\(expectedAudioByteCount) bytes", actual: "\(audioByteCount) bytes")
        }
        if let expectedEventsSHA256 {
            guard eventsSHA256 == expectedEventsSHA256 else {
                throw ScarecrowCloudError.receiptMismatch(expected: expectedEventsSHA256, actual: eventsSHA256 ?? "nil")
            }
        }
        if let expectedEventsByteCount {
            guard eventsByteCount == expectedEventsByteCount else {
                throw ScarecrowCloudError.receiptMismatch(expected: "\(expectedEventsByteCount) bytes", actual: "\(eventsByteCount.map { "\($0) bytes" } ?? "nil")")
            }
        }
        guard status == "imported" else {
            throw ScarecrowCloudError.invalidRecord("Receipt status is '\(status)', expected 'imported'")
        }
    }
}

public enum ScarecrowOutboxPackageState: String, Codable, CaseIterable, Sendable {
    case queued = "queued"
    case staging = "staging"
    case publishing = "publishing"
    case published = "published"
    case acknowledged = "acknowledged"
    case failed = "failed"
}

public struct ScarecrowOutboxRecord: Codable, Equatable, Sendable, Identifiable {
    public let id: String
    public let sessionID: String
    public let originalSessionID: String?
    public let createdAt: Date
    public let audioFileName: String
    public let audioByteCount: Int64
    public let audioSHA256: String
    public let eventsFileName: String?
    public let eventsByteCount: Int64?
    public let eventsSHA256: String?
    public var manifestDigest: String?
    public var state: ScarecrowOutboxPackageState
    public var lastError: String?
    public var retryCount: Int
    public var updatedAt: Date
    public var isMarkedIncomplete: Bool
    public var failureDisposition: ScarecrowTransferFailureDisposition?
    /// The authenticated Mac pair that owned this package before its first
    /// upload byte. It survives receipt acknowledgement and outbox cleanup, so
    /// a later re-pair can never claim the earlier pair's results. Nil means no
    /// provable owner (for example a legacy journal row).
    public var destinationPairID: String?
    /// Nil distinguishes older rows that cannot prove they were never sent.
    /// New rows record false until a real destination is durably bound before
    /// the first upload attempt.
    public var deliveryAttempted: Bool?

    enum CodingKeys: String, CodingKey {
        case id
        case sessionID = "session_id"
        case originalSessionID = "original_session_id"
        case createdAt = "created_at"
        case audioFileName = "audio_file_name"
        case audioByteCount = "audio_byte_count"
        case audioSHA256 = "audio_sha256"
        case eventsFileName = "events_file_name"
        case eventsByteCount = "events_byte_count"
        case eventsSHA256 = "events_sha256"
        case manifestDigest = "manifest_digest"
        case state
        case lastError = "last_error"
        case retryCount = "retry_count"
        case updatedAt = "updated_at"
        case isMarkedIncomplete = "is_marked_incomplete"
        case failureDisposition = "failure_disposition"
        case destinationPairID = "destination_pair_id"
        case deliveryAttempted = "delivery_attempted"
    }

    public init(
        id: String? = nil,
        sessionID: String,
        originalSessionID: String? = nil,
        createdAt: Date,
        audioFileName: String = "audio.wav",
        audioByteCount: Int64,
        audioSHA256: String,
        eventsFileName: String? = nil,
        eventsByteCount: Int64? = nil,
        eventsSHA256: String? = nil,
        manifestDigest: String? = nil,
        state: ScarecrowOutboxPackageState = .queued,
        lastError: String? = nil,
        retryCount: Int = 0,
        updatedAt: Date = Date(),
        isMarkedIncomplete: Bool = false,
        failureDisposition: ScarecrowTransferFailureDisposition? = nil,
        destinationPairID: String? = nil,
        deliveryAttempted: Bool? = false
    ) {
        self.id = id ?? sessionID
        self.sessionID = sessionID
        self.originalSessionID = originalSessionID
        self.createdAt = createdAt
        self.audioFileName = audioFileName
        self.audioByteCount = audioByteCount
        self.audioSHA256 = audioSHA256
        self.eventsFileName = eventsFileName
        self.eventsByteCount = eventsByteCount
        self.eventsSHA256 = eventsSHA256
        self.manifestDigest = manifestDigest
        self.state = state
        self.lastError = lastError
        self.retryCount = retryCount
        self.updatedAt = updatedAt
        self.isMarkedIncomplete = isMarkedIncomplete
        self.failureDisposition = failureDisposition
        self.destinationPairID = destinationPairID
        self.deliveryAttempted = deliveryAttempted
    }
}
