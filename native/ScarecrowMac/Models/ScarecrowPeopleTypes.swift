import Foundation

// MARK: - Wire schemas and models for People in Settings > Voices

public struct ScarecrowPerson: Codable, Equatable, Identifiable, Sendable {
    public let personID: String
    public let preferredName: String
    public let aliases: [String]
    public let memberIdentities: [String]
    public let referenceCount: Int?
    public let suggestionsEnabled: Bool
    public let color: String?
    public let canUndo: Bool
    public let undoRevision: Int?
    public let revision: Int

    public var id: String { personID }

    public init(
        personID: String,
        preferredName: String,
        aliases: [String],
        memberIdentities: [String],
        referenceCount: Int = 0,
        suggestionsEnabled: Bool = true,
        color: String? = nil,
        canUndo: Bool = false,
        undoRevision: Int? = nil,
        revision: Int = 1
    ) {
        self.personID = personID
        self.preferredName = preferredName
        self.aliases = aliases
        self.memberIdentities = memberIdentities
        self.referenceCount = referenceCount
        self.suggestionsEnabled = suggestionsEnabled
        self.color = color
        self.canUndo = canUndo
        self.undoRevision = undoRevision
        self.revision = revision
    }

    public var referencesCount: Int { referenceCount ?? 0 }

    /// Distinguishes profiles sharing a name in both the list and its action menus.
    func selectionLabel(in people: [Self]) -> String {
        let matches = people.filter { $0.preferredName.localizedCaseInsensitiveCompare(preferredName) == .orderedSame }
            .sorted { $0.personID < $1.personID }
        guard matches.count > 1, let index = matches.firstIndex(where: { $0.id == id }) else { return preferredName }
        let profile = "profile \(index + 1) of \(matches.count)"
        let detail = aliases.first.map { "\($0), \(profile)" } ?? profile
        return "\(preferredName) (\(detail))"
    }

    enum CodingKeys: String, CodingKey {
        case personID = "person_id"
        case preferredName = "preferred_name"
        case aliases
        case memberIdentities = "member_identities"
        case referenceCount = "reference_count"
        case suggestionsEnabled = "suggestions_enabled"
        case color
        case canUndo = "can_undo"
        case undoRevision = "undo_revision"
        case revision
    }
}

public enum ScarecrowPeopleCapability {
    public static let name = "saved_speaker_people_v1"

    public static func isAvailable(in capabilities: Set<String>) -> Bool {
        capabilities.contains(name)
    }
}

public struct ScarecrowPeopleListResponse: Codable, Equatable, Sendable {
    public let schema: String
    public let revision: Int
    public let people: [ScarecrowPerson]

    public static let schemaName = "people_list_v1"
}

public struct ScarecrowPeopleEditResponse: Codable, Equatable, Sendable {
    public let schema: String
    public let revision: Int
    public let person: ScarecrowPerson

    public static let schemaName = "people_edit_v1"
}

public struct ScarecrowPersonSummary: Codable, Equatable, Sendable {
    public let preferredName: String
    public let memberIdentities: [String]
    public let referenceCount: Int
    public let suggestionsEnabled: Bool
    public let references: [ScarecrowPersonReferenceSummary]?

    enum CodingKeys: String, CodingKey {
        case preferredName = "preferred_name"
        case memberIdentities = "member_identities"
        case referenceCount = "reference_count"
        case suggestionsEnabled = "suggestions_enabled", references
    }
}

public struct ScarecrowPersonReferenceSummary: Codable, Equatable, Sendable, Identifiable {
    public let source: String
    public let memberID: String
    public let status: String
    public let referenceID: String
    public let referenceCount: Int?

    public var id: String { "\(source):\(memberID):\(referenceID)" }

    enum CodingKeys: String, CodingKey {
        case source, status
        case memberID = "member_id"
        case referenceID = "reference_id"
        case referenceCount = "reference_count"
    }
}

public struct ScarecrowPeoplePreviewResponse: Codable, Equatable, Sendable {
    public let schema: String
    public let sourcePersonID: String
    public let targetPersonID: String
    public let proposedPreferredName: String
    public let proposedAliases: [String]
    public let proposedMemberIdentities: [String]
    public let proposedReferenceCount: Int
    public let proposedSuggestionsEnabled: Bool
    public let sourceSummary: ScarecrowPersonSummary
    public let targetSummary: ScarecrowPersonSummary
    public let previewDigest: String

    public static let schemaName = "people_preview_v1"

    enum CodingKeys: String, CodingKey {
        case schema
        case sourcePersonID = "source_person_id"
        case targetPersonID = "target_person_id"
        case proposedPreferredName = "proposed_preferred_name"
        case proposedAliases = "proposed_aliases"
        case proposedMemberIdentities = "proposed_member_identities"
        case proposedReferenceCount = "proposed_reference_count"
        case proposedSuggestionsEnabled = "proposed_suggestions_enabled"
        case sourceSummary = "source_summary"
        case targetSummary = "target_summary"
        case previewDigest = "preview_digest"
    }
}

public struct ScarecrowPeopleMergeResponse: Codable, Equatable, Sendable {
    public let schema: String
    public let revision: Int
    public let applied: Bool
    public let person: ScarecrowPerson

    public static let schemaName = "people_merge_v1"
}

public struct ScarecrowPeopleUndoResponse: Codable, Equatable, Sendable {
    public let schema: String
    public let revision: Int
    public let restoredPersonIDs: [String]

    public static let schemaName = "people_undo_v1"

    enum CodingKeys: String, CodingKey {
        case schema
        case revision
        case restoredPersonIDs = "restored_person_ids"
    }
}

public extension ScarecrowVoiceWire {
    static func peopleListPayload() -> [String: Any] {
        ["action": "people_list"]
    }

    static func peopleEditPayload(
        personID: String,
        preferredName: String,
        aliases: [String],
        suggestionsEnabled: Bool,
        expectedRevision: Int
    ) -> [String: Any] {
        [
            "action": "people_edit",
            "person_id": personID,
            "preferred_name": preferredName,
            "aliases": aliases,
            "suggestions_enabled": suggestionsEnabled,
            "expected_revision": expectedRevision,
        ]
    }

    static func peoplePreviewPayload(
        sourcePersonID: String,
        targetPersonID: String
    ) -> [String: Any] {
        [
            "action": "people_preview",
            "source_person_id": sourcePersonID,
            "target_person_id": targetPersonID,
        ]
    }

    static func peopleMergePayload(
        sourcePersonID: String,
        targetPersonID: String,
        previewDigest: String,
        confirmed: Bool
    ) -> [String: Any] {
        [
            "action": "people_merge",
            "source_person_id": sourcePersonID,
            "target_person_id": targetPersonID,
            "preview_digest": previewDigest,
            "confirmed": confirmed,
        ]
    }

    static func peopleUndoPayload(
        personID: String,
        undoRevision: Int,
        confirmed: Bool
    ) -> [String: Any] {
        [
            "action": "people_undo",
            "person_id": personID,
            "undo_revision": undoRevision,
            "confirmed": confirmed,
        ]
    }
}
