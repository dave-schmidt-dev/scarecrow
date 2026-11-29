import Foundation

// MARK: - Capability

public enum ScarecrowVoiceReferenceManagementCapability {
    public static let name = "voice_reference_management_v1"

    public static func isAvailable(in capabilities: Set<String>) -> Bool {
        capabilities.contains(name)
    }
}

// MARK: - Managed Reference Models

public struct ScarecrowManagedReferenceRow: Codable, Identifiable, Equatable, Sendable {
    public let referenceID: String
    public let sourceKind: String
    public let sourceRecordingID: String?
    public let recordingTitle: String?
    /// Canonical source name (`mic` or `sys`); older bridges may send a channel number.
    public let channel: String?
    public let startSeconds: Double?
    public let endSeconds: Double?
    public let durationSeconds: Double?
    public let legacySeconds: Double?
    public let playable: Bool

    public var id: String { referenceID }

    public var isVerified: Bool { sourceKind == "exact" }

    public var sourceLabel: String? {
        switch channel {
        case "mic": return "Microphone"
        case "sys": return "System audio"
        default: return nil
        }
    }

    public var recordingLabel: String {
        guard let recordingTitle, !recordingTitle.isEmpty else { return "Saved voice reference" }
        return recordingTitle
    }

    public var timestampLabel: String? {
        guard let startSeconds, let endSeconds else { return nil }
        return Self.timeRange(startSeconds, endSeconds)
    }

    public init(
        referenceID: String,
        sourceKind: String,
        recordingTitle: String? = nil,
        sourceRecordingID: String? = nil,
        channel: String? = nil,
        startSeconds: Double? = nil,
        endSeconds: Double? = nil,
        durationSeconds: Double? = nil,
        legacySeconds: Double? = nil,
        playable: Bool = true
    ) {
        self.referenceID = referenceID
        self.sourceKind = sourceKind
        self.recordingTitle = recordingTitle
        self.sourceRecordingID = sourceRecordingID
        self.channel = channel
        self.startSeconds = startSeconds
        self.endSeconds = endSeconds
        self.durationSeconds = durationSeconds
        self.legacySeconds = legacySeconds
        self.playable = playable
    }

    enum CodingKeys: String, CodingKey {
        case referenceID = "reference_id"
        case sourceKind = "source_kind"
        case recordingTitle = "recording_title"
        case sourceRecordingID = "source_recording_id"
        case channel
        case startSeconds = "start_seconds"
        case endSeconds = "end_seconds"
        case durationSeconds = "duration_seconds"
        case legacySeconds = "legacy_seconds"
        case playable
    }

    public init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        referenceID = try values.decode(String.self, forKey: .referenceID)
        sourceKind = try values.decode(String.self, forKey: .sourceKind)
        sourceRecordingID = try values.decodeIfPresent(String.self, forKey: .sourceRecordingID)
        recordingTitle = try values.decodeIfPresent(String.self, forKey: .recordingTitle)
        if let text = try? values.decodeIfPresent(String.self, forKey: .channel) {
            channel = text
        } else if let number = try? values.decodeIfPresent(Int.self, forKey: .channel) {
            channel = number == 2 ? "sys" : "mic"
        } else {
            channel = nil
        }
        startSeconds = try values.decodeIfPresent(Double.self, forKey: .startSeconds)
        endSeconds = try values.decodeIfPresent(Double.self, forKey: .endSeconds)
        durationSeconds = try values.decodeIfPresent(Double.self, forKey: .durationSeconds)
        legacySeconds = try values.decodeIfPresent(Double.self, forKey: .legacySeconds)
        playable = try values.decode(Bool.self, forKey: .playable)
    }

    static func timeRange(_ start: Double, _ end: Double) -> String? {
        guard start.isFinite, end.isFinite, start >= 0, end >= start, end <= 359_999 else { return nil }
        return "\(ScarecrowTranscriptBucket.elapsedLabel(start))–\(ScarecrowTranscriptBucket.elapsedLabel(end))"
    }
}

public struct ScarecrowManagedReferencesResponse: Codable, Equatable, Sendable {
    public let schema: String
    public let references: [ScarecrowManagedReferenceRow]
    public let exactSeconds: Double
    public let legacyCount: Int
    public let undoAvailable: Bool

    public static let schemaName = "managed_references_v1"

    public init(
        schema: String = schemaName,
        references: [ScarecrowManagedReferenceRow],
        exactSeconds: Double,
        legacyCount: Int,
        undoAvailable: Bool
    ) {
        self.schema = schema
        self.references = references
        self.exactSeconds = exactSeconds
        self.legacyCount = legacyCount
        self.undoAvailable = undoAvailable
    }

