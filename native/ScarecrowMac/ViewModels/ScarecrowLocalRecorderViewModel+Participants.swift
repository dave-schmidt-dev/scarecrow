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

    /// Holds Participants typed before Record. An empty value clears the staged list.
    public func stageParticipants(_ text: String) {
        guard canStageParticipants else { return }
        let value = text.trimmingCharacters(in: .whitespacesAndNewlines)
        stagedParticipants = value.isEmpty ? nil : value
        participantsFlushFailed = false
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

    /// Reads the Participants warning off a recorder reply. A new Participants note replaces the
    /// previous verdict; an edit or delete only clears it when it touched the Participants note.
    func applyParticipantsReply(_ event: ScarecrowBridgeEvent) {
        guard event.success != false, let command = event.responseCommand else { return }
        let warned = event.responseWarnings.contains("participants_over_limit")
        switch command {
        case "speaker":
            participantsOverLimit = warned
        case "annotation_update", "annotation_delete":
            if warned {
                participantsOverLimit = true
            } else if speakersMutationAwaitingReply {
                participantsOverLimit = false
            }
            speakersMutationAwaitingReply = false
        default:
            break
        }
    }
}
