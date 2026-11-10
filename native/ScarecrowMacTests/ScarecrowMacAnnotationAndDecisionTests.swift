import CryptoKit
import Foundation
import SwiftUI
import XCTest
@testable @_spi(Testing) import ScarecrowMac
@_spi(Testing) import ScarecrowShared

@MainActor
extension ScarecrowMacTests {
    func testTerminalStateKeepsAnUnansweredSummaryDecisionReadable() {
        let bridge = FakeBridge()
        let model = modelWithLiveSession(bridge)
        let request = ScarecrowBridgeDecisionRequest(
            id: "summary-9", kind: "summary", prompt: "Review generated summary",
            options: ["accept", "edit"], summary: "## Summary\n\nStanding draft")
        bridge.emit(.init(name: "decision_request", state: .processing, text: nil, source: nil,
                          micLevel: nil, systemLevel: nil, elapsed: nil, decision: request))
        XCTAssertEqual(model.currentReviewDraft?.summary, "## Summary\n\nStanding draft")

        // Skip-summary emits pipeline_finished without clearing the request,
        // then the runtime goes terminal. The card is still on screen and the
        // owner has yet to answer it, so its body must survive.
        bridge.emit(.init(name: "pipeline_finished", state: .processing, text: nil, source: nil,
                          micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
                          success: true, summarySkipped: true))
        bridge.emit(.init(name: "lifecycle", state: .stopped, text: nil, source: nil,
                          micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))

        XCTAssertEqual(model.pendingDecision, request)
        XCTAssertEqual(model.currentReviewDraft?.summary, "## Summary\n\nStanding draft")
        // Session drafts are not the decision's, and still clear.
        XCTAssertEqual(model.sessionName, "")
        XCTAssertEqual(model.noteText, "")
        XCTAssertTrue(model.transcriptLines.isEmpty)
    }

    func testFailedAnnotationSendPreservesDraftAndShowsActionableNotice() async {
        let bridge = FakeBridge()
        bridge.commandError = ScarecrowBridgeClientError.commandFailed("socket closed")
        let model = modelWithLiveSession(bridge)
        model.noteText = "Keep this draft"
        model.submitNote()
        await Task.yield()
        XCTAssertEqual(model.noteText, "Keep this draft")
        XCTAssertEqual(
            model.annotationNotice,
            "Couldn’t save notes. Check the recorder and try Save again.")
        XCTAssertTrue(model.annotationNoticeIsError)
        XCTAssertEqual(model.connectionState, .connected)
    }

    func testAnnotationsUseStableCreateIDsAndTargetUpdatesAndDeletes() async throws {
        let bridge = FakeBridge()
        let model = modelWithLiveSession(bridge)

        model.createAnnotation(.notes, text: "First draft")
        await waitForCommandCount(1, on: bridge)
        let created = try XCTUnwrap(model.savedAnnotations.first)
        let create = try XCTUnwrap(bridge.actionCommands.first)
        XCTAssertEqual(create.name, "note")
        XCTAssertEqual(create.payload["annotation_id"], created.id.uuidString)
        XCTAssertEqual(create.payload["source"], "mac")
        XCTAssertEqual(created.text, "First draft")

        model.updateAnnotation(created, text: "Edited draft")
        await waitForCommandCount(2, on: bridge)
        let update = try XCTUnwrap(bridge.actionCommands.last)
        XCTAssertEqual(update.name, "annotation_update")
        XCTAssertEqual(update.payload["annotation_id"], created.id.uuidString)
        XCTAssertNotEqual(update.payload["operation_id"], created.id.uuidString)
        XCTAssertEqual(update.payload["text"], "Edited draft")
        XCTAssertEqual(model.savedAnnotations, [created.updating(text: "Edited draft")])

        let edited = try XCTUnwrap(model.savedAnnotations.first)
        model.deleteAnnotation(edited)
        await waitForCommandCount(3, on: bridge)
        let delete = try XCTUnwrap(bridge.actionCommands.last)
        XCTAssertEqual(delete.name, "annotation_delete")
        XCTAssertEqual(delete.payload["annotation_id"], created.id.uuidString)
        XCTAssertNotNil(delete.payload["operation_id"])
        XCTAssertTrue(model.savedAnnotations.isEmpty)
    }

