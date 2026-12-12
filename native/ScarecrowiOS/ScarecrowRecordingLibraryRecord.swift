import Foundation

/// Why a row is quarantined. Rows written before reasons were persisted
/// decode as nil.
public enum ScarecrowRecordingQuarantineReason: String, Codable, Equatable, Sendable {
    /// The paired Mac durably rejected the package content.
    case macRejected = "mac-rejected"
    /// Local asset or sidecar metadata conflicts with the library row.
    case metadataConflict = "metadata-conflict"
}

/// Immutable recording identity and asset facts plus user-editable metadata.
///
/// The library owns its audio copy. Outbox staging may be removed after an
/// exact receipt without changing the library row or its iPhone asset.
public struct ScarecrowRecordingLibraryRecord: Codable, Equatable, Identifiable, Sendable {
    public let id: String
    public let sessionID: String
    public let createdAt: Date
    public let audioFileName: String
    public let audioByteCount: Int64
    public let audioSHA256: String
    /// The library-owned canonical event sidecar. A nil triplet is a legacy
    /// audio-only row; a non-nil triplet is an asset delivery must verify.
    public var eventsFileName: String?
    public var eventsByteCount: Int64?
    public var eventsSHA256: String?
    /// Prior sidecar identity retained when a legacy row gets a derived revision.
    public var originalEventsFileName: String?
    public var originalEventsByteCount: Int64?
    public var originalEventsSHA256: String?
    /// Relative path of the active derived revision, if one was promoted.
    public var derivedEventsFileName: String?
    public var displayTitle: String?
    public var details: String?
    public var hasVerifiedIPhoneAsset: Bool
    public var hasVerifiedMacAsset: Bool
    /// One-shot proof that a newly committed local recording has not been sent.
    public var firstSendEligible: Bool
    public var transferState: ScarecrowRecordingTransferState
    public var lastTransferError: String?
    public var isIncomplete: Bool
    public var isQuarantined: Bool
    public var quarantineReason: ScarecrowRecordingQuarantineReason?
    /// A transient filesystem condition, distinct from a permanent content or
    /// metadata conflict in `isQuarantined`.
    public var isEventSidecarUnavailable: Bool
    public var updatedAt: Date

    public init(
        sessionID: String,
        createdAt: Date,
        audioFileName: String = "audio.wav",
        audioByteCount: Int64,
        audioSHA256: String,
        eventsFileName: String? = nil,
        eventsByteCount: Int64? = nil,
        eventsSHA256: String? = nil,
        originalEventsFileName: String? = nil,
        originalEventsByteCount: Int64? = nil,
        originalEventsSHA256: String? = nil,
        derivedEventsFileName: String? = nil,
        displayTitle: String? = nil,
        details: String? = nil,
        hasVerifiedIPhoneAsset: Bool,
        hasVerifiedMacAsset: Bool = false,
        firstSendEligible: Bool = false,
        transferState: ScarecrowRecordingTransferState = .waiting,
        lastTransferError: String? = nil,
        isIncomplete: Bool = false,
        isQuarantined: Bool = false,
        quarantineReason: ScarecrowRecordingQuarantineReason? = nil,
        isEventSidecarUnavailable: Bool = false,
        updatedAt: Date = Date()
    ) {
        id = sessionID
        self.sessionID = sessionID
        self.createdAt = createdAt
        self.audioFileName = audioFileName
        self.audioByteCount = audioByteCount
        self.audioSHA256 = audioSHA256
        self.eventsFileName = eventsFileName
        self.eventsByteCount = eventsByteCount
        self.eventsSHA256 = eventsSHA256
        self.originalEventsFileName = originalEventsFileName
        self.originalEventsByteCount = originalEventsByteCount
        self.originalEventsSHA256 = originalEventsSHA256
        self.derivedEventsFileName = derivedEventsFileName
        self.displayTitle = displayTitle
        self.details = details
        self.hasVerifiedIPhoneAsset = hasVerifiedIPhoneAsset
        self.hasVerifiedMacAsset = hasVerifiedMacAsset
        self.firstSendEligible = firstSendEligible
        self.transferState = transferState
        self.lastTransferError = lastTransferError
        self.isIncomplete = isIncomplete
        self.isQuarantined = isQuarantined
        self.quarantineReason = quarantineReason
        self.isEventSidecarUnavailable = isEventSidecarUnavailable
        self.updatedAt = updatedAt
    }

