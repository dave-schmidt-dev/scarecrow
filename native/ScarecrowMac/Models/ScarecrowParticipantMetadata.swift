import Foundation

public enum ScarecrowOrganizationRole: String, Codable, CaseIterable, Sendable {
    case absent, `internal`, external
    public var title: String {
        switch self { case .absent: "Unspecified"; case .internal: "Internal"; case .external: "External" }
    }
}

/// Organization belongs to this recording's participant, never the voice library.
public struct ScarecrowParticipantMetadata: Codable, Equatable, Sendable {
    public var participantID: UUID
    public var revision: Int
    public var memberID: String
    public var name: String
    public var home: String
    public var organization: String
    public var organizationRole: ScarecrowOrganizationRole
    enum CodingKeys: String, CodingKey {
        case participantID = "participant_id", revision, memberID = "member_id", name, home, organization, organizationRole
    }
    public init(participantID: UUID, revision: Int = 0, memberID: String, name: String,
                home: String, organization: String = "", organizationRole: ScarecrowOrganizationRole = .absent) {
        self.participantID = participantID; self.revision = revision; self.memberID = memberID
        self.name = name; self.home = home; self.organization = organization; self.organizationRole = organizationRole
    }
    public var isValid: Bool {
        revision >= 0 && memberID.range(of: "^ls:[1-9][0-9]*$", options: .regularExpression) != nil
        && !name.isEmpty && name.unicodeScalars.count <= 80 && ["mic", "sys", "any"].contains(home)
        && organization.unicodeScalars.count <= 80 && !organization.contains(where: { $0.isNewline || $0 == "\0" })
    }
    public var dictionary: [String: Any] {
        ["participant_id": participantID.uuidString.lowercased(), "revision": revision, "member_id": memberID,
         "name": name, "home": home, "organization": organization, "organizationRole": organizationRole.rawValue]
    }
    public static func decode(_ value: [String: Any]) -> Self? {
        guard Set(value.keys) == Set(["participant_id", "revision", "member_id", "name", "home", "organization", "organizationRole"]),
              let uuidText = value["participant_id"] as? String, let uuid = UUID(uuidString: uuidText),
              uuid.uuidString.lowercased() == uuidText,
              let revision = recordingWireInteger(value["revision"]),
              let member = value["member_id"] as? String, let name = value["name"] as? String,
              let home = value["home"] as? String, let org = value["organization"] as? String,
              let role = value["organizationRole"] as? String, let side = ScarecrowOrganizationRole(rawValue: role) else { return nil }
        let row = Self(participantID: uuid, revision: revision, memberID: member, name: name, home: home,
                       organization: org, organizationRole: side)
        return row.isValid ? row : nil
    }
}

public struct ScarecrowParticipantMetadataEnvelope: Equatable, Sendable {
    public var noteSHA256: String
    public var rosterRevision: String
    public var participants: [ScarecrowParticipantMetadata]
    public var dictionary: [String: Any] {
        ["version": 1, "note_sha256": noteSHA256, "roster_revision": rosterRevision,
         "participants": participants.map(\.dictionary)]
    }
    public static func decode(_ value: [String: Any]) -> Self? {
        guard Set(value.keys) == Set(["version", "note_sha256", "roster_revision", "participants"]),
              recordingWireInteger(value["version"]) == 1,
              let digest = value["note_sha256"] as? String, digest.count == 64,
              digest.allSatisfy({ "0123456789abcdef".contains($0) }),
              let revision = value["roster_revision"] as? String, !revision.isEmpty, revision.count <= 128,
              let raw = value["participants"] as? [[String: Any]], raw.count <= 12 else { return nil }
        let rows = raw.compactMap(ScarecrowParticipantMetadata.decode)
        guard rows.count == raw.count, Set(rows.map(\.participantID)).count == rows.count,
              Set(rows.map(\.memberID)).count == rows.count else { return nil }
        return .init(noteSHA256: digest, rosterRevision: revision, participants: rows)
    }
}
