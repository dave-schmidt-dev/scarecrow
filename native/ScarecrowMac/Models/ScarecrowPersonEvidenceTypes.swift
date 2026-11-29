import Foundation
import ScarecrowShared

// MARK: - Person-first evidence wire types

/// One corrected turn that can be offered as enrollment or comparison evidence.
/// Identity comes only from the explicit saved-person binding, never from the
/// recording title, transcript excerpt or a display name.
public struct ScarecrowPersonEvidenceCandidate: Codable, Identifiable, Equatable, Sendable {
    public let recordingID: String
    public let entryID: String
    public let recordingTitle: String
    public let recordingDate: String
    public let startSeconds: Double
    public let endSeconds: Double
    public let durationSeconds: Double
    public let canEnroll: Bool?
    public let source: String
    public let excerpt: String
    public let personID: String?
    public let personName: String?
    public let revision: Int
    /// Present only for candidates the backend could not qualify.
    public let reason: String?

    public var id: String { "\(recordingID):\(entryID)" }

    public var selection: ScarecrowEnrollmentEvidenceSelection {
        ScarecrowEnrollmentEvidenceSelection(recordingID: recordingID, entryID: entryID)
    }

    /// Title from validated recording metadata, never the directory name.
    public var recordingLabel: String {
        recordingTitle.isEmpty ? "Untitled recording" : recordingTitle
    }

    public var timestampLabel: String {
        ScarecrowManagedReferenceRow.timeRange(startSeconds, endSeconds) ?? "Time unavailable"
    }

    public var durationLabel: String { String(format: "%.1f s", durationSeconds) }

    public var dateLabel: String? {
        recordingDate.isEmpty ? nil : recordingDate
    }

    public var sourceLabel: String {
        switch source {
        case "mic": return "Microphone"
        case "sys": return "System audio"
        default: return "Audio"
        }
    }

    public var contextLabel: String {
        var parts = [recordingLabel]
        if durationSeconds > 0 { parts.append(timestampLabel) }
        if let dateLabel { parts.append(dateLabel) }
        return parts.joined(separator: " · ")
    }

    /// Only a turn long enough to become a saved clip is offered for enrollment.
    /// Shorter turns stay available for the comparison roles.
    public var isEligibleForEnrollment: Bool {
        canEnroll ?? (durationSeconds.isFinite
            && durationSeconds >= ScarecrowPersonEvidenceLimits.minimumEnrollmentSeconds)
    }

    public init(
        recordingID: String,
        entryID: String,
        recordingTitle: String = "",
        recordingDate: String = "",
        startSeconds: Double = 0,
        endSeconds: Double = 0,
        durationSeconds: Double = 0,
        canEnroll: Bool? = nil,
        source: String = "sys",
        excerpt: String = "",
        personID: String? = nil,
        personName: String? = nil,
        revision: Int = 0,
        reason: String? = nil
    ) {
        self.recordingID = recordingID
        self.entryID = entryID
        self.recordingTitle = recordingTitle
        self.recordingDate = recordingDate
        self.startSeconds = startSeconds
        self.endSeconds = endSeconds
        self.durationSeconds = durationSeconds
        self.canEnroll = canEnroll
        self.source = source
        self.excerpt = excerpt
        self.personID = personID
        self.personName = personName
        self.revision = revision
        self.reason = reason
    }

    enum CodingKeys: String, CodingKey {
        case recordingID = "recording_id"
        case entryID = "entry_id"
        case recordingTitle = "recording_title"
        case recordingDate = "recording_date"
        case startSeconds = "start_seconds"
        case endSeconds = "end_seconds"
        case durationSeconds = "duration_seconds"
        case canEnroll = "can_enroll"
        case source
        case excerpt
        case personID = "person_id"
        case personName = "person_name"
        case revision
        case reason
    }


}

/// One explanation for the profile's clip limits, used once per sheet.
public enum ScarecrowPersonEvidenceLimits {
    public static let maximumSavedClips = 10
    public static let minimumEnrollmentSeconds = 10.0

    public static var explanation: String {
        "Each new voice clip must be at least \(Int(minimumEnrollmentSeconds)) seconds. "
            + "A profile can hold up to \(maximumSavedClips) saved clips."
    }

    public static func fullMessage(savedClipCount: Int) -> String {
        let needed = max(1, savedClipCount - maximumSavedClips + 1)
        let removal = needed == 1 ? "Remove one" : "Remove \(needed)"
        return "Each person can save up to \(maximumSavedClips) clips. \(removal) to add another."
    }

