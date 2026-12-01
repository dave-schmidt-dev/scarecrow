import Foundation
import ScarecrowShared

extension ScarecrowLocalRecorderViewModel {
    /// The runtime's refusal while the recording processes (`PROCESSING_REFUSAL` in
    /// `scarecrow/live_speaker_roster.py`), shown beside the disabled speaker controls.
    public static let speakerEditsProcessingCopy = "Speaker changes are unavailable while the recording processes."

    /// Why speaker, roster and remove-line edits are off; nil while they are allowed.
    public var speakerEditsUnavailableReason: String? {
        runtimeState == .processing ? Self.speakerEditsProcessingCopy : nil
    }

    public var canUndoSpeakerOp: Bool { !(lastHumanOpID ?? "").isEmpty }

    /// Journal assignments as `[entryID: (speakerID, name)]` for the turn builder.
    public var liveSpeakerTurnMap: [String: (speakerID: String, name: String)] {
        guard let snapshot = liveSpeakers, snapshot.sessionID == nil || snapshot.sessionID == annotationSessionID
        else { return [:] }
        // Roster members name their own ids first, so a declared name always wins.
        let names = Dictionary(snapshot.roster.map { ($0.id, $0.name) } + snapshot.speakers.map { ($0.id, $0.name) },
                               uniquingKeysWith: { first, _ in first })
        var map = snapshot.assignments.mapValues { (speakerID: $0, name: names[$0] ?? "Unidentified") }
        if snapshot.isTruncated {
            for entry in captureLiveMirror?.orderedEntries ?? [] {
                let ids = snapshot.splits[entry.entryID].map { indexes in
                    (1...indexes.count + 1).map { "\(entry.entryID)~\($0)" }
                } ?? [entry.entryID]
                // A trimmed snapshot dropped these assignments; while a roster is active the
                // audio source's prior member is the best honest answer, not "Unidentified".
                let prior = snapshot.priorMember(forSource: entry.source)
                for id in ids where map[id] == nil {
                    map[id] = prior.map { (speakerID: $0.id, name: $0.name) }
                        ?? (speakerID: "unidentified:\(id)", name: "Unidentified")
                }
            }
        }
        return map
    }

    /// Badge color index per speaker id for the turn builder, from the current session's snapshot.
    public var liveSpeakerColorIndexes: [String: Int] {
        guard let snapshot = liveSpeakers, snapshot.sessionID == nil || snapshot.sessionID == annotationSessionID
        else { return [:] }
        return snapshot.colorIndexes
    }

    /// Transcript lines the owner removed, for the turn builder and the row grouping.
    public var liveExcludedEntries: Set<String> {
        guard let snapshot = liveSpeakers, snapshot.sessionID == nil || snapshot.sessionID == annotationSessionID
        else { return [] }
        return Set(snapshot.excluded)
    }

    /// Journal line splits as `[entryID: [wordIndex]]` for the turn builder.
    public var liveSpeakerSplits: [String: [Int]] {
        guard let snapshot = liveSpeakers, snapshot.sessionID == nil || snapshot.sessionID == annotationSessionID
        else { return [:] }
        return snapshot.splits
    }

    /// Stores the latest snapshot for the active session; snapshots for another session are ignored.
    public func applyLiveSpeakers(_ snapshot: ScarecrowLiveSpeakers) {
        if let current = annotationSessionID, snapshot.sessionID != current { return }
        if liveSpeakers?.sessionID != snapshot.sessionID {
            lastHumanOpID = nil
            removedLines = []
        }
        liveSpeakers = snapshot
        // A line restored by any Undo (here or in the editor) no longer needs a notice.
        let excluded = Set(snapshot.excluded)
        if removedLines.contains(where: { !excluded.contains($0.entryID) }) {
            removedLines.removeAll { !excluded.contains($0.entryID) }
        }
    }

    /// Removes one transcript line from the live view; Undo in the notice brings it back.
    /// A failure is reported in the recorder error area and nothing is hidden. A split part is
    /// never sent: the finished recording only knows whole lines, so the owner rejoins it first.
    public func removeLine(_ entryID: String) async {
        guard !entryID.isEmpty, ScarecrowSpeakerTurn.splitParentID(of: entryID) == nil,
              !removingEntryIDs.contains(entryID),
              !liveExcludedEntries.contains(entryID) else { return }
        removingEntryIDs.insert(entryID)
        defer { removingEntryIDs.remove(entryID) }
        do {
            _ = try await sendSpeakerOp(.exclude(entryID: entryID))
        } catch {
            record(error)
        }
    }

