import Foundation

extension ScarecrowLocalRecorderViewModel {
    /// Stores the latest summary for the active session. A summary for another
    /// session is ignored, a newer revision replaces an older one, and an older
    /// revision is dropped. A new session replaces whatever was shown before.
    public func applyLiveSummary(_ summary: ScarecrowLiveSummary) {
        if let current = annotationSessionID, summary.sessionID != current { return }
        if let existing = liveSummary,
           existing.sessionID == summary.sessionID,
           summary.revision < existing.revision {
            return
        }
        liveSummary = summary
    }

    /// Requests a read-only summary snapshot once per session, and again after
    /// a mirror resync, so the panel restores after a reconnect.
    func requestLiveSummarySnapshot(force: Bool = false) {
        guard let session = annotationSessionID, !session.isEmpty else { return }
        guard force || liveSummarySnapshotRequestedSession != session else { return }
        liveSummarySnapshotRequestedSession = session
        Task { [weak self] in
            _ = try? await self?.bridge.sendDocumentCommand(
                name: "live_summary_snapshot",
                payload: ["session_id": session],
                requestID: UUID().uuidString)
        }
    }
}
