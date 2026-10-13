import Foundation
import ScarecrowShared

/// Participants: the Speakers note, which the owner can now type before Record.
extension ScarecrowLocalRecorderViewModel {
    /// Idle states in which the next session's Participants can be typed ahead of Record.
    public var canStageParticipants: Bool {
        [.idle, .stopped, .discarded].contains(runtimeState)
    }

    /// Participants are editable while idle (staged) or recording (sent straight away).
    public var canEditParticipants: Bool { canAnnotate || canStageParticipants }

    /// What the Participants pane offers for recalled names.
    public enum RecalledNamesOffer: Equatable, Sendable {
        /// Nothing was recalled.
        case none
        /// The editor is empty, so the recalled names may be loaded into it.
        case use
        /// The editor holds a draft: the names are shown for reading and the draft is untouched.
        case keptForReading
    }

    /// Recalled names are only ever offered into an empty editor, so recall never overwrites
    /// Participants the owner typed or staged.
    public static func recalledNamesOffer(notice: String, hints: String, draft: String) -> RecalledNamesOffer {
        guard notice.hasPrefix("Recalled from"), !hints.isEmpty else { return .none }
        return draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ? .use : .keptForReading
    }

    /// Plain copy for `participants_over_limit`, shown wherever Participants are edited.
    public static let participantsOverLimitCopy =
        "More than 12 participants. Scarecrow will not limit speakers to this list."

    /// Plain copy for `roster_unavailable`: the note was stored, the labels did not follow it.
    public static let participantsRosterUnavailableCopy =
        "Participants were saved, but speaker labels could not switch to this list. Try saving again."

    /// Holds Participants typed before Record. An empty value clears the staged list.
    public func stageParticipants(_ text: String) {
        guard canStageParticipants else { return }
        let value = text.trimmingCharacters(in: .whitespacesAndNewlines)
        stagedParticipants = value.isEmpty ? nil : value
        participantsFlushFailed = false
    }

    /// A Participants note the recorder confirmed supersedes the list staged before Record: the
    /// editor stops prefilling that list, and a send still waiting cannot replace the newer note.
    func participantsNoteConfirmed() {
        stagedParticipants = nil
    }

    /// Sends the staged Participants once, as soon as the recorder is recording and has finished
    /// starting. A busy recorder gets one resend; any other failure keeps the text staged so the
    /// owner can Save it again from the pane, and nothing is retried on its own.
    func flushStagedParticipants() {
        guard let staged = stagedParticipants, !participantsFlushInFlight, !participantsFlushFailed,
              canAnnotate, !startLifecycleLeaseActive else { return }
        participantsFlushInFlight = true
        let started = createAnnotation(
            .speakers, text: staged, retryWhenBusy: true,
            onSuccess: { [weak self] _ in
                guard let self else { return }
                participantsFlushInFlight = false
                if stagedParticipants == staged { stagedParticipants = nil }
            },
            onFailure: { [weak self] in
                self?.participantsFlushInFlight = false
                self?.participantsFlushFailed = true
            })
        // Another annotation write holds the slot; it re-runs this when it finishes.
        if !started { participantsFlushInFlight = false }
    }

    /// Reads the Participants warnings off a recorder reply. A new Participants note replaces the
    /// previous verdicts; an edit or delete only replaces them when it touched the Participants
    /// note, and otherwise can only add a warning.
    func applyParticipantsReply(_ event: ScarecrowBridgeEvent) {
        guard event.success != false, let command = event.responseCommand else { return }
        let replacesVerdicts: Bool
        switch command {
        case "speaker":
            replacesVerdicts = true
        case "annotation_update", "annotation_delete":
            replacesVerdicts = speakersMutationAwaitingReply
            speakersMutationAwaitingReply = false
        default:
            return
        }
        let overLimit = event.responseWarnings.contains("participants_over_limit")
        let unavailable = event.responseWarnings.contains("roster_unavailable")
        if replacesVerdicts || overLimit { participantsOverLimit = overLimit }
        if replacesVerdicts || unavailable { participantsRosterUnavailable = unavailable }
    }
}
