import Foundation
import ScarecrowShared

/// The one after-Stop review page: the owner's draft, its answers and its lifecycle.
///
/// The draft belongs to one request id. A replay of that request keeps it. A
/// `correction_failed` re-ask under a new id inherits all of it (summary edit, rows and
/// Corrections), because the runtime re-asks with the prior summary and tasks. A re-ask without
/// a notice means the previous round succeeded, so it starts fresh from the new context.
/// Neither an acknowledgement, failure nor expiry clears the draft. An answered successful
/// run, discard or skip, or the next recording's start does.
extension ScarecrowLocalRecorderViewModel {
    /// Shown above Corrections when the previous correction could not be applied.
    public static let reviewCorrectionFailedCopy =
        "The last correction could not be applied. The summary and tasks are unchanged. "
        + "Edit the corrections and apply them again, or clear them and accept."
    /// Why Accept waits while Corrections holds text, so typed corrections are never dropped.
    public static let reviewUnsentCorrectionsCopy = "Apply the corrections, or clear them to accept."
    public static let reviewTimedOutCopy = "Review timed out. The generated summary and tasks were kept."
    /// Shown on the task decision card when the previous task correction could not be applied.
    public static let taskCorrectionFailedCopy =
        "The last task correction could not be applied. The tasks are unchanged. "
        + "Type \u{201C}No tasks needed\u{201D} to clear them, or leave this empty and accept to keep them."
    public static let speakerSplitCorrectionFailedCopy =
        "The last speaker correction could not be applied. Your assignments are unchanged. Review the names and word boundary, then try again."

    /// The failure notice for a pending one-shot decision; the review page shows its own.
    public var pendingDecisionNotice: String? {
        guard let request = pendingDecision, !request.isReview, request.hasFailedCorrection else { return nil }
        if request.kind.caseInsensitiveCompare("speaker") == .orderedSame { return Self.speakerSplitCorrectionFailedCopy }
        return Self.taskCorrectionFailedCopy
    }

    /// Sends the structured after-Stop two-person answer with the request's source guards.
    public func submitSpeakerSplitDecision(_ split: ScarecrowSpeakerSplitDecision) {
        guard reviewSubmission == nil, let request = pendingDecision,
              request.kind.caseInsensitiveCompare("speaker") == .orderedSame,
              let evidence = request.speakerEvidence, evidence.supportsTwoPeople,
              evidence.expectedRevision == split.expectedRevision,
              evidence.expectedSourceSHA256 == split.expectedSourceSHA256,
              let value = split.wireValue else { return }
        let requestID = request.id
        reviewSubmission = .accept
        Task {
            do {
                try await bridge.sendDecision(request, value: value, accepted: true, note: nil)
                guard pendingDecision?.id == requestID else { return }
                pendingDecision = nil
                decisionText = ""
                errorMessage = nil
            } catch {
                if pendingDecision?.id == requestID { reviewSubmission = nil }
                record(error)
            }
        }
    }

    /// The draft of the review on screen; nil when no review is pending.
    public var currentReviewDraft: ScarecrowReviewDraft? {
        guard let request = pendingDecision, request.isReview,
              let draft = reviewDraft, draft.requestID == request.id else { return nil }
        return draft
    }

    /// Accepts the summary and tasks as the page shows them.
    public func acceptReview() {
        guard let draft = currentReviewDraft else { return }
        guard !draft.hasCorrections else {
            errorMessage = Self.reviewUnsentCorrectionsCopy
            return
        }
        submitReview(.accept)
    }

    /// Sends Corrections, with any row or summary edits, for a corrected round.
    public func applyReviewCorrections() {
        guard let draft = currentReviewDraft else { return }
        guard draft.hasCorrections else {
            errorMessage = "Enter corrections before applying them."
            return
        }
        submitReview(.edit)
    }

    /// "No tasks": clears every row, so Accept sends `tasks: []`.
    public func clearReviewTasks() { editReviewDraft { $0.rows = [] } }

    /// Puts back the request's rows after edits or removals.
    public func restoreReviewTasks() {
        guard let request = pendingDecision else { return }
        editReviewDraft { $0.restoreRows(from: request) }
    }

    public func removeReviewTask(_ id: UUID) {
        editReviewDraft { $0.rows.removeAll { $0.id == id } }
    }

    /// Seeds or carries the draft for an arriving review request.
    func adoptReviewRequest(_ request: ScarecrowBridgeDecisionRequest) {
        reviewSubmission = nil
        guard reviewDraft?.requestID != request.id else { return }
        if request.hasFailedCorrection, var carried = reviewDraft {
            carried.requestID = request.id
            reviewDraft = carried
        } else {
            reviewDraft = ScarecrowReviewDraft(request: request)
        }
    }

    /// The run's end. A failure closes the page, which can no longer be answered, and keeps the
    /// draft. Expiry closes the page, preserves that draft and shows generated context. An
    /// answered success drops any draft no pending request owns.
    func finishReview(success: Bool, timedOut: Bool = false) {
        let answered = reviewSubmission != nil
        reviewSubmission = nil
        reviewTimedOut = success && timedOut
        reviewTimedOutSummary = reviewTimedOut ? pendingDecision?.summary : nil
        if pendingDecision?.isReview == false || !success || answered || reviewTimedOut {
            pendingDecision = nil
        }
        if success, !reviewTimedOut, reviewDraft?.requestID != pendingDecision?.id {
            reviewDraft = nil
        }
    }

    private func editReviewDraft(_ edit: (inout ScarecrowReviewDraft) -> Void) {
        guard reviewSubmission == nil, var draft = currentReviewDraft else { return }
        edit(&draft)
        reviewDraft = draft
    }

    /// Sends one answer. The page stays, disabled, until the next round or the run's end; a
    /// failed send re-enables it with the draft intact.
    private func submitReview(_ action: ScarecrowReviewAnswer.Action) {
        guard reviewSubmission == nil, let request = pendingDecision, let draft = currentReviewDraft else { return }
        let answer = draft.answer(action, for: request)
        if answer.summary?.isEmpty == true {
            errorMessage = "The summary cannot be empty."
            return
        }
        reviewSubmission = action
        Task {
            do {
                try await bridge.sendReviewDecision(request, answer: answer)
                errorMessage = nil
            } catch {
                if pendingDecision?.id == request.id { reviewSubmission = nil }
                record(error)
            }
        }
    }
}
