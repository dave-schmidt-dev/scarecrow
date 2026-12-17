import Foundation

/// Rules for the one-click "add this recognized speaker to Participants" chip action.
public enum ScarecrowQuickAddParticipant {
    /// Toast copy, kept here so the view model and tests share one source.
    public static let successToast = "Speaker added to participants"
    public static let organizationNotSavedToast = "Speaker added to participants. Organization not saved."

    /// Names the runtime gives to a voice nobody has been identified for.
    private static func isPlaceholderName(_ name: String) -> Bool {
        let value = identity(name)
        if value.isEmpty || value == "unknown" || value == "unidentified" { return true }
        for prefix in ["voice ", "speaker "] where value.hasPrefix(prefix) {
            let rest = value.dropFirst(prefix.count)
            if !rest.isEmpty, rest.allSatisfy({ $0.isNumber }) { return true }
        }
        return false
    }

    /// Case-insensitive identity of a name with its spacing normalized, as the note saves it.
    static func identity(_ name: String) -> String {
        ScarecrowParticipantRows.identity(ScarecrowParticipantRows.canonicalName(name))
    }

    /// True when a click on this turn's chip should add the speaker to Participants.
    ///
    /// Requires a live recording that can annotate (with or without people already listed in
    /// Participants), a recognized named speaker that is neither a placeholder, a
    /// pending candidate nor a source default, a whole line (split parts keep the chip as
    /// their route to Rejoin) and no roster member with the same id or the same name.
    public static func isEligible(
        turn: ScarecrowSpeakerTurn, snapshot: ScarecrowLiveSpeakers?, canAnnotate: Bool
    ) -> Bool {
        guard canAnnotate, let snapshot,
              turn.parentEntryID == nil, !turn.id.isEmpty,
              let speakerID = turn.speakerID, !speakerID.isEmpty,
              !speakerID.hasPrefix("unidentified:"), !speakerID.hasPrefix("ls:unknown:"),
              ScarecrowParticipantRows.canonicalName(turn.speakerName) != "",
              !isPlaceholderName(turn.speakerName),
              let speaker = snapshot.speakers.first(where: { $0.id == speakerID }),
              !speaker.isPlaceholder, !speaker.isProvisional, !speaker.isDefault,
              !speaker.isConfigured, !speaker.isRoster,
              // A detection may have renamed the voice since this row was drawn.
              Self.identity(speaker.name) == Self.identity(turn.speakerName) else { return false }
        let identity = Self.identity(turn.speakerName)
        return !snapshot.roster.contains { $0.id == speakerID || Self.identity($0.name) == identity }
    }

    /// The tooltip and accessibility hint for an eligible chip.
    public static func help(name: String) -> String { "Add \(name) to Participants" }
}