    public static var enrollmentTooShortMessage: String {
        "No linked turn is at least \(Int(minimumEnrollmentSeconds)) seconds long. "
            + "Open Recordings to choose a longer turn, or link another turn."
    }
}

/// Stable identifiers for the profile sheet's new states.
public enum ScarecrowPersonEvidenceID {
    public static let openRecordings = "scarecrow.voicemanagement.enrollment.openRecordings"
    public static let full = "scarecrow.voicemanagement.enrollment.full"
    public static let profileActions = "scarecrow.voicemanagement.profileActions"
}

/// Bounded person-first evidence from the local speech runtime.
public struct ScarecrowPersonEvidenceResponse: Codable, Equatable, Sendable {
    public let schema: String
    public let personID: String
    public let sameSpeaker: [ScarecrowPersonEvidenceCandidate]
    public let differentSpeaker: [ScarecrowPersonEvidenceCandidate]
    public let unlinked: [ScarecrowPersonEvidenceCandidate]
    public let unusable: [ScarecrowPersonEvidenceCandidate]
    public let missing: [String]
    public let scannedRecordings: Int
    public let unreadableRecordings: Int
    public let truncated: Bool

    public static let schemaName = "managed_person_evidence_v1"

    public init(
        schema: String = schemaName,
        personID: String,
        sameSpeaker: [ScarecrowPersonEvidenceCandidate] = [],
        differentSpeaker: [ScarecrowPersonEvidenceCandidate] = [],
        unlinked: [ScarecrowPersonEvidenceCandidate] = [],
        unusable: [ScarecrowPersonEvidenceCandidate] = [],
        missing: [String] = [],
        scannedRecordings: Int = 0,
        unreadableRecordings: Int = 0,
        truncated: Bool = false
    ) {
        self.schema = schema
        self.personID = personID
        self.sameSpeaker = sameSpeaker
        self.differentSpeaker = differentSpeaker
        self.unlinked = unlinked
        self.unusable = unusable
        self.missing = missing
        self.scannedRecordings = scannedRecordings
        self.unreadableRecordings = unreadableRecordings
        self.truncated = truncated
    }

    enum CodingKeys: String, CodingKey {
        case schema
        case personID = "person_id"
        case sameSpeaker = "same_speaker"
        case differentSpeaker = "different_speaker"
        case unlinked
        case unusable
        case missing
        case scannedRecordings = "scanned_recordings"
        case unreadableRecordings = "unreadable_recordings"
        case truncated
    }
}

public enum ScarecrowPersonEvidenceCopy {
    public static func missing(_ code: String) -> String {
        switch code {
        case "no_linked_turns":
            return "Correct a speaker name in a recording, then link that turn to this person."
        case "no_usable_linked_turns":
            return "The linked turns have no usable audio yet. Open Recordings to repair the recording audio, then reload the evidence."
        case "no_second_linked_recording":
            return "To check the match, choose another turn from this person in a different recording."
        case "no_different_speaker_turns":
            return "To compare voices, link a turn from a different saved person."
        case "no_usable_different_speaker_turns":
            return "Turns linked to other saved people do not have usable audio evidence yet."
        case "need_distinct_different_recording":
            return "The different-speaker comparison must come from a recording not used by the enrollment or same-speaker turn."
        case "some_recordings_unreadable":
            return "Some recordings could not be read. Reload, or finish any repair those recordings need."
        case "scan_truncated":
            return "Only recent recordings were searched. Older recordings may contain more evidence."
        default:
            return "More linked evidence is needed before this enrollment can be previewed."
        }
    }

    public static func unusableReason(_ code: String?) -> String {
        switch code {
        case "audio_unavailable":
            return "Audio evidence is unavailable."
        case "audio_ambiguous":
            return "The turn maps to more than one audio range."
        case "audio_too_long":
            return "The turn is longer than 30 seconds."
        case "overlap_unverified":
            return "Overlapping speech could not be ruled out."
        case "binding_not_saved":
            return "The saved-speaker choice was not confirmed."
        case "saved_person_unavailable":
            return "The linked saved person is no longer available."
        case "recording_unavailable":
            return "The recording folder is unavailable."
        default:
            return "This turn cannot be used as evidence."
        }
    }
}

// MARK: - Enrollment roles

public enum ScarecrowEnrollmentEvidenceRole: String, CaseIterable, Identifiable, Hashable, Sendable {
    case enrollment
    case positiveHoldout = "positive_holdout"
    case negativeHoldout = "negative_holdout"