    func testAnnotationProjectionDoesNotChangeUntilBridgeSucceeds() async {
        let bridge = FakeBridge()
        bridge.commandError = ScarecrowBridgeClientError.commandFailed("socket closed")
        let model = modelWithLiveSession(bridge)

        model.createAnnotation(.notes, text: "Keep local state durable")
        await waitForCommandCount(1, on: bridge)
        XCTAssertTrue(model.savedAnnotations.isEmpty)

        bridge.commandError = nil
        model.createAnnotation(.notes, text: "Durable item")
        await waitForCommandCount(2, on: bridge)
        guard let created = model.savedAnnotations.first else {
            return XCTFail("the successful command should create one local item")
        }

        bridge.commandError = ScarecrowBridgeClientError.commandFailed("socket closed")
        model.updateAnnotation(created, text: "Should not replace")
        await waitForCommandCount(3, on: bridge)
        XCTAssertEqual(model.savedAnnotations, [created])
        model.deleteAnnotation(created)
        await waitForCommandCount(4, on: bridge)
        XCTAssertEqual(model.savedAnnotations, [created])
    }

    func testDelayedAnnotationMutationsFenceDuplicatesAndRecoverAfterSuccess() async throws {
        let bridge = FakeBridge()
        bridge.delaysCommands = true
        let model = modelWithLiveSession(bridge)

        model.createAnnotation(.notes, text: "First draft")
        XCTAssertTrue(model.isAnnotationMutationInFlight)
        XCTAssertEqual(model.annotationMutationLabel, "Saving…")
        model.createAnnotation(.notes, text: "Duplicate")
        await waitForCommandCount(1, on: bridge)
        XCTAssertEqual(bridge.actionCommands.count, 1)
        bridge.resumeCommand()
        await waitForAnnotationMutationToFinish(on: model)
        XCTAssertFalse(model.isAnnotationMutationInFlight)
        XCTAssertNil(model.annotationMutationLabel)
        let created = try XCTUnwrap(model.savedAnnotations.first)

        model.updateAnnotation(created, text: "Edited draft")
        XCTAssertEqual(model.annotationMutationLabel, "Updating…")
        model.updateAnnotation(created, text: "Duplicate edit")
        await waitForCommandCount(2, on: bridge)
        XCTAssertEqual(bridge.actionCommands.count, 2)
        bridge.resumeCommand()
        await waitForAnnotationMutationToFinish(on: model)
        let edited = try XCTUnwrap(model.savedAnnotations.first)
        XCTAssertEqual(edited.text, "Edited draft")

        model.deleteAnnotation(edited)
        XCTAssertEqual(model.annotationMutationLabel, "Deleting…")
        model.deleteAnnotation(edited)
        await waitForCommandCount(3, on: bridge)
        XCTAssertEqual(bridge.actionCommands.count, 3)
        bridge.resumeCommand()
        await waitForAnnotationMutationToFinish(on: model)
        XCTAssertTrue(model.savedAnnotations.isEmpty)
        XCTAssertFalse(model.isAnnotationMutationInFlight)
    }

    // MARK: - Async continuations fenced to their originating session (GitHub issue #1, F3 / row 24)

