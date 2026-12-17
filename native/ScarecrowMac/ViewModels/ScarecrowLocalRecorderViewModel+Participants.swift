import Foundation
import ScarecrowShared

/// Participants: the Speakers note, which the owner can now type before Record.
extension ScarecrowLocalRecorderViewModel {
    /// Idle states in which the next session's Participants can be typed ahead of Record.
    public var canStageParticipants: Bool {
        [.idle, .stopped, .discarded].contains(runtimeState)
    }

    /// Name and Context freeze when Start begins, so its payload and queued note agree.
    public var canStagePrecallInfo: Bool { canStageParticipants && !isStarting }

    /// Keeps the next call's metadata in this app instance, without changing saved defaults.
    public func stagePrecallAnnotation(_ category: ScarecrowMacAnnotationCategory, text: String) {
        guard canStagePrecallInfo else { return }
        let value = text.trimmingCharacters(in: .whitespacesAndNewlines)
        switch category {
        case .name: sessionName = value
        case .context:
            stagedContext = value.isEmpty ? nil : value
            precallContextFlushFailed = false
        default: break
        }
    }

    /// The existing annotation slot serializes Context with Participants after Start.
    private func flushStagedContext() -> Bool {
        guard let text = stagedContext, !precallContextFlushFailed,
              canAnnotate, !startLifecycleLeaseActive else { return false }
        return createAnnotation(.context, text: text, retryWhenBusy: true,
            onFailure: { [weak self] in self?.precallContextFlushFailed = true })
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

    /// Holds Participants typed before Record. An empty value clears the staged list but remains
    /// an explicit choice for this fresh start, so saved Mic preferences stay suppressed.
    public func stageParticipants(_ text: String) {
        guard canStageParticipants else { return }
        let value = text.trimmingCharacters(in: .whitespacesAndNewlines)
        participantsWereExplicitlyStaged = true
        stagedParticipants = value.isEmpty ? nil : value
        participantsFlushFailed = false
    }

    /// A Participants note the recorder confirmed supersedes the list staged before Record: the
    /// editor stops prefilling that list, and a send still waiting cannot replace the newer note.
    func participantsNoteConfirmed() {
        stagedParticipants = nil
        participantsWereExplicitlyStaged = false
    }

    /// Sends the staged Participants once, as soon as the recorder is recording and has finished
    /// starting. A busy recorder gets one resend; any other failure keeps the text staged so the
    /// owner can Save it again from the pane, and nothing is retried on its own.
    func flushStagedParticipants() {
        if flushStagedContext() { return }
        guard let staged = stagedParticipants,
              !participantsFlushInFlight, !participantsFlushFailed,
              canAnnotate, !startLifecycleLeaseActive else { return }
        participantsFlushInFlight = true
        let started = createAnnotation(
            .speakers, text: staged, retryWhenBusy: true,
            onSuccess: { [weak self] _ in
                guard let self else { return }
                participantsFlushInFlight = false
                if stagedParticipants == staged {
                    stagedParticipants = nil
                    participantsWereExplicitlyStaged = false
                }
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

    /// Adds a person through the live Participants note and waits for the roster acknowledgement.
    ///
    /// The popover add needs an active roster. `allowEmptyRoster` lets the one-click add start
    /// the first Participants list; it still needs a live snapshot for the current session.
    func addParticipant(
        name: String, source: String?, rosterTimeout: Duration = .seconds(10), allowEmptyRoster: Bool = false
    ) async throws -> String {
        let value = ScarecrowParticipantRows.canonicalName(name)
        guard !value.isEmpty else {
            throw ScarecrowBridgeClientError.commandFailed("Enter a participant name.", code: "invalid_name")
        }
        guard canAnnotate, let session = annotationSessionID, !session.isEmpty,
              let initialSnapshot = liveSpeakers,
              initialSnapshot.sessionID == nil || initialSnapshot.sessionID == session,
              initialSnapshot.isRosterActive || allowEmptyRoster else {
            throw ScarecrowBridgeClientError.commandFailed(
                Self.participantsRosterUnavailableCopy, code: "roster_unavailable")
        }
        if let duplicate = initialSnapshot.roster.first(where: {
            ScarecrowParticipantRows.identity($0.name) == ScarecrowParticipantRows.identity(value)
        }) {
            return duplicate.id
        }
        guard initialSnapshot.roster.count < ScarecrowParticipantRows.maximumRows else {
            throw ScarecrowBridgeClientError.commandFailed(
                Self.participantsOverLimitCopy, code: "participants_over_limit")
        }

        let epoch = annotationEpoch
        let clock = ContinuousClock()
        let deadline = clock.now.advanced(by: rosterTimeout)
        func requireCurrentSession() throws {
            guard annotationEpoch == epoch, annotationSessionID == session, canAnnotate else {
                throw ScarecrowBridgeClientError.commandFailed(
                    "The recording changed before the participant was added.", code: "invalid_state")
            }
        }

        let selected = ScarecrowParticipantRows.latestSaved(in: savedAnnotations)
        let target = ScarecrowParticipantRows.editTarget(
            selected: selected, saved: savedAnnotations, canAnnotate: canAnnotate)
        let route = ScarecrowParticipantRows.saveRoute(
            selected: target, saved: savedAnnotations, canAnnotate: canAnnotate, canStage: false)
        let note = target?.text ?? ""
        var rows = ScarecrowParticipantRows(rows: ScarecrowParticipantRows.parse(note))
        guard rows.canAddRow else {
            throw ScarecrowBridgeClientError.commandFailed(
                Self.participantsOverLimitCopy, code: "participants_over_limit")
        }
        guard let rowID = rows.addRow() else {
            throw ScarecrowBridgeClientError.commandFailed(
                Self.participantsOverLimitCopy, code: "participants_over_limit")
        }
        let side: ScarecrowParticipantRow.Side = ["sys", "system"].contains((source ?? "mic").lowercased())
            ? .system : .mic
        rows.setSide(side, for: rowID)
        rows.setName(value, for: rowID)

        let previousOverLimit = participantsOverLimit
        let previousUnavailable = participantsRosterUnavailable
        participantsOverLimit = false
        participantsRosterUnavailable = false
        var saveCompleted: Bool?
        switch route {
        case .update(let annotation):
            guard !isAnnotationMutationInFlight else {
                participantsOverLimit = previousOverLimit
                participantsRosterUnavailable = previousUnavailable
                throw ScarecrowBridgeClientError.commandFailed("A Participants save is already in progress.", code: "invalid_state")
            }
            updateAnnotation(annotation, text: rows.note, onSuccess: { _ in
                saveCompleted = true
            }, onFailure: {
                saveCompleted = false
            })
        case .create:
            let started = createAnnotation(.speakers, text: rows.note, onSuccess: { _ in
                saveCompleted = true
            }, onFailure: {
                saveCompleted = false
            })
            guard started else {
                participantsOverLimit = previousOverLimit
                participantsRosterUnavailable = previousUnavailable
                throw ScarecrowBridgeClientError.commandFailed("The Participants note could not be saved.", code: "save_failed")
            }
        case .stage:
            participantsOverLimit = previousOverLimit
            participantsRosterUnavailable = previousUnavailable
            throw ScarecrowBridgeClientError.commandFailed(
                "A live recording is required to add a participant.", code: "invalid_state")
        }

        while saveCompleted == nil {
            try requireCurrentSession()
            guard clock.now < deadline else {
                participantsOverLimit = previousOverLimit
                participantsRosterUnavailable = previousUnavailable
                throw ScarecrowBridgeClientError.commandFailed(
                    "The Participants save was not acknowledged in time.", code: "timeout")
            }
            try await Task.sleep(for: .milliseconds(20))
        }
        try requireCurrentSession()
        guard saveCompleted == true else {
            participantsOverLimit = previousOverLimit
            participantsRosterUnavailable = previousUnavailable
            throw ScarecrowBridgeClientError.commandFailed("The Participants note could not be saved.", code: "save_failed")
        }

        while true {
            try requireCurrentSession()
            if participantsOverLimit {
                throw ScarecrowBridgeClientError.commandFailed(
                    Self.participantsOverLimitCopy, code: "participants_over_limit")
            }
            if participantsRosterUnavailable {
                throw ScarecrowBridgeClientError.commandFailed(
                    Self.participantsRosterUnavailableCopy, code: "roster_unavailable")
            }
            if let snapshot = liveSpeakers,
               (snapshot.sessionID == nil || snapshot.sessionID == session),
               let member = snapshot.roster.first(where: {
                   ScarecrowParticipantRows.identity($0.name) == ScarecrowParticipantRows.identity(value)
               }) {
                return member.id
            }
            guard clock.now < deadline else {
                throw ScarecrowBridgeClientError.commandFailed(
                    Self.participantsRosterUnavailableCopy, code: "roster_unavailable")
            }
            try await Task.sleep(for: .milliseconds(20))
        }
    }
}

extension ScarecrowLocalRecorderViewModel {
    /// Fetch source-bound metadata into an editor draft without replacing typed values.
    func participantRowsWithMetadata(_ rows: ScarecrowParticipantRows) async throws -> ScarecrowParticipantRows {
        guard canAnnotate, let session = annotationSessionID else { throw ScarecrowBridgeClientError.unsupportedDocuments }
        let epoch = annotationEpoch
        let capture = captureEpoch
        let response = try await bridge.sendDocumentCommand(name: "live_speaker_op", payload: ["op": "snapshot"], requestID: UUID().uuidString)
        guard response.ok, epoch == annotationEpoch, capture == captureEpoch, annotationSessionID == session,
              let context = response.payloadDictionary["participant_metadata_context"] as? [String: Any],
              let members = response.payloadDictionary["roster"] as? [[String: Any]] else {
            throw ScarecrowBridgeClientError.commandFailed("Participants changed. Your draft is kept; reopen the list.", code: "stale")
        }
        var draft = rows
        let metadata = (response.payloadDictionary["participant_metadata"] as? [String: Any]).flatMap(ScarecrowParticipantMetadataEnvelope.decode)
        try draft.bindMetadata(context: context, members: members, metadata: metadata)
        return draft
    }
    /// Organization-only saves emit a separate operation and retain every current ls ID.
    func saveParticipantMetadata(_ rows: ScarecrowParticipantRows) async -> Bool {
        guard canAnnotate, !isAnnotationMutationInFlight, let session = annotationSessionID else {
            annotationNoticeIsError = true
            errorMessage = "Organization could not be saved. Your draft is kept; wait for the recorder and retry."
            return false
        }
        let epoch = annotationEpoch
        let capture = captureEpoch
        isAnnotationMutationInFlight = true
        defer {
            if epoch == annotationEpoch, capture == captureEpoch, annotationSessionID == session {
                isAnnotationMutationInFlight = false
            }
        }
        do {
            let draft = try await participantRowsWithMetadata(rows)
            let metadata = try draft.metadataEnvelope()
            let response = try await bridge.sendDocumentCommand(name: "live_speaker_op",
                payload: ["op": "participant_metadata", "metadata": metadata.dictionary], requestID: UUID().uuidString)
            guard epoch == annotationEpoch, capture == captureEpoch, annotationSessionID == session, response.ok else {
                throw ScarecrowBridgeClientError.commandFailed(response.error ?? "Participants changed. Your organization draft is kept.", code: response.errorCode)
            }
            annotationNoticeIsError = false; errorMessage = nil
            return true
        } catch {
            annotationNoticeIsError = true
            errorMessage = "Organization could not be saved. Your draft is kept. \(error.localizedDescription)"
            return false
        }
    }

    /// Annotation callbacks run before their mutation defer; resume on the next actor turn.
    func saveParticipantMetadataAfterAnnotation(_ rows: ScarecrowParticipantRows,
        annotation: ScarecrowMacSavedAnnotation, epoch: Int, capture: Int, session: String?) async -> Bool {
        await Task.yield()
        guard !Task.isCancelled, epoch == annotationEpoch, capture == captureEpoch,
              session == annotationSessionID,
              ScarecrowParticipantRows.latestSaved(in: savedAnnotations) == annotation else {
            annotationNoticeIsError = true
            errorMessage = "Participants changed before organization could be saved. Your draft is kept; review and retry."
            return false
        }
        return await saveParticipantMetadata(rows)
    }
}
