import CryptoKit
import Foundation

/// Versioned Mac results returned to the phone over the authenticated nearby
/// channel. The snapshot is derived evidence only: summary text plus speaker
/// labels keyed by original phone transcript event ID. The phone's audio, transcript,
/// receipt and user metadata are never part of it.
public enum ScarecrowNearbyResultsVersion {
    public static let version = 1
    /// Total canonical content bytes accepted from one peer.
    public static let maximumContentBytes = 8 * 1024 * 1024
    public static let maximumSummaryBytes = 256 * 1024
    public static let maximumLabels = 20_000
    public static let maximumIdentifierBytes = 128
    public static let maximumChunks = 32
    /// Largest revision we accept. The archive revision is bounded far below
    /// this; the limit keeps arithmetic and persistence honest.
    public static let maximumRevision = 1_000_000_000
}

public enum ScarecrowNearbyResultError: Error, Equatable, LocalizedError, Sendable {
    case invalidResult(String)
    case revisionConflict(Int)
    case notFound
    case notReady
    case unsupported
    case retry
    case busy

    public var errorDescription: String? {
        switch self {
        case .invalidResult(let message): return "Invalid nearby result: \(message)"
        case .revisionConflict(let revision): return "Mac results revision \(revision) conflicts with the saved result."
        case .notFound: return "No Mac results are available for this recording."
        case .notReady: return "This Mac has no finished results yet."
        case .unsupported: return "This Mac does not support saved results."
        case .retry: return "The Mac could not prepare results yet."
        case .busy: return "Another result request is already in progress."
        }
    }
}

public struct ScarecrowNearbyResultSource: Codable, Equatable, Sendable {
    public let pairID: String
    public let sessionID: String
    public let manifestDigest: String

    enum CodingKeys: String, CodingKey {
        case pairID = "pair_id"
        case sessionID = "session_id"
        case manifestDigest = "manifest_digest"
    }

    public init(pairID: String, sessionID: String, manifestDigest: String) throws {
        guard Self.isIdentifier(pairID),
              (try? ScarecrowCanonicalSessionID.validate(sessionID)) != nil,
              ScarecrowHex.isLowercaseSHA256(manifestDigest) else {
            throw ScarecrowNearbyResultError.invalidResult("invalid result source identity")
        }
        self.pairID = pairID
        self.sessionID = sessionID
        self.manifestDigest = manifestDigest
    }

    public init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        try self.init(
            pairID: container.decode(String.self, forKey: .pairID),
            sessionID: container.decode(String.self, forKey: .sessionID),
            manifestDigest: container.decode(String.self, forKey: .manifestDigest))
    }

    private static func isIdentifier(_ value: String) -> Bool {
        guard !value.isEmpty, value.utf8.count <= ScarecrowNearbyResultsVersion.maximumIdentifierBytes else {
            return false
        }
        return value.unicodeScalars.allSatisfy { scalar in
            scalar.isASCII && (
                CharacterSet.alphanumerics.contains(scalar) ||
                scalar == "-" || scalar == "_" || scalar == ".")
        }
    }
}

/// A confirmed human name and an anonymous recording-local speaker are
/// different wire shapes on purpose. Consumers must not present a local ID as
/// a person, and no inferred name or voice profile crosses this boundary.
public enum ScarecrowNearbyResultSpeaker: Equatable, Sendable {
    case confirmed(name: String)
    case recordingLocal(id: String)

    public var confirmedName: String? {
        if case .confirmed(let name) = self { return name }
        return nil
    }

    public var localID: String? {
        if case .recordingLocal(let id) = self { return id }
        return nil
    }
}

extension ScarecrowNearbyResultSpeaker: Codable {
    private enum CodingKeys: String, CodingKey {
        case kind
        case name
        case id
    }

    private enum Kind: String, Codable {
        case confirmed
        case recordingLocal = "recording-local"
    }

    public init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        switch try container.decode(Kind.self, forKey: .kind) {
        case .confirmed:
            let name = try container.decode(String.self, forKey: .name)
            try Self.validate(name, field: "confirmed name")
            self = .confirmed(name: name)
        case .recordingLocal:
            let id = try container.decode(String.self, forKey: .id)
            try Self.validate(id, field: "recording-local ID")
            self = .recordingLocal(id: id)
        }
    }

    public func encode(to encoder: Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        switch self {
        case .confirmed(let name):
            try container.encode(Kind.confirmed, forKey: .kind)
            try container.encode(name, forKey: .name)
        case .recordingLocal(let id):
            try container.encode(Kind.recordingLocal, forKey: .kind)
            try container.encode(id, forKey: .id)
        }
    }

    static func validate(_ value: String, field: String) throws {
        guard !value.isEmpty,
              value.utf8.count <= ScarecrowNearbyResultsVersion.maximumIdentifierBytes,
              !value.unicodeScalars.contains(where: { CharacterSet.controlCharacters.contains($0) }) else {
            throw ScarecrowNearbyResultError.invalidResult("invalid \(field)")
        }
    }
}

