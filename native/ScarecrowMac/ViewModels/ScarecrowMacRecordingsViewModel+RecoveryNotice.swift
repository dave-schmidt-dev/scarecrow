import Foundation

/// The Capture banner's dismissal, kept per library folder.
extension ScarecrowMacRecordingsViewModel {
    /// Every recording the banner is about.
    public var recoveryNoticeIDs: Set<String> {
        Set(rows.filter(\.needsRecovery).map(\.id))
    }

    /// True once the owner dismissed the banner for every recording it would list.
    public var isRecoveryNoticeDismissed: Bool {
        recoveryNoticeDismissal.hides(recoveryNoticeIDs)
    }

    /// Hides the banner until a recording that is not listed now needs recovery.
    public func dismissRecoveryNotice() {
        var next = recoveryNoticeDismissal
        next.dismiss(recoveryNoticeIDs)
        recoveryNoticeDismissal = next
        recoveryDismissalStore.save(next)
    }
}