    private enum CodingKeys: String, CodingKey {
        case id, sessionID, createdAt, audioFileName, audioByteCount, audioSHA256
        case eventsFileName, eventsByteCount, eventsSHA256
        case originalEventsFileName, originalEventsByteCount, originalEventsSHA256, derivedEventsFileName
        case displayTitle, details, hasVerifiedIPhoneAsset, hasVerifiedMacAsset, firstSendEligible
        case transferState, lastTransferError, isIncomplete, isQuarantined, quarantineReason
        case isEventSidecarUnavailable, updatedAt
    }

    public init(from decoder: Decoder) throws {
        let container = try decoder.container(keyedBy: CodingKeys.self)
        id = try container.decode(String.self, forKey: .id)
        sessionID = try container.decode(String.self, forKey: .sessionID)
        createdAt = try container.decode(Date.self, forKey: .createdAt)
        audioFileName = try container.decode(String.self, forKey: .audioFileName)
        audioByteCount = try container.decode(Int64.self, forKey: .audioByteCount)
        audioSHA256 = try container.decode(String.self, forKey: .audioSHA256)
        eventsFileName = try container.decodeIfPresent(String.self, forKey: .eventsFileName)
        eventsByteCount = try container.decodeIfPresent(Int64.self, forKey: .eventsByteCount)
        eventsSHA256 = try container.decodeIfPresent(String.self, forKey: .eventsSHA256)
        originalEventsFileName = try container.decodeIfPresent(String.self, forKey: .originalEventsFileName)
        originalEventsByteCount = try container.decodeIfPresent(Int64.self, forKey: .originalEventsByteCount)
        originalEventsSHA256 = try container.decodeIfPresent(String.self, forKey: .originalEventsSHA256)
        derivedEventsFileName = try container.decodeIfPresent(String.self, forKey: .derivedEventsFileName)
        displayTitle = try container.decodeIfPresent(String.self, forKey: .displayTitle)
        details = try container.decodeIfPresent(String.self, forKey: .details)
        hasVerifiedIPhoneAsset = try container.decode(Bool.self, forKey: .hasVerifiedIPhoneAsset)
        hasVerifiedMacAsset = try container.decode(Bool.self, forKey: .hasVerifiedMacAsset)
        firstSendEligible = try container.decodeIfPresent(Bool.self, forKey: .firstSendEligible) ?? false
        transferState = try container.decode(ScarecrowRecordingTransferState.self, forKey: .transferState)
        lastTransferError = try container.decodeIfPresent(String.self, forKey: .lastTransferError)
        isIncomplete = try container.decode(Bool.self, forKey: .isIncomplete)
        isQuarantined = try container.decode(Bool.self, forKey: .isQuarantined)
        quarantineReason = try container.decodeIfPresent(
            ScarecrowRecordingQuarantineReason.self, forKey: .quarantineReason)
        isEventSidecarUnavailable = try container.decodeIfPresent(Bool.self, forKey: .isEventSidecarUnavailable) ?? false
        updatedAt = try container.decode(Date.self, forKey: .updatedAt)
    }

    /// A missing outbox cannot itself establish that this is a first send.
    var canRebuildFirstSend: Bool {
        firstSendEligible && hasVerifiedIPhoneAsset && !hasVerifiedMacAsset &&
            !isIncomplete && !isQuarantined
    }

    mutating func quarantine(_ reason: ScarecrowRecordingQuarantineReason) {
        firstSendEligible = false
        isQuarantined = true
        quarantineReason = reason
    }

    var hasValidDerivedEventsFileName: Bool {
        guard let derivedEventsFileName else { return true }
        return derivedEventsFileName == "RecoveryRevisions/recovered-\(audioSHA256).jsonl"
    }
}