    /// Restores the most recently removed line that is still removed.
    public func undoRemovedLine() async {
        guard let last = removedLines.last, !removingEntryIDs.contains(last.opID) else { return }
        removingEntryIDs.insert(last.opID)
        defer { removingEntryIDs.remove(last.opID) }
        do {
            _ = try await sendSpeakerOp(.undo(targetOpID: last.opID))
        } catch {
            record(error)
        }
    }

    /// Hides the notice without restoring anything; the lines stay removed.
    public func dismissRemovedLines() { removedLines = [] }

    /// Hides the notice `removedLinesClearDelay` after the latest removal; each new removal
    /// restarts the wait. The lines stay removed.
    func scheduleRemovedLinesClear() {
        removedLinesClearTask?.cancel()
        let delay = removedLinesClearDelay
        removedLinesClearTask = Task { [weak self] in
            try? await Task.sleep(for: delay)
            guard !Task.isCancelled, let self else { return }
            self.removedLines = []
        }
    }

    /// Reads saved voice names for one turn; never writes the journal or library.
    public func fetchVoiceSuggestions(
        _ request: ScarecrowVoiceSuggestionRequest
    ) async throws -> ScarecrowVoiceSuggestionReply {
        let requestedSession = annotationSessionID
        let response = try await bridge.sendDocumentCommand(
            name: "live_speaker_op", payload: request.encoded(), requestID: UUID().uuidString)
        guard response.ok else {
            throw ScarecrowBridgeClientError.commandFailed(
                response.error ?? "Saved voice names are unavailable right now.",
                code: response.errorCode)
        }
        let reply = try ScarecrowVoiceSuggestionReply.decode(response.payloadDictionary)
        guard requestedSession == annotationSessionID,
              requestedSession == nil || reply.sessionID == requestedSession else {
            throw ScarecrowBridgeClientError.commandFailed(
                "The recording changed before saved voice names were read.", code: "invalid_state")
        }
        return reply
    }

    /// Sends one `live_speaker_op` and adopts the reply snapshot. The UI changes only from snapshots;
    /// the speaker popover awaits this so a failure keeps it open with the error inline.
    @discardableResult
    public func sendSpeakerOp(_ op: ScarecrowLiveSpeakerOp) async throws -> ScarecrowLiveSpeakers {
        // Backstop for any control still reachable while processing: the runtime refuses the
        // edit anyway, so say why without a round trip. A read-only snapshot is not an edit.
        if let reason = speakerEditsUnavailableReason, Self.isEdit(op) {
            throw ScarecrowBridgeClientError.commandFailed(reason, code: "invalid_state")
        }
        let requestedSession = annotationSessionID
        let response = try await bridge.sendDocumentCommand(
            name: "live_speaker_op", payload: op.encoded(), requestID: UUID().uuidString)
        guard response.ok else {
            throw ScarecrowBridgeClientError.commandFailed(
                response.error ?? "The speaker change was not saved.", code: response.errorCode)
        }
        let snapshot = try ScarecrowLiveSpeakers.decode(response.payloadDictionary)
        guard requestedSession == annotationSessionID,
              requestedSession == nil || snapshot.sessionID == requestedSession else {
            throw ScarecrowBridgeClientError.commandFailed("The recording changed before the speaker edit was acknowledged.", code: "invalid_state")
        }
        applyLiveSpeakers(snapshot)
        // A late reply from another session must not become this session's Undo target.
        guard liveSpeakers == snapshot else { return snapshot }
        switch op {
        case .label, .assign, .assignSavedName, .createAssignment, .unsplit, .merge:
            if let opID = snapshot.opID, !opID.isEmpty { lastHumanOpID = opID }
        case let .exclude(entryID, _, _):
            if let opID = snapshot.opID, !opID.isEmpty {
                lastHumanOpID = opID
                if snapshot.excluded.contains(entryID) {
                    removedLines.append(ScarecrowRemovedLine(entryID: entryID, opID: opID))
                    scheduleRemovedLinesClear()
                }
            }
        case .undo:
            lastHumanOpID = nil
        case .snapshot, .detect, .validateSuggestionBinding:
            break
        }
        return snapshot
    }

    private static func isEdit(_ op: ScarecrowLiveSpeakerOp) -> Bool {
        if case .snapshot = op { return false }
        return true
    }

    /// Requests a read-only snapshot once per session, and again after a mirror resync.
    func requestSpeakerSnapshot(force: Bool = false) {
        guard let session = annotationSessionID, !session.isEmpty else { return }
        guard force || speakerSnapshotRequestedSession != session else { return }
        speakerSnapshotRequestedSession = session
        Task { [weak self] in _ = try? await self?.sendSpeakerOp(.snapshot()) }
    }
}