    enum CodingKeys: String, CodingKey {
        case schema
        case references
        case exactSeconds = "exact_seconds"
        case legacyCount = "legacy_count"
        case undoAvailable = "undo_available"
    }
}

// MARK: - Recoverable Deleted Profiles

public struct ScarecrowDeletedPerson: Codable, Identifiable, Equatable, Sendable {
    public let personID: String
    public let displayName: String

    public var id: String { personID }

    public init(personID: String, displayName: String) {
        self.personID = personID
        self.displayName = displayName
    }

    enum CodingKeys: String, CodingKey {
        case personID = "person_id"
        case displayName = "display_name"
    }
}

public struct ScarecrowDeletedPeopleResponse: Codable, Equatable, Sendable {
    public let schema: String
    public let deletedPeople: [ScarecrowDeletedPerson]

    public static let schemaName = "managed_deleted_people_v1"

    public init(schema: String = schemaName, deletedPeople: [ScarecrowDeletedPerson]) {
        self.schema = schema
        self.deletedPeople = deletedPeople
    }

    enum CodingKeys: String, CodingKey {
        case schema
        case deletedPeople = "deleted_people"
    }
}

// MARK: - Change Preview and Apply Results

public struct ScarecrowReferenceChangePreviewResponse: Codable, Equatable, Sendable {
    public let schema: String
    public let previewDigest: String
    public let affectedReferences: Int
    public let affectedPeople: Int
    public let operation: String

    public static let schemaName = "reference_change_preview_v1"

    public init(
        schema: String = schemaName,
        previewDigest: String,
        affectedReferences: Int,
        affectedPeople: Int,
        operation: String
    ) {
        self.schema = schema
        self.previewDigest = previewDigest
        self.affectedReferences = affectedReferences
        self.affectedPeople = affectedPeople
        self.operation = operation
    }

    enum CodingKeys: String, CodingKey {
        case schema
        case previewDigest = "preview_digest"
        case affectedReferences = "affected_references"
        case affectedPeople = "affected_people"
        case operation
    }
}

public struct ScarecrowReferenceChangeResultResponse: Codable, Equatable, Sendable {
    public let schema: String
    public let applied: Bool

    public static let schemaName = "reference_change_result_v1"

    public init(schema: String = schemaName, applied: Bool) {
        self.schema = schema
        self.applied = applied
    }

    enum CodingKeys: String, CodingKey {
        case schema
        case applied
    }
}

public struct ScarecrowManagedPassageBindingResponse: Codable, Equatable, Sendable {
    public let schema: String
    public let recordingID: String
    public let entryID: String
    public let personID: String
    public let revision: Int
    public let sourceDigest: String
    public let projectionDigest: String
    public let bound: Bool

    public static let schemaName = "managed_passage_bind_v1"

    enum CodingKeys: String, CodingKey {
        case schema
        case recordingID = "recording_id"
        case entryID = "entry_id"
        case personID = "person_id"
        case revision
        case sourceDigest = "source_digest"
        case projectionDigest = "projection_digest"
        case bound
    }
}

// MARK: - Managed Recordings and Passages

public struct ScarecrowManagedRecording: Codable, Identifiable, Equatable, Sendable {
    public let recordingID: String
    public let title: String

    public var id: String { recordingID }

    public init(recordingID: String, title: String) {
        self.recordingID = recordingID
        self.title = title
    }

    enum CodingKeys: String, CodingKey {
        case recordingID = "recording_id"
        case title
    }
}

public struct ScarecrowManagedRecordingsResponse: Codable, Equatable, Sendable {
    public let schema: String
    public let recordings: [ScarecrowManagedRecording]
    public let nextCursor: String?
    public let hasMore: Bool

    public static let schemaName = "managed_recordings_v1"

    public init(
        schema: String = schemaName,
        recordings: [ScarecrowManagedRecording],
        nextCursor: String? = nil,
        hasMore: Bool = false
    ) {
        self.schema = schema
        self.recordings = recordings
        self.nextCursor = nextCursor
        self.hasMore = hasMore
    }

    enum CodingKeys: String, CodingKey {
        case schema
        case recordings
        case nextCursor = "next_cursor"
        case hasMore = "has_more"
    }
}

public struct ScarecrowManagedPassage: Codable, Identifiable, Equatable, Sendable {
    public let entryID: String
    public let displayName: String
    public let label: String
    public let status: String
    public let libraryPersonID: String?
    public let expectedRevision: Int

    public var id: String { entryID }

