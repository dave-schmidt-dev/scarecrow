import Foundation

/// The kind of meeting a new recording is for. This preference informs summaries; it never
/// changes speaker detection or disables recognition of other voices.
public enum ScarecrowMeetingType: String, CaseIterable, Identifiable, Sendable {
    case general
    case classSession = "class"
    case work

    public var id: String { rawValue }

    public var title: String {
        switch self {
        case .general: return "General"
        case .classSession: return "Class"
        case .work: return "Work"
        }
    }
}

/// Local preferences applied only when the owner explicitly starts a fresh recording.
public struct ScarecrowRecordingDefaults {
    public static let micSpeakersKey = "ScarecrowDefaultMicSpeakers"
    public static let micSpeakerDefaultIdentityKey = "ScarecrowDefaultMicSpeakerIdentity"
    public static let meetingTypeKey = "ScarecrowDefaultMeetingType"
    public static let automaticTitlesKey = "ScarecrowAutomaticRecordingTitles"
    public static let automaticReportsKey = "ScarecrowAutomaticRecordingReports"
    public static let automaticReportTemplateKey = "ScarecrowAutomaticRecordingReportTemplate"

    public enum StoreError: LocalizedError, Equatable {
        case unavailable
        case tooManyMicSpeakers
        case invalidMicSpeakerDefaultIdentity

        public var errorDescription: String? {
            switch self {
            case .unavailable:
                return "Recording defaults are unavailable in this test or preview."
            case .tooManyMicSpeakers:
                return "A default can include at most \(ScarecrowParticipantRows.maximumRows) mic speakers."
            case .invalidMicSpeakerDefaultIdentity:
                return "Enter one mic speaker name with at most \(ScarecrowParticipantRows.maximumNameLength) characters."
            }
        }
    }

    private let defaults: UserDefaults?

    private static func safeMicNames(in note: String) -> [String] {
        ScarecrowParticipantRows.parse(note).compactMap { row in
            guard row.side == .mic else { return nil }
            let normalized = row.name.precomposedStringWithCompatibilityMapping
            guard !normalized.unicodeScalars.contains(where: {
                $0.properties.generalCategory == .control
            }) else { return nil }
            let display = normalized.split(whereSeparator: \.isWhitespace).joined(separator: " ")
            guard !display.isEmpty,
                  display.unicodeScalars.count <= ScarecrowParticipantRows.maximumNameLength
            else { return nil }
            return display
        }
    }

    public init(defaults: UserDefaults?) {
        self.defaults = defaults
    }

    public var micSpeakers: [String] {
        guard let note = defaults?.string(forKey: Self.micSpeakersKey) else { return [] }
        return Self.safeMicNames(in: note)
    }

    /// One explicit name used as the microphone's fallback for new recordings.
    public var micSpeakerDefaultIdentity: String? {
        guard let value = defaults?.string(forKey: Self.micSpeakerDefaultIdentityKey) else { return nil }
        return Self.safeDisplayName(value)
    }

    private static func safeDisplayName(_ value: String) -> String? {
        let normalized = value.precomposedStringWithCompatibilityMapping
        guard !normalized.unicodeScalars.contains(where: {
            $0.properties.generalCategory == .control
        }) else { return nil }
        let display = normalized.split(whereSeparator: \.isWhitespace).joined(separator: " ")
        return !display.isEmpty && display.unicodeScalars.count <= ScarecrowParticipantRows.maximumNameLength
            ? display : nil
    }

    public func saveMicSpeakerDefaultIdentity(_ name: String?) throws {
        guard let defaults else { throw StoreError.unavailable }
        guard let name else {
            defaults.removeObject(forKey: Self.micSpeakerDefaultIdentityKey)
            return
        }
        guard let display = Self.safeDisplayName(name) else {
            throw StoreError.invalidMicSpeakerDefaultIdentity
        }
        defaults.set(display, forKey: Self.micSpeakerDefaultIdentityKey)
    }

    public var meetingType: ScarecrowMeetingType {
        guard let rawValue = defaults?.string(forKey: Self.meetingTypeKey) else { return .general }
        return ScarecrowMeetingType(rawValue: rawValue) ?? .general
    }

    public var automaticTitles: Bool {
        guard let defaults else { return true }
        return defaults.object(forKey: Self.automaticTitlesKey) == nil || defaults.bool(forKey: Self.automaticTitlesKey)
    }
    public func saveAutomaticTitles(_ enabled: Bool) { defaults?.set(enabled, forKey: Self.automaticTitlesKey) }

    public var automaticReports: Bool {
        guard let defaults else { return false }
        return defaults.bool(forKey: Self.automaticReportsKey)
    }
    public func saveAutomaticReports(_ enabled: Bool) { defaults?.set(enabled, forKey: Self.automaticReportsKey) }

    public var automaticReportTemplate: String {
        guard let value = defaults?.string(forKey: Self.automaticReportTemplateKey), !value.isEmpty else {
            return "meeting-report"
        }
        return value
    }
    public func saveAutomaticReportTemplate(_ templateID: String) {
        let trimmed = templateID.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            defaults?.removeObject(forKey: Self.automaticReportTemplateKey)
            return
        }
        defaults?.set(trimmed, forKey: Self.automaticReportTemplateKey)
    }

    /// Saves the canonical, mic-only roster. Empty or blank input removes the preference.
    public func saveMicSpeakers(_ names: [String]) throws {
        guard let defaults else { throw StoreError.unavailable }
        let rows = names.map { ScarecrowParticipantRow(name: $0, side: .mic) }
        let note = ScarecrowParticipantRows.serialize(rows)
        let canonical = Self.safeMicNames(in: note).map {
            ScarecrowParticipantRow(name: $0, side: .mic)
        }
        guard canonical.count <= ScarecrowParticipantRows.maximumRows else {
            throw StoreError.tooManyMicSpeakers
        }
        guard !canonical.isEmpty else {
            defaults.removeObject(forKey: Self.micSpeakersKey)
            return
        }
        defaults.set(ScarecrowParticipantRows.serialize(canonical), forKey: Self.micSpeakersKey)
    }

    public func saveMeetingType(_ type: ScarecrowMeetingType) {
        defaults?.set(type.rawValue, forKey: Self.meetingTypeKey)
    }

    /// Resolves saved Mic names for a fresh start without changing the staged Participants note.
    /// A manually chosen Mic roster or explicit empty stage suppresses the preference; staged
    /// System-only rows leave it eligible. The saved names never become Participants membership.
    static func micSpeakerDefaultsForStart(
        defaultMicSpeakers: [String], staged: String?, wasExplicitlyStaged: Bool
    ) -> [String] {
        guard wasExplicitlyStaged else { return defaultMicSpeakers }
        let (mic, system, bare) = ScarecrowParticipantRows.scan(staged ?? "")
        guard mic.isEmpty, bare.isEmpty, !system.isEmpty else { return [] }
        return defaultMicSpeakers
    }

    static func micSpeakerDefaultIdentityForStart(
        defaultIdentity: String?, staged: String?, wasExplicitlyStaged: Bool
    ) -> String? {
        guard let defaultIdentity, let display = Self.safeDisplayName(defaultIdentity) else { return nil }
        guard wasExplicitlyStaged else { return display }
        let (mic, system, bare) = ScarecrowParticipantRows.scan(staged ?? "")
        return mic.isEmpty && bare.isEmpty && !system.isEmpty ? display : nil
    }
}
