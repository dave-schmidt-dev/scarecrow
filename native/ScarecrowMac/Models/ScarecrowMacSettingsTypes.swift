import Foundation
import ScarecrowShared

/// Mac-only Settings cards composed after the shared `ScarecrowDesign.SettingsCard` set.
/// The shared enum and the iOS app are deliberately untouched.
public enum ScarecrowMacSettingsSibling: String, CaseIterable, Identifiable, Sendable {
    case voices

    public var id: String { rawValue }

    public var title: String {
        switch self {
        case .voices: return "Voices"
        }
    }

    public var symbolName: String {
        switch self {
        case .voices: return "waveform.badge.person.crop"
        }
    }

    public var pageIdentifier: String { "scarecrow.settings.\(rawValue)" }

    /// The runtime capability that must be advertised before the card is live.
    public var requiredCapability: String {
        switch self {
        case .voices: return ScarecrowVoiceWire.inferenceCapability
        }
    }
}

public enum ScarecrowMacSettings {
    public static let siblings = ScarecrowMacSettingsSibling.allCases
    /// Identity colors drawn from the design palette (`#rrggbb`, as the store requires).
    public static let identityColors: [String] = [
        ScarecrowDesign.Colors.accentHex, ScarecrowDesign.Colors.infoHex,
        ScarecrowDesign.Colors.successHex, ScarecrowDesign.Colors.warningHex,
        ScarecrowDesign.Colors.recordingHex, ScarecrowDesign.Colors.accentStrongHex,
    ]
}

// MARK: - Canonical library snapshot (`recording_voice_reference` action `library`)

public struct ScarecrowVoiceRemoval: Codable, Equatable, Sendable {
    public let name: String
    public let priorState: String
    public let revision: Int

    enum CodingKeys: String, CodingKey {
        case name, revision
        case priorState = "prior_state"
    }
}

public struct ScarecrowVoiceLibrary: Codable, Equatable, Sendable {
    public let schema: String
    public let enabled: Bool
    public let revision: Int
    public let rememberOn: Bool
    public let names: [String: String]
    public let colors: [String: String]
    public let references: [String: ScarecrowVoiceReference]
    public let removed: [String: ScarecrowVoiceRemoval]

    enum CodingKeys: String, CodingKey {
        case schema, enabled, revision, names, colors, references, removed
        case rememberOn = "remember_on"
    }

    public static let schemaName = "voice_library_v1"

    /// Identities in stable display order: every name, plus any reference without one.
    public var labels: [String] { Set(names.keys).union(references.keys).sorted() }
}

public struct ScarecrowVoiceImportEntry: Codable, Equatable, Sendable {
    public let label: String
    public let name: String
    public init(label: String, name: String) { self.label = label; self.name = name }
}

/// Read-only plan returned by `import_preview`; conflicts are never overwritten.
public struct ScarecrowVoiceImportPlan: Codable, Equatable, Sendable {
    public let schema: String
    public let add: [ScarecrowVoiceImportEntry]
    public let unchanged: [ScarecrowVoiceImportEntry]
    public let conflicts: [ScarecrowVoiceImportEntry]
    public let digest: String
}

public struct ScarecrowVoiceImportResult: Codable, Equatable, Sendable {
    public let schema: String
    public let applied: Int
}

public extension ScarecrowVoiceWire {
    static let libraryActions: Set<String> = [
        "library", "rename", "set_color", "set_remember", "reassign", "remove", "import_preview", "import_confirm",
        "people_list", "people_edit", "people_preview", "people_merge", "people_undo",
    ]

    static func libraryPayload(action: String, _ fields: [String: Any] = [:]) -> [String: Any] {
        var payload = fields
        payload["action"] = action
        return payload
    }
}
