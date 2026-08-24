import CryptoKit
import Foundation

public enum ScarecrowAudioFormat: String, Codable, CaseIterable, Sendable {
    case wavLPCM16000MonoInt16 = "wav-lpcm-16000-mono-int16-le"
}

public enum ScarecrowEventKind: String, Codable, CaseIterable, Sendable {
    case note = "note"
    case context = "context"
    case task = "task"
    case speakerHint = "speaker_hint"
    case lifecycle = "lifecycle"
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
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        encoder.dateEncodingStrategy = .iso8601

        var lines: [Data] = []
        for event in events {
            let lineData = try encoder.encode(event)
            lines.append(lineData)
        }
        var combined = Data()
        for line in lines {
            combined.append(line)
            combined.append(0x0A)
        }
        return combined
    }

    public static func decodeCanonicalJSONL(_ data: Data) throws -> ScarecrowEventsAsset {
        let decoder = JSONDecoder()
        decoder.dateDecodingStrategy = .iso8601

        guard !data.isEmpty else {
            return ScarecrowEventsAsset(version: version, events: [])
        }

        let string = String(decoding: data, as: UTF8.self)
        var events: [ScarecrowSessionEvent] = []
        let rawLines = string.split(separator: "\n", omittingEmptySubsequences: true)
        for rawLine in rawLines {
            let lineData = Data(rawLine.utf8)
            let event = try decoder.decode(ScarecrowSessionEvent.self, from: lineData)
            events.append(event)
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
        self.eventCounts = eventCounts
        self.status = status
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
}
