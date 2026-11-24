import Foundation

public struct ScarecrowNearbyResultQuery: Codable, Equatable, Sendable {
    public let version: Int
    public let source: ScarecrowNearbyResultSource

    enum CodingKeys: String, CodingKey {
        case version = "v"
        case source
    }

    public init(source: ScarecrowNearbyResultSource) {
        self.version = ScarecrowNearbyResultsVersion.version
        self.source = source
    }

    public init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        let version = try container.decode(Int.self, forKey: .version)
        guard version == ScarecrowNearbyResultsVersion.version else {
            throw ScarecrowNearbyResultError.invalidResult("unsupported result query version")
        }
        self.version = version
        self.source = try container.decode(ScarecrowNearbyResultSource.self, forKey: .source)
    }
}

public struct ScarecrowNearbyResultHeader: Codable, Equatable, Sendable {
    public let version: Int
    public let revision: Int
    public let contentDigest: String
    public let contentBytes: Int
    public let chunkCount: Int
    public let source: ScarecrowNearbyResultSource

    enum CodingKeys: String, CodingKey {
        case version = "v"
        case revision
        case contentDigest = "content_digest"
        case contentBytes = "content_bytes"
        case chunkCount = "chunk_count"
        case source
    }

    public init(
        revision: Int,
        contentDigest: String,
        contentBytes: Int,
        chunkCount: Int,
        source: ScarecrowNearbyResultSource
    ) throws {
        try Self.validate(
            revision: revision,
            contentDigest: contentDigest,
            contentBytes: contentBytes,
            chunkCount: chunkCount)
        self.version = ScarecrowNearbyResultsVersion.version
        self.revision = revision
        self.contentDigest = contentDigest
        self.contentBytes = contentBytes
        self.chunkCount = chunkCount
        self.source = source
    }

    public init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        let version = try container.decode(Int.self, forKey: .version)
        guard version == ScarecrowNearbyResultsVersion.version else {
            throw ScarecrowNearbyResultError.invalidResult("unsupported result header version")
        }
        let revision = try container.decode(Int.self, forKey: .revision)
        let contentDigest = try container.decode(String.self, forKey: .contentDigest)
        let contentBytes = try container.decode(Int.self, forKey: .contentBytes)
        let chunkCount = try container.decode(Int.self, forKey: .chunkCount)
        try Self.validate(
            revision: revision,
            contentDigest: contentDigest,
            contentBytes: contentBytes,
            chunkCount: chunkCount)
        self.version = version
        self.revision = revision
        self.contentDigest = contentDigest
        self.contentBytes = contentBytes
        self.chunkCount = chunkCount
        self.source = try container.decode(ScarecrowNearbyResultSource.self, forKey: .source)
    }

    private static func validate(
        revision: Int,
        contentDigest: String,
        contentBytes: Int,
        chunkCount: Int
    ) throws {
        guard 1 ... ScarecrowNearbyResultsVersion.maximumRevision ~= revision,
              ScarecrowHex.isLowercaseSHA256(contentDigest),
              1 ... ScarecrowNearbyResultsVersion.maximumContentBytes ~= contentBytes,
              1 ... ScarecrowNearbyResultsVersion.maximumChunks ~= chunkCount else {
            throw ScarecrowNearbyResultError.invalidResult("invalid result header")
        }
        let maximumPayload = ScarecrowNearbyConstants.maximumPayloadBytes
        let expectedChunks = (contentBytes + maximumPayload - 1) / maximumPayload
        guard expectedChunks == chunkCount,
              contentBytes <= chunkCount * maximumPayload else {
            throw ScarecrowNearbyResultError.invalidResult("result chunk count does not match its bytes")
        }
    }
}

public enum ScarecrowNearbyResultUnavailableReason: String, Codable, Equatable, Sendable {
    case notFound = "not-found"
    case notReady = "not-ready"
    case unsupported
    case retry
}

public struct ScarecrowNearbyResultUnavailable: Codable, Equatable, Sendable {
    public let version: Int
    public let reason: ScarecrowNearbyResultUnavailableReason
    public let message: String

    enum CodingKeys: String, CodingKey {
        case version = "v"
        case reason
        case message
    }

    public init(reason: ScarecrowNearbyResultUnavailableReason, message: String) {
        self.version = ScarecrowNearbyResultsVersion.version
        self.reason = reason
        self.message = String(message.prefix(512))
    }
}

/// One complete result ready to cross the nearby channel: a header plus its
/// bounded canonical-content chunks.
public struct ScarecrowNearbyResultPayload: Equatable, Sendable {
    public let header: ScarecrowNearbyResultHeader
    public let chunks: [Data]

    public init(content: ScarecrowNearbyResultContent, revision: Int) throws {
        let data = try content.canonicalData()
        let digest = ScarecrowNearbyResultContent.sha256(data)
        var chunks: [Data] = []
        var offset = 0
        let chunkSize = ScarecrowNearbyConstants.maximumPayloadBytes
        while offset < data.count {
            let end = min(offset + chunkSize, data.count)
            chunks.append(data.subdata(in: offset ..< end))
            offset = end
        }
        guard !chunks.isEmpty, chunks.count <= ScarecrowNearbyResultsVersion.maximumChunks else {
            throw ScarecrowNearbyResultError.invalidResult("result content has no bounded chunks")
        }
        self.header = try ScarecrowNearbyResultHeader(
            revision: revision,
            contentDigest: digest,
            contentBytes: data.count,
            chunkCount: chunks.count,
            source: content.source)
        self.chunks = chunks
    }