    public init(
        entryID: String,
        displayName: String,
        label: String,
        status: String = "needs_person_binding",
        libraryPersonID: String? = nil,
        expectedRevision: Int = 1
    ) {
        self.entryID = entryID
        self.displayName = displayName
        self.label = label
        self.status = status
        self.libraryPersonID = libraryPersonID
        self.expectedRevision = expectedRevision
    }

    enum CodingKeys: String, CodingKey {
        case entryID = "entry_id"
        case displayName = "display_name"
        case label
        case status
        case libraryPersonID = "library_person_id"
    }

    public init(from decoder: Decoder) throws {
        let values = try decoder.container(keyedBy: CodingKeys.self)
        entryID = try values.decode(String.self, forKey: .entryID)
        displayName = try values.decode(String.self, forKey: .displayName)
        label = try values.decode(String.self, forKey: .label)
        status = try values.decodeIfPresent(String.self, forKey: .status) ?? "needs_person_binding"
        libraryPersonID = try values.decodeIfPresent(String.self, forKey: .libraryPersonID)
        expectedRevision = 0
    }

    public func withRevision(_ revision: Int) -> Self {
        Self(
            entryID: entryID,
            displayName: displayName,
            label: label,
            status: status,
            libraryPersonID: libraryPersonID,
            expectedRevision: revision
        )
    }
}

public struct ScarecrowManagedPassagesResponse: Codable, Equatable, Sendable {
    public let schema: String
    public let recordingID: String
    public let revision: Int
    public let projectionDigest: String
    public let passages: [ScarecrowManagedPassage]
    public let nextCursor: String?
    public let hasMore: Bool

    public static let schemaName = "managed_passages_v1"

    public init(
        schema: String = schemaName,
        recordingID: String,
        revision: Int,
        projectionDigest: String,
        passages: [ScarecrowManagedPassage],
        nextCursor: String? = nil,
        hasMore: Bool = false
    ) {
        self.schema = schema
        self.recordingID = recordingID
        self.revision = revision
        self.projectionDigest = projectionDigest
        self.passages = passages
        self.nextCursor = nextCursor
        self.hasMore = hasMore
    }

    enum CodingKeys: String, CodingKey {
        case schema
        case recordingID = "recording_id"
        case revision
        case projectionDigest = "projection_digest"
        case passages
        case nextCursor = "next_cursor"
        case hasMore = "has_more"
    }
}

// MARK: - Wire Payload Extensions

public extension ScarecrowVoiceWire {
    static func managedReferencesPayload(personID: String) -> [String: Any] {
        ["action": "managed_references", "person_id": personID]
    }

    static func managedDeletedPeoplePayload() -> [String: Any] {
        ["action": "managed_deleted_people"]
    }

    static func managedChangePreviewPayload(
        personID: String,
        operation: String,
        referenceID: String? = nil
    ) -> [String: Any] {
        var payload: [String: Any] = [
            "action": "managed_change_preview",
            "person_id": personID,
            "operation": operation,
        ]
        if let referenceID {
            payload["reference_id"] = referenceID
        }
        return payload
    }

    static func managedChangeApplyPayload(
        personID: String,
        operation: String,
        previewDigest: String,
        confirmed: Bool,
        referenceID: String? = nil
    ) -> [String: Any] {
        var payload: [String: Any] = [
            "action": "managed_change_apply",
            "person_id": personID,
            "operation": operation,
            "preview_digest": previewDigest,
            "confirmed": confirmed,
        ]
        if let referenceID {
            payload["reference_id"] = referenceID
        }
        return payload
    }

    static func managedRecordingsPayload(cursor: String? = nil) -> [String: Any] {
        var payload: [String: Any] = ["action": "managed_recordings"]
        if let cursor { payload["cursor"] = cursor }
        return payload
    }

    static func managedPassagesPayload(recordingID: String, cursor: String? = nil) -> [String: Any] {
        var payload: [String: Any] = ["action": "managed_passages", "recording_id": recordingID]
        if let cursor { payload["cursor"] = cursor }
        return payload
    }

    static func managedBindPassagePayload(
        recordingID: String,
        entryID: String,
        personID: String,
        expectedRevision: Int,
        confirmed: Bool
    ) -> [String: Any] {
        [
            "action": "managed_bind_passage",
            "recording_id": recordingID,
            "entry_id": entryID,
            "person_id": personID,
            "expected_revision": expectedRevision,
            "confirmed": confirmed,
        ]
    }


    static func referenceOpenPayload(personID: String, referenceID: String) -> [String: Any] {
        ["person_id": personID, "reference_id": referenceID]
    }
}
