import Foundation
import ScarecrowShared

extension ScarecrowLocalRecorderViewModel {
    /// Only complete coherent snapshots replace content; partial activity is live.
    public func applyLiveSummary(_ summary: ScarecrowLiveSummary) {
        if let current = annotationSessionID, summary.sessionID != current { return }
        if summary.activityOnly {
            if liveSummaryAssembly.pendingRevision == summary.revision, liveSummaryPendingUpdatedAt == summary.updatedAt {
                liveSummaryPendingActivity = summary
            }
            if let existing = liveSummary, existing.sessionID == summary.sessionID,
               existing.revision == summary.revision, existing.updatedAt == summary.updatedAt {
                liveSummary = existing.retainingContent(from: summary)
            } else if liveSummary == nil, summary.revision == 0, summary.updatedAt.timeIntervalSince1970 == 0 {
                liveSummary = summary
            }
            return
        }
        if let existing = liveSummary {
            if existing.sessionID == summary.sessionID, summary.revision < existing.revision { return }
            if existing.sessionID != summary.sessionID { resetLiveSummaryTransport() }
        }
        if let pending = liveSummaryAssembly.pendingRevision, summary.revision < pending {
            if let existing = liveSummary, summary.revision == existing.revision,
               summary.updatedAt == existing.updatedAt {
                liveSummary = existing.retainingContent(from: summary)
            }
            return
        }
        if let error = summary.transportError {
            liveSummaryAssembly.reset()
            liveSummaryPendingActivity = nil
            liveSummaryPendingUpdatedAt = nil
            liveSummaryAssemblyTimeout?.cancel()
            liveSummaryAssemblyTimeout = nil
            retainLiveSummaryAfterTransportFailure(summary)
            if error == "capacity" {
                liveSummaryRecoveryTask?.cancel()
                liveSummaryRecoveryTask = nil
                liveSummaryRecoveryKey = "\(summary.sessionID)#\(summary.revision)"
                liveSummaryRecoveryAttempts = 2
                ScarecrowLog.shared.warning(ScarecrowLogCategory.bridge, "live_summary_transport outcome=capacity revision=\(summary.revision)")
            } else {
                scheduleLiveSummaryRecovery(summary)
            }
            return
        }
        guard summary.chunk != nil else {
            // An old same-revision activity event must not discard a newer transfer.
            if let existing = liveSummary, existing.sessionID == summary.sessionID,
               summary.revision == existing.revision, liveSummaryAssembly.hasPending {
                liveSummary = existing.retainingContent(from: summary)
                return
            }
            resetLiveSummaryTransport()
            liveSummary = summary
            return
        }
        let previousID = liveSummaryAssembly.snapshotID
        switch liveSummaryAssembly.accept(summary) {
        case .complete(let complete):
            resetLiveSummaryRecovery()
            liveSummaryAssemblyTimeout?.cancel()
            liveSummaryAssemblyTimeout = nil
            if let activity = liveSummaryPendingActivity,
               activity.sessionID == complete.sessionID, activity.revision == complete.revision,
               activity.updatedAt == complete.updatedAt {
                liveSummary = complete.retainingContent(from: activity)
            } else { liveSummary = complete }
            liveSummaryPendingActivity = nil
            liveSummaryPendingUpdatedAt = nil
        case .recovery:
            liveSummaryPendingActivity = nil
            liveSummaryPendingUpdatedAt = nil
            liveSummaryAssemblyTimeout?.cancel()
            liveSummaryAssemblyTimeout = nil
            retainLiveSummaryAfterTransportFailure(summary)
            scheduleLiveSummaryRecovery(summary)
        case .waiting:
            liveSummaryPendingUpdatedAt = summary.updatedAt
            if let activity = liveSummaryPendingActivity,
               (activity.sessionID != summary.sessionID || activity.revision != summary.revision || activity.updatedAt != summary.updatedAt) {
                liveSummaryPendingActivity = nil
            }
            if let existing = liveSummary, summary.revision == existing.revision,
               summary.updatedAt == existing.updatedAt {
                liveSummary = existing.retainingContent(from: summary)
            }
            if previousID != liveSummaryAssembly.snapshotID { armLiveSummaryAssemblyTimeout(summary) }
        case .ignored:
            break
        }
    }

