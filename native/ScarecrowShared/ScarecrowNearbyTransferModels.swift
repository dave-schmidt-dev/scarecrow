import Foundation

public struct ScarecrowNearbyPackageHeader: Codable, Equatable, Sendable {
    public let sessionID: String
    public let createdAt: Date
    public let manifestDigest: String
    public let audioSHA256: String
    public let audioBytes: Int64
    public let eventsSHA256: String?
    public let eventsBytes: Int64?

    public init(record: ScarecrowOutboxRecord) throws {
        guard let manifestDigest = record.manifestDigest,
              record.audioByteCount > 0,
              record.audioByteCount <= ScarecrowNearbyConstants.maximumAudioBytes else {
            throw ScarecrowNearbyError.integrityMismatch
        }
        self.sessionID = record.sessionID
        self.createdAt = record.createdAt
        self.manifestDigest = manifestDigest
        self.audioSHA256 = record.audioSHA256
        self.audioBytes = record.audioByteCount
        self.eventsSHA256 = record.eventsSHA256
        self.eventsBytes = record.eventsByteCount
        try validate()
    }

    public func validate() throws {
        _ = try ScarecrowCanonicalSessionID.validate(sessionID)
        guard Self.isSHA256(manifestDigest), Self.isSHA256(audioSHA256),
              audioBytes > 0, audioBytes <= ScarecrowNearbyConstants.maximumAudioBytes else {
            throw ScarecrowNearbyError.integrityMismatch
        }
        switch (eventsSHA256, eventsBytes) {
        case (nil, nil): break
        case let (.some(digest), .some(bytes)):
            guard Self.isSHA256(digest), bytes > 0,
                  bytes <= ScarecrowNearbyConstants.maximumEventsBytes,
                  audioBytes <= ScarecrowNearbyConstants.maximumPackageBytes - bytes else {
                throw ScarecrowNearbyError.integrityMismatch
            }
        default:
            throw ScarecrowNearbyError.integrityMismatch
        }
    }

    private static func isSHA256(_ value: String) -> Bool { ScarecrowHex.isLowercaseSHA256(value) }
}

public struct ScarecrowNearbyReceiptEnvelope: Codable, Equatable, Sendable {
    public let sessionID: String
    public let receiptDigest: String
    public let receipt: Data

    public init(sessionID: String, receiptDigest: String, receipt: Data) {
        self.sessionID = sessionID
        self.receiptDigest = receiptDigest
        self.receipt = receipt
    }
}

public struct ScarecrowNearbyFailureEnvelope: Codable, Equatable, Sendable {
    public let sessionID: String
    public let disposition: ScarecrowTransferFailureDisposition
    public let message: String

    public init(
        sessionID: String,
        disposition: ScarecrowTransferFailureDisposition,
        message: String
    ) {
        self.sessionID = sessionID
        self.disposition = disposition
        self.message = message
    }
}

public struct ScarecrowNearbyTransferEnd: Codable, Equatable, Sendable {
    public let sessionID: String
    public let frameCount: Int
    public let audioBytes: Int64
    public let eventsBytes: Int64?

    public init(sessionID: String, frameCount: Int, audioBytes: Int64, eventsBytes: Int64?) {
        self.sessionID = sessionID
        self.frameCount = frameCount
        self.audioBytes = audioBytes
        self.eventsBytes = eventsBytes
    }

    public func validate(against header: ScarecrowNearbyPackageHeader, nextSequence: Int) throws {
        _ = try ScarecrowCanonicalSessionID.validate(sessionID)
        guard sessionID == header.sessionID,
              frameCount == nextSequence,
              frameCount > 2,
              frameCount <= ScarecrowNearbyConstants.maximumTransferFrames,
              audioBytes == header.audioBytes,
              eventsBytes == header.eventsBytes else {
            throw ScarecrowNearbyError.integrityMismatch
        }
    }
}

public extension PhoneImportReceipt {
    static func validateExact(
        data: Data,
        claimedDigest: String,
        record: ScarecrowOutboxRecord,
        expectedSessionID: String? = nil
    ) throws -> PhoneImportReceipt {
        let receipt = try decodeCanonical(data)
        let actualDigest = try receipt.receiptDigest()
        guard actualDigest == claimedDigest else {
            throw ScarecrowNearbyError.receiptInvalid("digest mismatch")
        }
        guard let manifestDigest = record.manifestDigest else {
            throw ScarecrowNearbyError.receiptInvalid("missing journaled manifest digest")
        }
        try receipt.validate(
            expectedSessionID: expectedSessionID ?? record.sessionID,
            expectedManifestDigest: manifestDigest,
            expectedAudioSHA256: record.audioSHA256,
            expectedAudioByteCount: record.audioByteCount,
            expectedEventsSHA256: record.eventsSHA256,
            expectedEventsByteCount: record.eventsByteCount)
        return receipt
    }
}