    func testDelayedCreateAnnotationIsDiscardedAfterSessionResetButStillReenablesControls() async throws {
        let bridge = FakeBridge()
        bridge.delaysCommands = true
        let model = modelWithLiveSession(bridge)

        model.createAnnotation(.notes, text: "Stale draft")
        XCTAssertTrue(model.isAnnotationMutationInFlight)
        await waitForCommandCount(1, on: bridge)

        bridge.emit(.init(
            name: "state", state: .stopped, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
        XCTAssertTrue(model.savedAnnotations.isEmpty)

        bridge.resumeCommand()
        await waitForAnnotationMutationToFinish(on: model)

        XCTAssertFalse(model.isAnnotationMutationInFlight)
        XCTAssertNil(model.annotationMutationLabel)
        XCTAssertTrue(model.savedAnnotations.isEmpty)
        XCTAssertNil(model.annotationNotice)
    }

    func testUpdateAnnotationOnVanishedIDSurfacesANoticeInsteadOfSilentNoOp() async throws {
        let bridge = FakeBridge()
        let model = modelWithLiveSession(bridge)

        model.createAnnotation(.notes, text: "Original")
        await waitForCommandCount(1, on: bridge)
        await waitForAnnotationMutationToFinish(on: model)
        let created = try XCTUnwrap(model.savedAnnotations.first)

        model.refreshAnnotations()
        await waitForAnnotationRequest(on: bridge)

        bridge.delaysCommands = true
        model.updateAnnotation(created, text: "Edited")
        await waitForCommandCount(2, on: bridge)

        // The id vanishes from the local projection while the update is still
        // in flight -- e.g. a replayed snapshot that no longer includes it.
        bridge.emit(.init(
            name: "annotation_snapshot", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            success: true, annotations: [], annotationRevision: 1))
        XCTAssertTrue(model.savedAnnotations.isEmpty)

        bridge.resumeCommand()
        await waitForAnnotationMutationToFinish(on: model)

        XCTAssertTrue(model.annotationNoticeIsError)
        XCTAssertEqual(
            model.annotationNotice,
            "\(created.categoryTitle) was updated, but is no longer in this session’s list.")
        XCTAssertTrue(model.savedAnnotations.isEmpty)
    }

    func testDelayedSubmitDecisionDoesNotClearANewerReplacementDecision() async throws {
        let bridge = FakeBridge()
        let model = modelWithLiveSession(bridge)

        let firstRequest = ScarecrowBridgeDecisionRequest(
            id: "decision-1", kind: "speaker", prompt: "Name speaker", options: ["Dave"])
        bridge.emit(.init(
            name: "decision", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: firstRequest))
        XCTAssertEqual(model.pendingDecision?.id, "decision-1")

        bridge.delaysDecisions = true
        model.resolveDecision(accepted: true)
        await waitForDecisionCount(1, on: bridge)

        let secondRequest = ScarecrowBridgeDecisionRequest(
            id: "decision-2", kind: "speaker", prompt: "Name the next speaker", options: ["Ana"])
        bridge.emit(.init(
            name: "decision", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: secondRequest))
        XCTAssertEqual(model.pendingDecision?.id, "decision-2")

        bridge.resumeDecision()
        for _ in 0..<100 { await Task.yield() }

        XCTAssertEqual(model.pendingDecision?.id, "decision-2")
    }

    func testDelayedAnnotationMutationsRecoverAfterEveryFailure() async throws {
        let bridge = FakeBridge()
        let model = modelWithLiveSession(bridge)
        model.createAnnotation(.notes, text: "Durable item")
        await waitForCommandCount(1, on: bridge)
        await waitForAnnotationMutationToFinish(on: model)
        let created = try XCTUnwrap(model.savedAnnotations.first)

        bridge.delaysCommands = true
        bridge.commandError = ScarecrowBridgeClientError.commandFailed("socket closed")

        model.createAnnotation(.notes, text: "Failed create")
        model.createAnnotation(.notes, text: "Duplicate create")
        await waitForCommandCount(2, on: bridge)
        XCTAssertEqual(bridge.actionCommands.count, 2)
        bridge.resumeCommand()
        await waitForAnnotationMutationToFinish(on: model)
        XCTAssertEqual(model.savedAnnotations, [created])

        model.updateAnnotation(created, text: "Failed update")
        model.updateAnnotation(created, text: "Duplicate update")
        await waitForCommandCount(3, on: bridge)
        XCTAssertEqual(bridge.actionCommands.count, 3)
        bridge.resumeCommand()
        await waitForAnnotationMutationToFinish(on: model)
        XCTAssertEqual(model.savedAnnotations, [created])

        model.deleteAnnotation(created)
        model.deleteAnnotation(created)
        await waitForCommandCount(4, on: bridge)
        XCTAssertEqual(bridge.actionCommands.count, 4)
        bridge.resumeCommand()
        await waitForAnnotationMutationToFinish(on: model)
        XCTAssertEqual(model.savedAnnotations, [created])
        XCTAssertFalse(model.isAnnotationMutationInFlight)
        XCTAssertNil(model.annotationMutationLabel)
        XCTAssertTrue(model.annotationNoticeIsError)
    }

    func testAnnotationPaneCategoryStateAndMomentFlagsRemainAvailable() async throws {
        var pane = ScarecrowMacAnnotationPaneState()
        pane.open(.name)
        XCTAssertEqual(pane.selectedCategory, .name)
        pane.close()
        XCTAssertNil(pane.selectedCategory)
        pane.open(.speakers)
        XCTAssertEqual(pane.selectedCategory, .speakers)
        XCTAssertTrue(ScarecrowMacAnnotationCategory.context.flagsMomentWhenEmpty)
        XCTAssertTrue(ScarecrowMacAnnotationCategory.task.flagsMomentWhenEmpty)
        XCTAssertFalse(ScarecrowMacAnnotationCategory.notes.flagsMomentWhenEmpty)

        let bridge = FakeBridge()
        let model = modelWithLiveSession(bridge)
        model.createAnnotation(.context, text: "")
        await waitForCommandCount(1, on: bridge)
        XCTAssertEqual(bridge.commands.last?.name, "context")
        XCTAssertEqual(bridge.commands.last?.payload["text"], "")
        model.createAnnotation(.task, text: "")
        await waitForCommandCount(2, on: bridge)
        XCTAssertEqual(bridge.commands.last?.name, "task")
        XCTAssertEqual(bridge.commands.last?.payload["text"], "")

        bridge.emit(.init(
            name: "capabilities", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            capabilities: ["speaker_recall"]))
        model.recallSpeakers()
        await waitForCommandCount(3, on: bridge)
        XCTAssertEqual(bridge.commands.last?.name, "speaker_recall")
    }

    // MARK: - Speaker recall timeout outcome (GitHub issue #1, F6a / row 23)

    func testSpeakerRecallTimeoutIsDistinctFromNoMatch() {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: FakeMicrophonePermission(granted: true))
        bridge.emitConnection(.connected)

        bridge.emit(.init(
            name: "speaker_recall", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            recallTimedOut: true))
        XCTAssertEqual(model.speakerRecallNotice, "Speaker recall timed out — try again")

        bridge.emit(.init(
            name: "speaker_recall", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            recallTimedOut: false))
        XCTAssertEqual(model.speakerRecallNotice, "No prior speakers found")
    }

    func testSpeakerRecallHintTakesPrecedenceOverTimeout() {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: FakeMicrophonePermission(granted: true))
        bridge.emitConnection(.connected)

        bridge.emit(.init(
            name: "speaker_recall", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            recallHint: "mic:Dave", recallPriorSession: "old-session",
            recallTimedOut: true))
        XCTAssertEqual(model.speakerRecallNotice, "Recalled from old-session")
        XCTAssertEqual(model.speakerHints, "mic:Dave")
    }