    func resetLiveSummaryTransport() {
        liveSummaryAssemblyTimeout?.cancel()
        liveSummaryAssemblyTimeout = nil
        liveSummaryAssembly = ScarecrowLiveSummaryAssembly()
        liveSummaryPendingActivity = nil
        liveSummaryPendingUpdatedAt = nil
        resetLiveSummaryRecovery()
    }

    private func resetLiveSummaryRecovery() {
        liveSummaryRecoveryTask?.cancel()
        liveSummaryRecoveryTask = nil
        liveSummaryRecoveryKey = nil
        liveSummaryRecoveryAttempts = 0
    }

    private func retainLiveSummaryAfterTransportFailure(_ incoming: ScarecrowLiveSummary) {
        if let existing = liveSummary, existing.sessionID == incoming.sessionID {
            liveSummary = existing.retainingContent(from: incoming, warning: "summary_transport_unavailable")
        } else {
            liveSummary = ScarecrowLiveSummary(sessionID: incoming.sessionID,
                revision: incoming.revision, updatedAt: incoming.updatedAt,
                activity: nil, warnings: ["summary_transport_unavailable"])
        }
    }

    private func armLiveSummaryAssemblyTimeout(_ incoming: ScarecrowLiveSummary) {
        liveSummaryAssemblyTimeout?.cancel()
        let identity = liveSummaryAssembly.snapshotID
        liveSummaryAssemblyTimeout = Task { [weak self] in
            do { try await Task.sleep(nanoseconds: 30_000_000_000) } catch { return }
            guard let self, self.liveSummaryAssembly.snapshotID == identity else { return }
            self.expireLiveSummaryAssembly(at: Date(), incoming: incoming)
        }
    }

    func expireLiveSummaryAssembly(at now: Date, incoming: ScarecrowLiveSummary) {
        guard liveSummaryAssembly.expire(at: now) else { return }
        liveSummaryPendingActivity = nil
        liveSummaryPendingUpdatedAt = nil
        liveSummaryAssemblyTimeout?.cancel()
        liveSummaryAssemblyTimeout = nil
        retainLiveSummaryAfterTransportFailure(incoming)
        scheduleLiveSummaryRecovery(incoming)
    }

    /// At most two recoveries for a session/revision; capacity never auto-retries.
    func scheduleLiveSummaryRecovery(_ incoming: ScarecrowLiveSummary) {
        let key = "\(incoming.sessionID)#\(incoming.revision)"
        if liveSummaryRecoveryKey != key {
            liveSummaryRecoveryTask?.cancel()
            liveSummaryRecoveryTask = nil
            liveSummaryRecoveryKey = key
            liveSummaryRecoveryAttempts = 0
        }
        guard liveSummaryRecoveryTask == nil, liveSummaryRecoveryAttempts < 2 else { return }
        liveSummaryRecoveryAttempts += 1
        ScarecrowLog.shared.warning(ScarecrowLogCategory.bridge, "live_summary_transport outcome=recovery revision=\(incoming.revision) attempt=\(liveSummaryRecoveryAttempts)")
        let delay: UInt64 = liveSummaryRecoveryAttempts == 1 ? 250_000_000 : 1_000_000_000
        liveSummaryRecoveryTask = Task { [weak self] in
            do { try await Task.sleep(nanoseconds: delay) } catch { return }
            guard let self, self.liveSummaryRecoveryKey == key else { return }
            self.liveSummaryRecoveryTask = nil
            guard self.annotationSessionID == incoming.sessionID else { return }
            self.requestLiveSummarySnapshot(force: true)
        }
    }

    /// Read-only snapshot command also recovers reconnects and mirror gaps.
    func requestLiveSummarySnapshot(force: Bool = false) {
        guard let session = annotationSessionID, !session.isEmpty else { return }
        guard force || liveSummarySnapshotRequestedSession != session else { return }
        liveSummarySnapshotRequestedSession = session
        Task { [weak self] in
            _ = try? await self?.bridge.sendDocumentCommand(
                name: "live_summary_snapshot", payload: ["session_id": session], requestID: UUID().uuidString)
        }
    }
}
