import Foundation
import XCTest
@testable import ScarecrowMac

@MainActor
private final class SpeakerLifecycleBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var answered: ((String, Bool) -> Void)?
    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String,
                      accepted: Bool, note: String?) async throws {
        answered?(request.id, accepted)
    }
}

@MainActor
final class ScarecrowSpeakerDecisionLifecycleTests: XCTestCase {
    private func model() -> ScarecrowLocalRecorderViewModel {
        ScarecrowLocalRecorderViewModel(bridge: SpeakerLifecycleBridge(),
            microphonePermission: CaptureFakePermission())
    }

    private func event(_ name: String,
                       step: ScarecrowProcessingStep? = nil) -> ScarecrowBridgeEvent {
        .init(name: name, state: .processing, text: nil, source: nil,
              micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
              processingStep: step)
    }

    private func speaker(_ id: String = "speaker-current") -> ScarecrowBridgeDecisionRequest {
        .init(id: id, kind: "speaker", prompt: "Name the synthetic speaker", options: ["skip"])
    }

    private func progress(_ step: ScarecrowProcessingStep.Step,
                          _ state: ScarecrowProcessingStep.State) -> ScarecrowBridgeEvent {
        event("processing_step", step: .init(step: step, state: state, index: 4, total: 7))
    }

    func testFinishedSpeakerStageRetiresItsPromptAndObsoleteError() {
        for state in [ScarecrowProcessingStep.State.done, .failed, .skipped] {
            let model = model()
            model.pendingDecision = speaker()
            model.decisionText = "Unsubmitted synthetic name"
            model.errorMessage = "unknown decision request"
            model.apply(event: progress(.speakerReview, state))
            XCTAssertNil(model.pendingDecision)
            XCTAssertEqual(model.decisionText, "")
            XCTAssertNil(model.errorMessage)
        }
    }

    func testLaterProcessingStageRetiresOldSpeakerPrompt() {
        for step in [ScarecrowProcessingStep.Step.generate, .review, .publish] {
            let model = model()
            model.pendingDecision = speaker()
            model.apply(event: progress(step, .running))
            XCTAssertNil(model.pendingDecision)
        }
    }

    func testPendingLaterStagesAndActiveSpeakerStageKeepThePrompt() {
        let model = model()
        model.pendingDecision = speaker()
        model.apply(event: progress(.generate, .pending))
        model.apply(event: progress(.speakerReview, .waiting))
        model.apply(event: progress(.speakerReview, .running))
        XCTAssertEqual(model.pendingDecision?.id, "speaker-current")
    }

    func testSpeakerRetirementDoesNotClearSummaryReviewOrItsDraft() {
        let model = model()
        let request = ScarecrowBridgeDecisionRequest(id: "summary", kind: "summary",
            prompt: "Review", options: ["accept", "edit"], summary: "Saved summary", tasks: [])
        model.pendingDecision = request
        model.adoptReviewRequest(request)
        model.reviewDraft?.summary = "Unsent summary edits"
        model.apply(event: progress(.speakerReview, .done))
        model.apply(event: progress(.generate, .running))
        XCTAssertEqual(model.pendingDecision?.id, "summary")
        XCTAssertEqual(model.reviewDraft?.summary, "Unsent summary edits")
    }

    func testSkipSendsAnUnacceptedAnswerAndClearsThePrompt() async {
        let bridge = SpeakerLifecycleBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge,
            microphonePermission: CaptureFakePermission())
        model.pendingDecision = speaker()
        let sent = expectation(description: "Skip sent")
        bridge.answered = { id, accepted in
            XCTAssertEqual(id, "speaker-current")
            XCTAssertFalse(accepted)
            sent.fulfill()
        }
        model.resolveDecision(accepted: false)
        await fulfillment(of: [sent], timeout: 2)
        XCTAssertNil(model.pendingDecision)
        XCTAssertNil(model.errorMessage)
    }
}