    init(header: ScarecrowNearbyResultHeader, chunks: [Data]) {
        self.header = header
        self.chunks = chunks
    }
}

/// Canonical frame sequence for one result exchange. The header is sequence 2
/// after the authenticated hello (0) and result query (1); chunks follow.
public enum ScarecrowNearbyResultExchange {
    public static func frames(
        for payload: ScarecrowNearbyResultPayload,
        startingSequence: Int = 2
    ) throws -> [ScarecrowNearbyFrame] {
        guard startingSequence >= 1 else {
            throw ScarecrowNearbyResultError.invalidResult("invalid result frame start")
        }
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        var frames = [
            try ScarecrowNearbyFrame(
                kind: .resultSnapshot,
                sequence: startingSequence,
                payload: try encoder.encode(payload.header)),
        ]
        var sequence = startingSequence
        for chunk in payload.chunks {
            sequence += 1
            guard sequence < ScarecrowNearbyConstants.maximumTransferFrames else {
                throw ScarecrowNearbyResultError.invalidResult("too many result frames")
            }
            frames.append(
                try ScarecrowNearbyFrame(kind: .resultChunk, sequence: sequence, payload: chunk))
        }
        return frames
    }

    public static func unavailable(
        _ reason: ScarecrowNearbyResultUnavailableReason,
        message: String,
        sequence: Int = 2
    ) throws -> ScarecrowNearbyFrame {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        return try ScarecrowNearbyFrame(
            kind: .resultUnavailable,
            sequence: sequence,
            payload: try encoder.encode(
                ScarecrowNearbyResultUnavailable(reason: reason, message: message)))
    }
}

/// Reassembles the header plus its chunks and publishes only after the full
/// canonical content verifies. Intermediate bytes never escape this value.
public struct ScarecrowNearbyResultAssembler: Sendable {
    public let header: ScarecrowNearbyResultHeader
    private var data = Data()
    private var receivedChunks = 0

    public init(header: ScarecrowNearbyResultHeader) {
        self.header = header
        data.reserveCapacity(min(header.contentBytes, ScarecrowNearbyConstants.maximumPayloadBytes))
    }

    public var isComplete: Bool { receivedChunks == header.chunkCount }

    public mutating func append(_ chunk: Data) throws {
        guard !isComplete,
              !chunk.isEmpty,
              chunk.count <= ScarecrowNearbyConstants.maximumPayloadBytes,
              receivedChunks < header.chunkCount,
              data.count <= header.contentBytes - chunk.count else {
            throw ScarecrowNearbyResultError.invalidResult("invalid result chunk")
        }
        data.append(chunk)
        receivedChunks += 1
    }

    public func finish() throws -> ScarecrowNearbyResultContent {
        guard isComplete,
              data.count == header.contentBytes,
              ScarecrowNearbyResultContent.sha256(data) == header.contentDigest else {
            throw ScarecrowNearbyResultError.invalidResult("result content did not verify")
        }
        let content = try ScarecrowNearbyResultContent.decodeCanonical(data)
        guard content.source == header.source else {
            throw ScarecrowNearbyResultError.invalidResult("result source identity changed")
        }
        return content
    }
}

public struct ScarecrowNearbyResultSnapshot: Equatable, Sendable {
    public let revision: Int
    public let contentDigest: String
    public let content: ScarecrowNearbyResultContent

    public init(revision: Int, contentDigest: String, content: ScarecrowNearbyResultContent) {
        self.revision = revision
        self.contentDigest = contentDigest
        self.content = content
    }

    public init(header: ScarecrowNearbyResultHeader, content: ScarecrowNearbyResultContent) {
        self.init(
            revision: header.revision,
            contentDigest: header.contentDigest,
            content: content)
    }
}

public enum ScarecrowNearbyResultRevisionDecision: Equatable, Sendable {
    /// The incoming revision is newer and replaces the stored result.
    case accept
    /// Same revision and same content: harmless replay.
    case duplicate
    /// The incoming revision is older: ignore it.
    case stale
}

/// The rule each consumer applies to an incoming snapshot. Equal revisions with
/// different content fail closed instead of guessing which one is canonical.
public enum ScarecrowNearbyResultRevisionPolicy {
    public static func decide(
        storedRevision: Int?,
        storedContentDigest: String?,
        incoming: ScarecrowNearbyResultSnapshot
    ) throws -> ScarecrowNearbyResultRevisionDecision {
        guard 1 ... ScarecrowNearbyResultsVersion.maximumRevision ~= incoming.revision else {
            throw ScarecrowNearbyResultError.invalidResult("invalid result revision")
        }
        guard let storedRevision else { return .accept }
        guard 1 ... ScarecrowNearbyResultsVersion.maximumRevision ~= storedRevision else {
            throw ScarecrowNearbyResultError.invalidResult("invalid stored result revision")
        }
        if incoming.revision < storedRevision { return .stale }
        if incoming.revision > storedRevision { return .accept }
        guard let storedContentDigest, ScarecrowHex.isLowercaseSHA256(storedContentDigest) else {
            throw ScarecrowNearbyResultError.invalidResult("stored result digest is invalid")
        }
        guard storedContentDigest == incoming.contentDigest else {
            throw ScarecrowNearbyResultError.revisionConflict(incoming.revision)
        }
        return .duplicate
    }
}
