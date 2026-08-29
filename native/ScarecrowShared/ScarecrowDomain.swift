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
        isMarkedIncomplete: Bool = false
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
    }
}