    func testDecisionAndDegradedStateStayVisible() async {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        let request = ScarecrowBridgeDecisionRequest(id: "review-1", kind: "speaker", prompt: "Name speaker", options: ["Dave"])
        bridge.emit(.init(name: "decision_request", state: .processing, text: nil, source: nil, micLevel: nil, systemLevel: nil, elapsed: nil, decision: request))
        XCTAssertEqual(model.pendingDecision, request)
        XCTAssertEqual(model.decisionText, "Dave")
        model.resolveDecision(accepted: true)
        await Task.yield()
        XCTAssertEqual(bridge.decisions.first?.request, request)
        XCTAssertEqual(bridge.decisions.first?.value, "Dave")

        let summaryRequest = ScarecrowBridgeDecisionRequest(
            id: "summary-1", kind: "summary", prompt: "Review generated summary",
            options: ["accept", "edit"], summary: "## Summary\n\nFirst draft")
        bridge.emit(.init(name: "decision_request", state: .processing, text: nil, source: nil,
                          micLevel: nil, systemLevel: nil, elapsed: nil, decision: summaryRequest))
        XCTAssertEqual(model.currentReviewDraft?.summary, "## Summary\n\nFirst draft")
        model.reviewDraft?.summary = "## Summary\n\nRevised draft"
        model.applyReviewCorrections()
        XCTAssertEqual(model.errorMessage, "Enter corrections before applying them.")
        XCTAssertEqual(bridge.decisions.count, 1)
        model.reviewDraft?.corrections = "Shorten the conclusion and correct the date."
        model.applyReviewCorrections()
        XCTAssertEqual(model.reviewSubmission, .edit)
        await waitForDecisionCount(2, on: bridge)
        XCTAssertEqual(
            bridge.decisions.last?.value,
            ###"{"action":"edit","feedback":"Shorten the conclusion and correct the date.","tasks":null,"summary":"## Summary\n\nRevised draft"}"###)
        XCTAssertNil(bridge.decisions.last?.note)
        XCTAssertEqual(model.pendingDecision, summaryRequest)
        XCTAssertEqual(model.currentReviewDraft?.corrections, "Shorten the conclusion and correct the date.")

        let revisedSummaryRequest = ScarecrowBridgeDecisionRequest(
            id: "summary-2", kind: "summary", prompt: "Review generated summary",
            options: ["accept", "edit"], summary: "## Summary\n\nGenerated second draft")
        bridge.emit(.init(name: "decision_request", state: .processing, text: nil, source: nil,
                          micLevel: nil, systemLevel: nil, elapsed: nil, decision: revisedSummaryRequest))
        XCTAssertEqual(model.currentReviewDraft?.summary, "## Summary\n\nGenerated second draft")
        XCTAssertEqual(model.currentReviewDraft?.corrections, "")
        XCTAssertNil(model.reviewSubmission)
        model.acceptReview()
        await waitForDecisionCount(3, on: bridge)
        XCTAssertEqual(
            bridge.decisions.last?.value,
            #"{"action":"accept","feedback":"","tasks":null,"summary":null}"#)
        // The page stays, disabled, until the run ends.
        XCTAssertEqual(model.pendingDecision, revisedSummaryRequest)
        XCTAssertEqual(model.reviewSubmission, .accept)
        bridge.emit(.init(name: "pipeline_finished", state: .processing, text: nil, source: nil,
                          micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil, success: true))
        XCTAssertNil(model.pendingDecision)
        XCTAssertNil(model.reviewDraft)

        bridge.emitConnection(.restarting(attempt: 2, maximum: 5))
        XCTAssertEqual(model.status, "Recorder interrupted — restart 2 of 5")
        bridge.emitConnection(.degraded(.init(
            phase: .launcherValidation, errorKind: .launcherUnavailable, elapsedMilliseconds: 0)))
        XCTAssertEqual(
            model.errorMessage,
            "Recorder session interrupted — recover it from Recordings.")
        XCTAssertEqual(model.status, "Recorder session interrupted — recovery required")

        bridge.emitConnection(.connected)
        XCTAssertEqual(
            model.errorMessage,
            "Recorder session interrupted — recover it from Recordings.")
        XCTAssertEqual(model.status, "Recorder session interrupted — checking recovery…")
    }

    func testFailedPipelineFinishClosesTheReviewButKeepsItsDraft() {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        let request = ScarecrowBridgeDecisionRequest(
            id: "summary-timeout", kind: "summary", prompt: "Review generated summary",
            options: ["accept", "edit"], summary: "## Summary\n\nDraft")
        bridge.emit(.init(
            name: "decision_request", state: .processing, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: request))
        model.reviewDraft?.corrections = "Make it shorter"

        bridge.emit(.init(
            name: "pipeline_finished", state: .processing,
            text: nil, source: nil, micLevel: nil, systemLevel: nil,
            elapsed: nil, decision: nil, success: false))

        XCTAssertNil(model.pendingDecision)
        XCTAssertNil(model.reviewSubmission)
        XCTAssertEqual(model.reviewDraft?.requestID, "summary-timeout")
        XCTAssertEqual(model.reviewDraft?.corrections, "Make it shorter")
    }

    func testProcessingControlCommandsStayAvailableAcrossDecisionKinds() async {
        for kind in ["speaker", "summary", "task"] {
            let bridge = FakeBridge()
            let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
            bridge.emit(.init(
                name: "decision_request", state: .processing, text: nil,
                source: nil, micLevel: nil, systemLevel: nil, elapsed: nil,
                decision: .init(
                    id: "\(kind)-control", kind: kind, prompt: "Review", options: [])))

            model.skipProcessing()
            await Task.yield()

            XCTAssertEqual(bridge.commands.last?.name, "skip_processing")
            XCTAssertEqual(model.pendingProcessingControl, "skip")
            XCTAssertTrue(model.processingProgress?.contains("finishing the current step safely") == true)

            model.discard()
            await Task.yield()
            XCTAssertEqual(bridge.commands.last?.name, "discard_processing")
            XCTAssertEqual(model.pendingProcessingControl, "discard")

            bridge.emit(.init(
                name: "pipeline_finished", state: .discarded, text: nil,
                source: nil, micLevel: nil, systemLevel: nil, elapsed: nil,
                decision: nil, success: true, processingSkipped: false,
                discarded: true))
            XCTAssertNil(model.pendingProcessingControl)
            XCTAssertNil(model.pendingDecision)
            XCTAssertEqual(model.status, "Recording discarded")
        }
    }
}
