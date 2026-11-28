import Foundation
import ScarecrowShared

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
    public let recordingTitle: String?
    public let channel: Int?
    public let startSeconds: Double?
    public let endSeconds: Double?
    public let durationSeconds: Double?
    public let legacySeconds: Double?
    public let playable: Bool

    public var id: String { referenceID }

    public init(
        referenceID: String,
        sourceKind: String,
        recordingTitle: String? = nil,
        channel: Int? = nil,
        startSeconds: Double? = nil,
        endSeconds: Double? = nil,
        durationSeconds: Double? = nil,
        legacySeconds: Double? = nil,
        playable: Bool = true
    ) {
        self.referenceID = referenceID
        self.sourceKind = sourceKind
        self.recordingTitle = recordingTitle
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
        case channel
        case startSeconds = "start_seconds"
        case endSeconds = "end_seconds"
        case durationSeconds = "duration_seconds"
        case legacySeconds = "legacy_seconds"
        case playable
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

// MARK: - Enrollment Types

public struct ScarecrowEnrollmentItem: Codable, Equatable, Sendable, Hashable {
    public let recordingID: String
    public let entryID: String

    public init(recordingID: String, entryID: String) {
        self.recordingID = recordingID
        self.entryID = entryID
    }

    enum CodingKeys: String, CodingKey {
        case recordingID = "recording_id"
        case entryID = "entry_id"
    }
}

public struct ScarecrowEnrollmentCounts: Codable, Equatable, Sendable {
    public let correct: Double
    public let wrong: Double
    public let rejected: Double

    public init(correct: Double = 0, wrong: Double = 0, rejected: Double = 0) {
        self.correct = correct
        self.wrong = wrong
        self.rejected = rejected
    }

    enum CodingKeys: String, CodingKey {
        case correct, wrong, rejected
    }
}

public struct ScarecrowManagedEnrollmentPreviewResponse: Codable, Equatable, Sendable {
    public let schema: String
    public let previewDigest: String?
    private let serverCanApply: Bool
    public var canApply: Bool {
        serverCanApply && (previewDigest.map(ScarecrowHex.isLowercaseSHA256) ?? false)
    }
    public var hasScore: Bool { previewDigest != nil }
    public let reason: String?
    public let conflicts: [String]
    public let before: ScarecrowEnrollmentCounts
    public let after: ScarecrowEnrollmentCounts
    public let modelCompatibility: String?

    public static let schemaName = "managed_enrollment_preview_v1"

    public init(
        schema: String = schemaName,
        previewDigest: String?,
        canApply: Bool,
        reason: String? = nil,
        conflicts: [String] = [],
        before: ScarecrowEnrollmentCounts,
        after: ScarecrowEnrollmentCounts,
        modelCompatibility: String? = nil
    ) {
        self.schema = schema
        self.previewDigest = previewDigest
        self.serverCanApply = canApply
        self.reason = reason
        self.conflicts = conflicts
        self.before = before
        self.after = after
        self.modelCompatibility = modelCompatibility
    }

    enum CodingKeys: String, CodingKey {
        case schema
        case previewDigest = "preview_digest"
        case serverCanApply = "can_apply"
        case reason
        case conflicts
        case before, after
        case modelCompatibility = "model_compatibility"
    }
}

public enum ScarecrowEnrollmentCopy {
    public static func reason(_ code: String?) -> String? {
        guard let code else { return nil }
        return messages[code] ?? "Enrollment could not be validated. Review the selected passages and try again."
    }

    public static func conflict(_ code: String) -> String {
        switch code {
        case "validation_regression":
            return "The added reference reduces correct results or increases wrong matches."
        case "negative_holdout_matches_target":
            return "A different speaker's holdout would match this person."
        case "insufficient_positive_validation":
            return "The positive holdout did not validate for this person."
        default:
            return reason(code) ?? "Enrollment could not be validated."
        }
    }

    private static let messages: [String: String] = [
        "invalid_person": "This saved person is no longer available.",
        "invalid_evidence_selection": "One of the selected passages is unavailable.",
        "invalid_lifecycle_guard": "The saved voice library changed. Reload and preview again.",
        "library_unavailable": "The saved voice library is unavailable.",
        "insufficient_holdouts": "Choose at least one positive and one negative holdout.",
        "holdouts_must_use_disjoint_recordings": "Use a separate recording for enrollment and for each holdout.",
        "source_evidence_unavailable": "Audio evidence for a selected passage is unavailable.",
        "holdout_person_binding_missing": "Link each holdout to a saved person before previewing.",
        "need_same_and_different_person_holdouts": "Choose one holdout linked to this person and one linked to someone else.",
        "source_recordings_not_independent": "These recordings do not contain independent source audio.",
        "target_member_unavailable": "This person's voice profile is unavailable.",
        "target_member_missing": "This person's voice profile is missing.",
        "capacity_full": "This profile has reached its voice-reference capacity.",
        "holdout_overlaps_historical_training": "A holdout recording is already part of this profile's training evidence.",
        "enrollment_source_already_in_library": "The enrollment recording is already used by this profile.",
        "library_changed_before_preview": "The saved voice library changed. Preview the enrollment again.",
        "duplicate_evidence": "A selected passage duplicates existing voice evidence.",
        "target_member_changed_before_preview": "This person's voice references changed. Preview the enrollment again.",
        "target_member_identity_mismatch": "This person's saved voice identity changed. Reload before continuing.",
        "stale_preview": "The preview expired or the saved voice library changed. Preview the enrollment again.",
        "duplicate_or_admission_conflict": "This reference conflicts with existing voice evidence. Reload and preview again.",
        "duplicate_sample": "This recording would duplicate an existing voice reference.",
        "duration_below_5s": "The enrollment passage must contain at least five seconds of speech.",
        "duration_over_30s": "The enrollment passage is too long. Select a shorter passage.",
        "empty_audio": "The selected passage has no audio.",
        "silence": "The selected passage contains no measurable speech.",
        "clipping": "The selected passage is clipped and cannot be enrolled.",
        "insufficient_speech_energy": "The selected passage contains too little clear speech.",
        "person_binding_unconfirmed": "Confirm the saved speaker for every selected passage.",
        "overlap_unverified": "A selected passage includes overlapping speech that cannot be verified.",
        "source_binding_incomplete": "The selected passage's source changed. Reload it before continuing.",
        "source_digest_unavailable": "The selected recording's audio evidence is unavailable.",
        "model_pin_unavailable": "The local voice model could not be verified.",
        "unsupported_model_pin": "The local voice model is not supported for enrollment.",
        "audio_unavailable": "The selected audio could not be read.",
        "audio_binding_invalid": "The selected audio no longer matches its passage.",
        "audio_non_finite": "The selected audio contains invalid samples.",
        "embedding_dimension_or_values_invalid": "The local voice model returned invalid enrollment data.",
        "embedding_zero_norm": "The local voice model returned an empty voice reference.",
        "unsupported_or_unavailable_library": "The saved voice library uses an unsupported format or model.",
        "legacy_library_evidence_incomplete": "Existing voice references need repair before enrollment.",
        "ambiguous_member_identity": "This person's saved voice identity is ambiguous.",
        "recording_activity_unavailable": "Recording activity could not be checked safely.",
        "recording_active_or_unknown": "Stop recording and processing before enrolling a voice.",
        "enrollment_unavailable": "Enrollment could not be prepared. Reload the selected passages and try again.",
    ]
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

    static func managedEnrollmentPreviewPayload(
        personID: String,
        enrollment: ScarecrowEnrollmentItem,
        holdouts: [ScarecrowEnrollmentItem]
    ) -> [String: Any] {
        [
            "action": "managed_enrollment_preview",
            "person_id": personID,
            "enrollment": [
                "recording_id": enrollment.recordingID,
                "entry_id": enrollment.entryID,
            ],
            "holdouts": holdouts.map {
                ["recording_id": $0.recordingID, "entry_id": $0.entryID]
            },
        ]
    }

    static func managedEnrollmentApplyPayload(
        personID: String,
        enrollment: ScarecrowEnrollmentItem,
        holdouts: [ScarecrowEnrollmentItem],
        previewDigest: String,
        confirmed: Bool
    ) -> [String: Any] {
        [
            "action": "managed_enrollment_apply",
            "person_id": personID,
            "enrollment": [
                "recording_id": enrollment.recordingID,
                "entry_id": enrollment.entryID,
            ],
            "holdouts": holdouts.map {
                ["recording_id": $0.recordingID, "entry_id": $0.entryID]
            },
            "preview_digest": previewDigest,
            "confirmed": confirmed,
        ]
    }

    static func referenceOpenPayload(personID: String, referenceID: String) -> [String: Any] {
        ["person_id": personID, "reference_id": referenceID]
    }
}