    public var id: String { rawValue }

    public var title: String {
        switch self {
        case .enrollment: return "Voice clip to add"
        case .positiveHoldout: return "Same person, another recording"
        case .negativeHoldout: return "Different saved person"
        }
    }

    public var explanation: String {
        switch self {
        case .enrollment:
            return "This passage becomes the new saved clip."
        case .positiveHoldout:
            return "A comparison passage from this person in another recording."
        case .negativeHoldout:
            return "A comparison passage from another saved person in a third recording."
        }
    }

    public var usesSameSpeakerList: Bool { self != .negativeHoldout }
}

public struct ScarecrowEnrollmentEvidenceSelection: Equatable, Hashable, Sendable {
    public let recordingID: String
    public let entryID: String

    public init(recordingID: String, entryID: String) {
        self.recordingID = recordingID
        self.entryID = entryID
    }

    public var item: ScarecrowEnrollmentItem {
        ScarecrowEnrollmentItem(recordingID: recordingID, entryID: entryID)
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
        return messages[code] ?? "Enrollment could not be validated. Review the selected turns and try again."
    }

    public static func conflict(_ code: String) -> String {
        switch code {
        case "validation_regression":
            return "The added clip reduces correct results or increases wrong-person matches."
        case "negative_holdout_matches_target":
            return "The different-speaker comparison would match this person."
        case "insufficient_positive_validation":
            return "The same-speaker comparison did not validate for this person."
        default:
            return reason(code) ?? "Enrollment could not be validated."
        }
    }

    private static let messages: [String: String] = [
        "invalid_person": "This saved person is no longer available.",
        "invalid_evidence_selection": "One of the selected turns is unavailable.",
        "invalid_lifecycle_guard": "The saved voice library changed. Reload and preview again.",
        "library_unavailable": "The saved voice library is unavailable.",
        "insufficient_holdouts": "Choose one same-speaker and one different-speaker comparison turn.",
        "holdouts_must_use_disjoint_recordings": "Use a separate recording for enrollment and for each comparison turn.",
        "source_evidence_unavailable": "Audio evidence for a selected passage is unavailable.",
        "holdout_person_binding_missing": "Link each comparison turn to a saved person before previewing.",
        "need_same_and_different_person_holdouts": "Choose one comparison turn linked to this person and one linked to someone else.",
        "source_recordings_not_independent": "These recordings do not contain independent source audio.",
        "target_member_unavailable": "This person's voice profile is unavailable.",
        "target_member_missing": "This person's voice profile is missing.",
        "capacity_full": "This profile has reached its limit of \(ScarecrowPersonEvidenceLimits.maximumSavedClips) clips. Review its saved clips before adding another.",
        "holdout_overlaps_historical_training": "A comparison recording is already part of this profile's training evidence.",
        "enrollment_source_already_in_library": "The enrollment recording is already used by this profile.",
        "library_changed_before_preview": "The saved voice library changed. Preview the enrollment again.",
        "duplicate_evidence": "A selected passage duplicates existing voice evidence.",
        "target_member_changed_before_preview": "This person's saved clips changed. Preview the enrollment again.",
        "target_member_identity_mismatch": "This person's saved voice identity changed. Reload before continuing.",
        "stale_preview": "The preview expired or the saved voice library changed. Preview the enrollment again.",
        "duplicate_or_admission_conflict": "This clip conflicts with existing voice evidence. Reload and preview again.",
        "duplicate_sample": "This recording already has a saved clip for this person.",
        "duration_below_5s": "Choose a comparison passage with at least five seconds of speech.",
        "duration_below_10s": "Choose a voice clip with at least 10 seconds of speech.",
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
        "embedding_zero_norm": "The local voice model returned an empty voice clip.",
        "unsupported_or_unavailable_library": "The saved voice library uses an unsupported format or model.",
        "legacy_library_evidence_incomplete": "Existing older clips need repair before enrollment.",
        "ambiguous_member_identity": "This person's saved voice identity is ambiguous.",
        "recording_activity_unavailable": "Recording activity could not be checked safely.",
        "recording_active_or_unknown": "Stop recording and processing before enrolling a voice.",
        "enrollment_unavailable": "Enrollment could not be prepared. Reload the selected turns and try again.",
    ]
}

// MARK: - Wire payloads

public extension ScarecrowVoiceWire {
    static func managedPersonEvidencePayload(personID: String) -> [String: Any] {
        ["action": "managed_person_evidence", "person_id": personID]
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
}