public struct ScarecrowNearbyResultLabel: Codable, Equatable, Sendable {
    /// Original phone transcript event ID, not a generated Mac archive line ID.
    public let entryID: String
    public let speaker: ScarecrowNearbyResultSpeaker

    enum CodingKeys: String, CodingKey {
        case entryID = "entry_id"
        case speaker
    }

    public init(entryID: String, speaker: ScarecrowNearbyResultSpeaker) throws {
        guard !entryID.isEmpty,
              entryID.utf8.count <= ScarecrowNearbyResultsVersion.maximumIdentifierBytes,
              !entryID.unicodeScalars.contains(where: { CharacterSet.controlCharacters.contains($0) }) else {
            throw ScarecrowNearbyResultError.invalidResult("invalid label entry identity")
        }
        switch speaker {
        case .confirmed(let name):
            try ScarecrowNearbyResultSpeaker.validate(name, field: "confirmed name")
        case .recordingLocal(let id):
            try ScarecrowNearbyResultSpeaker.validate(id, field: "recording-local ID")
        }
        self.entryID = entryID
        self.speaker = speaker
    }

    public init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        try self.init(
            entryID: container.decode(String.self, forKey: .entryID),
            speaker: container.decode(ScarecrowNearbyResultSpeaker.self, forKey: .speaker))
    }
}

public enum ScarecrowNearbyResultSummaryCurrency: String, Codable, Equatable, Sendable {
    case current
    case stale
}

public struct ScarecrowNearbyResultSummary: Codable, Equatable, Sendable {
    public let text: String
    public let currency: ScarecrowNearbyResultSummaryCurrency

    enum CodingKeys: String, CodingKey {
        case text
        case currency
    }

    public init(text: String, currency: ScarecrowNearbyResultSummaryCurrency) {
        self.text = text
        self.currency = currency
    }
}

/// One immutable derived result. A newer revision replaces every earlier
/// derived field, including withdrawn summaries and removed labels.
public struct ScarecrowNearbyResultContent: Codable, Equatable, Sendable {
    public let version: Int
    public let source: ScarecrowNearbyResultSource
    public let summary: ScarecrowNearbyResultSummary?
    public let labels: [ScarecrowNearbyResultLabel]

    enum CodingKeys: String, CodingKey {
        case version = "v"
        case source
        case summary
        case labels
    }

    public init(
        source: ScarecrowNearbyResultSource,
        summary: ScarecrowNearbyResultSummary?,
        labels: [ScarecrowNearbyResultLabel]
    ) throws {
        var seen = Set<String>()
        for label in labels {
            guard seen.insert(label.entryID).inserted else {
                throw ScarecrowNearbyResultError.invalidResult("duplicate label identity")
            }
        }
        let sorted = labels.sorted { $0.entryID < $1.entryID }
        guard sorted == labels else {
            throw ScarecrowNearbyResultError.invalidResult("labels are not in canonical order")
        }
        if let summary {
            guard !summary.text.isEmpty,
                  summary.text.utf8.count <= ScarecrowNearbyResultsVersion.maximumSummaryBytes,
                  !summary.text.unicodeScalars.contains("\u{0}") else {
                throw ScarecrowNearbyResultError.invalidResult("invalid summary text")
            }
        }
        guard labels.count <= ScarecrowNearbyResultsVersion.maximumLabels else {
            throw ScarecrowNearbyResultError.invalidResult("too many labels")
        }
        self.version = ScarecrowNearbyResultsVersion.version
        self.source = source
        self.summary = summary
        self.labels = labels
    }

    public init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        let version = try container.decode(Int.self, forKey: .version)
        guard version == ScarecrowNearbyResultsVersion.version else {
            throw ScarecrowNearbyResultError.invalidResult("unsupported result version")
        }
        try self.init(
            source: container.decode(ScarecrowNearbyResultSource.self, forKey: .source),
            summary: container.decodeIfPresent(ScarecrowNearbyResultSummary.self, forKey: .summary),
            labels: container.decode([ScarecrowNearbyResultLabel].self, forKey: .labels))
    }

    public func canonicalData() throws -> Data {
        let data = try Self.canonicalEncoder().encode(self)
        guard data.count <= ScarecrowNearbyResultsVersion.maximumContentBytes else {
            throw ScarecrowNearbyResultError.invalidResult("result content exceeds the byte limit")
        }
        return data
    }

    public func contentDigest() throws -> String {
        Self.sha256(try canonicalData())
    }

    public static func decodeCanonical(_ data: Data) throws -> ScarecrowNearbyResultContent {
        guard data.count <= ScarecrowNearbyResultsVersion.maximumContentBytes else {
            throw ScarecrowNearbyResultError.invalidResult("result content exceeds the byte limit")
        }
        let content = try JSONDecoder().decode(ScarecrowNearbyResultContent.self, from: data)
        guard try content.canonicalData() == data else {
            throw ScarecrowNearbyResultError.invalidResult("result content is not canonical")
        }
        return content
    }

    public static func canonicalEncoder() -> JSONEncoder {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        return encoder
    }

    public static func sha256(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }
}
