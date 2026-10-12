import Foundation
import ScarecrowShared

extension ScarecrowLocalRecorderViewModel {
    public var canUndoSpeakerOp: Bool { !(lastHumanOpID ?? "").isEmpty }

    /// Journal assignments as `[entryID: (speakerID, name)]` for the turn builder.
    public var liveSpeakerTurnMap: [String: (speakerID: String, name: String)] {
        guard let snapshot = liveSpeakers, snapshot.sessionID == nil || snapshot.sessionID == annotationSessionID
        else { return [:] }
        let names = Dictionary(snapshot.speakers.map { ($0.id, $0.name) }, uniquingKeysWith: { first, _ in first })
        var map = snapshot.assignments.mapValues { (speakerID: $0, name: names[$0] ?? "Unidentified") }
        if snapshot.isTruncated {
            for entry in captureLiveMirror?.orderedEntries ?? [] {
                let ids = snapshot.splits[entry.entryID].map { indexes in
                    (1...indexes.count + 1).map { "\(entry.entryID)~\($0)" }
                } ?? [entry.entryID]
                for id in ids where map[id] == nil {
                    map[id] = (speakerID: "unidentified:\(id)", name: "Unidentified")
                }
            }
        }
        return map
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
        if liveSpeakers?.sessionID != snapshot.sessionID { lastHumanOpID = nil }
        liveSpeakers = snapshot
    }

    /// Sends one `live_speaker_op` and adopts the reply snapshot. The UI changes only from snapshots;
    /// the speaker popover awaits this so a failure keeps it open with the error inline.
    @discardableResult
    public func sendSpeakerOp(_ op: ScarecrowLiveSpeakerOp) async throws -> ScarecrowLiveSpeakers {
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
        case .label, .assign, .createAssignment, .unsplit, .merge:
            if let opID = snapshot.opID, !opID.isEmpty { lastHumanOpID = opID }
        case .undo:
            lastHumanOpID = nil
        case .snapshot, .detect:
            break
        }
        return snapshot
    }

    /// Requests a read-only snapshot once per session, and again after a mirror resync.
    func requestSpeakerSnapshot(force: Bool = false) {
        guard let session = annotationSessionID, !session.isEmpty else { return }
        guard force || speakerSnapshotRequestedSession != session else { return }
        speakerSnapshotRequestedSession = session
        Task { [weak self] in _ = try? await self?.sendSpeakerOp(.snapshot()) }
    }
}
