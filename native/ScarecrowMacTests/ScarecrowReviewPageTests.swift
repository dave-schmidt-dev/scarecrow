import AppKit
import SwiftUI
import XCTest
import ScarecrowShared
@testable import ScarecrowMac

/// Records every decision; a test owns every inbound frame.
@MainActor
private final class ReviewBridge: ScarecrowBridgeServing {
    struct Sent {
        let request: ScarecrowBridgeDecisionRequest
        let value: String
        let accepted: Bool
        let note: String?
    }

    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var decisions: [Sent] = []
    var decisionError: Error?
    /// The `op` of every `live_speaker_op` that reached the bridge.
    var speakerOps: [String] = []
    var noteSends: [String] = []
    var documentOperation: ((String, [String: Any], String) throws -> ScarecrowRecordingDocumentResponse)?
    private var sequence = 0

    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws { noteSends.append(command) }
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String,
                      accepted: Bool, note: String?) async throws {
        decisions.append(.init(request: request, value: value, accepted: accepted, note: note))
        if let decisionError { throw decisionError }
    }
    func sendDocumentCommand(name: String, payload: [String: Any],
                             requestID: String) async throws -> ScarecrowRecordingDocumentResponse {
        if name == "live_speaker_op" { speakerOps.append(payload["op"] as? String ?? "") }
        if let documentOperation { return try documentOperation(name, payload, requestID) }
        throw ScarecrowBridgeClientError.unsupportedDocuments
    }

    /// One runtime event, framed as the bridge sends it and decoded by the client's parser.
    func emit(_ name: String, state: String, _ payload: [String: Any]) throws {
        sequence += 1
        onEvent?(try XCTUnwrap(ScarecrowBridgeFrameParser.parse(ReviewWire.frame(name, state: state, payload, sequence: sequence))))
    }

    func ask(_ payload: [String: Any]) throws { try emit("decision_request", state: "processing", payload) }
}

/// Synthetic review frames in the shape `scarecrow/summary_review.py` sends.
private enum ReviewWire {
    static let summary = "## Summary\n\nSynthetic summary."
    static var rows: [[String: Any]] {
        [["text": "synthetic task", "owner": NSNull(), "source": "explicit"],
         ["text": "send the synthetic deck", "owner": NSNull(), "source": "generated"]]
    }

    static func frame(_ name: String, state: String, _ payload: [String: Any], sequence: Int = 1) throws -> Data {
        try JSONSerialization.data(withJSONObject: [
            "protocol": ScarecrowBridgeFrameParser.protocolName, "version": ScarecrowBridgeFrameParser.version,
            "type": "event", "sequence": sequence, "event": name, "state": state,
            "timestamp": 1_791_000_000.0 + Double(sequence), "payload": payload] as [String: Any])
    }

    static func request(_ id: String, tasks: Any = rows, notice: Any = NSNull(),
                        substitutions: [[String: Any]] = []) -> [String: Any] {
        ["request_id": id, "kind": "summary", "prompt": "Review the summary and tasks",
         "options": ["accept", "edit"],
         "context": ["summary": summary, "tasks": tasks, "substitutions": substitutions,
                     "notice": notice, "round": 0] as [String: Any]]
    }

    static func object(_ text: String) throws -> [String: Any] {
        try XCTUnwrap(JSONSerialization.jsonObject(with: Data(text.utf8)) as? [String: Any])
    }

}

@MainActor
final class ScarecrowReviewPageTests: XCTestCase {
    func testFinishedPipelineClearsUnanswerableSpeakerPrompt() throws {
        for success in [false, true] {
            let (bridge, model) = makeModel()
            try bridge.ask(["request_id": "speaker-ended", "kind": "speaker",
                            "prompt": "Name this speaker", "options": [], "context": [:]])
            XCTAssertNotNil(model.pendingDecision)
            try bridge.emit("pipeline_finished", state: "stopped", ["success": success])
            XCTAssertNil(model.pendingDecision)
            XCTAssertTrue(bridge.decisions.isEmpty, "Finishing must not approve a speaker name")
        }
    }

    // MARK: Decode

    func testEpochAppearsOnlyOnRecordingAndActualFeatureFrames() throws {
        let epoch = String(repeating: "a", count: 32)
        for (name, payload, expected) in [
            ("live_speaker_op", ["op": "snapshot"] as [String: Any], false),
            ("recording_read", ["session_id": "synthetic"], true),
            ("live_speaker_op", ["op": "participant_metadata"], true),
            ("live_speaker_op", ["participant_metadata_context": true], true),
        ] {
            let data = try ScarecrowBridgeFrameParser.documentCommand(name, payload: payload,
                requestID: "request", negotiation: (3, epoch))
            let frame = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
            var keys: Set<String> = ["protocol", "version", "type", "command", "request_id", "payload"]
            if expected { keys.insert("recording_document_epoch") }
            XCTAssertEqual(Set(frame.keys), keys)
            XCTAssertEqual(frame["recording_document_epoch"] as? String, expected ? epoch : nil)
        }
    }

    func testTasksDecodeAsRowsWithAFallbackFromPlainStrings() throws {
        let (bridge, model) = makeModel()
        try bridge.ask(ReviewWire.request("review-v2-a-0", tasks: [
            ["text": "send the deck", "owner": "Alderwood", "source": "explicit"],
            "plain string task", ["owner": "No text"], "   ", 7,
        ] as [Any], notice: "correction_failed",
            substitutions: [["from": "Aldewood", "to": "Alderwood", "source": "roster"]]))
        let request = try XCTUnwrap(model.pendingDecision)
        XCTAssertTrue(request.isReview)
        XCTAssertTrue(request.hasFailedCorrection)
        XCTAssertEqual(request.tasks, [
            .init(text: "send the deck", owner: "Alderwood", source: "explicit"),
            .init(text: "plain string task"),
        ])
        XCTAssertEqual(request.substitutions, [.init(from: "Aldewood", to: "Alderwood", source: "roster")])
        XCTAssertEqual(model.currentReviewDraft?.rows.map(\.task.text), ["send the deck", "plain string task"])

        try bridge.ask(["request_id": "review-v2-a-1", "kind": "summary", "prompt": "Review",
                        "options": ["accept"], "context": ["summary": "Body"]])
        XCTAssertNil(model.pendingDecision?.tasks, "An absent tasks key is not an empty list")
        XCTAssertNil(model.pendingDecision?.notice)
        XCTAssertEqual(model.currentReviewDraft?.rows, [])
    }

    // MARK: Answers

    func testAnswersSendOnlyWhatTheOwnerChanged() async throws {
        let untouched = try await answer(.accept) { _ in }
        XCTAssertEqual(untouched.raw, #"{"action":"accept","feedback":"","tasks":null,"summary":null}"#)

        let removedOne = try await answer(.accept) { $0.removeReviewTask($0.currentReviewDraft!.rows[0].id) }
        XCTAssertEqual(removedOne.tasks, [["text": "send the synthetic deck", "owner": NSNull()]])

        let removedEach = try await answer(.accept) { model in
            for row in model.currentReviewDraft!.rows { model.removeReviewTask(row.id) }
        }
        XCTAssertEqual(removedEach.tasks, [], "Removing every row sends tasks: []")

        let noTasks = try await answer(.accept) { $0.clearReviewTasks() }
        XCTAssertEqual(noTasks.tasks, [], "No tasks then Accept sends tasks: []")
        XCTAssertTrue(noTasks.raw.contains(#""tasks":[]"#))

        let restored = try await answer(.accept) { model in
            model.clearReviewTasks()
            model.restoreReviewTasks()
        }
        XCTAssertTrue(restored.object["tasks"] is NSNull, "Restored rows are untouched rows")

        let edited = try await answer(.accept) { model in
            model.reviewDraft?.rows[0].task.text = "  synthetic   task, revised "
            model.reviewDraft?.rows[1].task.owner = " "
        }
        XCTAssertEqual(edited.tasks, [["text": "synthetic task, revised", "owner": NSNull()],
                                      ["text": "send the synthetic deck", "owner": NSNull()]])

        let summary = try await answer(.accept) { $0.reviewDraft?.summary = "## Summary\n\nOwner wording." }
        XCTAssertEqual(summary.object["summary"] as? String, "## Summary\n\nOwner wording.")
        XCTAssertTrue(summary.object["tasks"] is NSNull)

        let corrected = try await answer(.edit) { $0.reviewDraft?.corrections = "  Shorter, please. " }
        XCTAssertEqual(corrected.raw, #"{"action":"edit","feedback":"Shorter, please.","tasks":null,"summary":null}"#)
    }

    func testEditFrameEqualsTheGoldenFixture() async throws {
        let fixtureURL = try XCTUnwrap(Bundle(for: ScarecrowReviewPageTests.self)
            .url(forResource: "unified_review_decision", withExtension: "json"))
        let golden = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(contentsOf: fixtureURL)) as? [String: Any])
        let goldenRequest = try XCTUnwrap(golden["request"] as? [String: Any])
        let expected = try XCTUnwrap(golden["response"] as? [String: Any])
        let (bridge, model) = makeModel()
        try bridge.emit(try XCTUnwrap(goldenRequest["event"] as? String), state: "processing",
                        try XCTUnwrap(goldenRequest["payload"] as? [String: Any]))

        let rows = try XCTUnwrap(model.currentReviewDraft?.rows)
        model.removeReviewTask(rows[0].id)
        model.reviewDraft?.rows[0].task.owner = "Alderwood"
        model.reviewDraft?.corrections = "Name the synthetic owner on the deck task."
        model.applyReviewCorrections()
        let sent = try await waitForDecision(on: bridge)

        let frame = try ScarecrowBridgeFrameParser.decision(sent.request, value: sent.value,
                                                            accepted: sent.accepted, note: sent.note)
        var encoded = try XCTUnwrap(JSONSerialization.jsonObject(with: frame) as? [String: Any])
        var goldenFrame = expected
        XCTAssertEqual(sent.value, expected["value"] as? String, "The value string matches the golden exactly")
        let value = try ReviewWire.object(try XCTUnwrap(encoded.removeValue(forKey: "value") as? String))
        let goldenValue = try ReviewWire.object(try XCTUnwrap(goldenFrame.removeValue(forKey: "value") as? String))
        XCTAssertEqual(value as NSDictionary, goldenValue as NSDictionary)
        XCTAssertEqual(encoded as NSDictionary, goldenFrame as NSDictionary)
    }

    func testAcceptWaitsWhileCorrectionsAreUnsent() async throws {
        let (bridge, model) = makeModel()
        try bridge.ask(ReviewWire.request("review-v2-b-0"))
        model.reviewDraft?.corrections = "Fix the date."
        model.acceptReview()
        XCTAssertEqual(model.errorMessage, ScarecrowLocalRecorderViewModel.reviewUnsentCorrectionsCopy)
        XCTAssertNil(model.reviewSubmission)
        model.reviewDraft?.corrections = ""
        model.applyReviewCorrections()
        XCTAssertEqual(model.errorMessage, "Enter corrections before applying them.")
        for _ in 0..<20 { await Task.yield() }
        XCTAssertTrue(bridge.decisions.isEmpty)
    }

    // MARK: Draft lifecycle

    func testNewAndChangedParticipantsNotesSaveOrganizationAfterAnnotationGateReleases() async throws {
        for updating in [false, true] {
            let (bridge, model) = makeModel()
            model.runtimeState = .recording; model.annotationSessionID = "synthetic"
            if updating { model.savedAnnotations = [.init(command: "speaker", text: #"mic:"Old name""#, elapsed: 0)] }
            var rows = ScarecrowParticipantRows(note: #"mic:"Alice""#)
            rows.setOrganization("Example", for: rows.rows[0].id)
            let note = rows.note
            bridge.documentOperation = { name, payload, requestID in
                XCTAssertEqual(model.savedAnnotations.last?.text, note)
                var result: [String: Any] = [:]
                if payload["op"] as? String == "snapshot" {
                    result = ["participant_metadata_context": ["version": 1, "note_sha256": String(repeating: "a", count: 64), "roster_revision": "roster1"],
                              "roster": [["id": "ls:1", "name": "Alice", "home": "mic"]]]
                } else {
                    let envelope = try XCTUnwrap(payload["metadata"] as? [String: Any])
                    let metadata = try XCTUnwrap(ScarecrowParticipantMetadataEnvelope.decode(envelope))
                    XCTAssertEqual(metadata.participants.first?.organization, "Example")
                    XCTAssertEqual(metadata.participants.first?.memberID, "ls:1")
                }
                return .init(requestID: requestID, command: name, ok: true, state: "recording",
                             payloadData: try JSONSerialization.data(withJSONObject: result))
            }
            ScarecrowMacContentView(model: model).saveParticipants(rows)
            for _ in 0..<200 where !bridge.speakerOps.contains("participant_metadata") { await Task.yield() }
            for _ in 0..<200 where model.isAnnotationMutationInFlight { await Task.yield() }
            XCTAssertEqual(bridge.noteSends, [updating ? "annotation_update" : "speaker"])
            XCTAssertEqual(bridge.speakerOps, ["snapshot", "participant_metadata"])
            XCTAssertNil(model.errorMessage); XCTAssertFalse(model.isAnnotationMutationInFlight)
            XCTAssertEqual(model.savedAnnotations.last?.text, note)
        }
    }

    func testMetadataFollowupRejectsOldSessionCaptureAndAnnotationWithVisibleError() async throws {
        for changed in ["session", "capture", "annotation", "busy"] {
            let (bridge, model) = makeModel()
            model.runtimeState = .recording; model.annotationSessionID = "old"
            let annotation = ScarecrowMacSavedAnnotation(command: "speaker", text: #"mic:"Alice""#, elapsed: 0)
            model.savedAnnotations = [annotation]
            var rows = ScarecrowParticipantRows(note: annotation.text)
            rows.setOrganization("Example", for: rows.rows[0].id)
            let epoch = model.annotationEpoch; let capture = model.captureEpoch
            let task = Task { await model.saveParticipantMetadataAfterAnnotation(rows,
                annotation: annotation, epoch: epoch, capture: capture, session: "old") }
            switch changed {
            case "session": model.annotationEpoch += 1; model.annotationSessionID = "new"
            case "capture": model.captureEpoch += 1
            case "annotation": model.savedAnnotations = []
            default: model.isAnnotationMutationInFlight = true
            }
            let saved = await task.value
            XCTAssertFalse(saved); XCTAssertTrue(bridge.speakerOps.isEmpty)
            XCTAssertNotNil(model.errorMessage); XCTAssertTrue(model.annotationNoticeIsError)
            model.isAnnotationMutationInFlight = false
        }
    }

    func testUnchangedPlainParticipantsSaveDoesNotRequireFeatureBridge() async throws {
        let (bridge, model) = makeModel()
        model.runtimeState = .recording
        model.annotationSessionID = "synthetic"
        let rows = ScarecrowParticipantRows(note: #"mic:"Alice" sys:"Bob""#)
        model.savedAnnotations = [.init(command: "speaker", text: rows.note, elapsed: 0)]
        let view = ScarecrowMacContentView(model: model)
        view.saveParticipants(rows)
        for _ in 0..<20 { await Task.yield() }
        XCTAssertTrue(bridge.speakerOps.isEmpty)
        XCTAssertNil(model.errorMessage)
        XCTAssertFalse(model.isAnnotationMutationInFlight)

        // An existing identity still represents an explicit metadata-clearing draft.
        var row = rows.rows[0]
        row.participantID = UUID()
        let clearing = ScarecrowParticipantRows(rows: [row, rows.rows[1]])
        view.saveParticipants(clearing)
        for _ in 0..<200 where bridge.speakerOps.isEmpty { await Task.yield() }
        XCTAssertEqual(bridge.speakerOps, ["snapshot"])
    }

    func testExpiryShowsKeptGeneratedSummaryAndNoticeWithoutClearingDraft() async throws {
        XCTAssertEqual(ScarecrowLocalRecorderViewModel.reviewTimedOutCopy,
                       "Review timed out. The generated summary and tasks were kept.")
        for acknowledged in [false, true] {
            let (bridge, model) = makeModel()
            try bridge.ask(ReviewWire.request("review-v2-expiry-0"))
            model.reviewDraft?.summary = "Unsent owner wording."
            model.reviewDraft?.corrections = "Keep these corrections."
            if acknowledged {
                model.applyReviewCorrections()
                _ = try await waitForDecision(on: bridge)
            }
            try bridge.emit("state", state: "stopped", ["session_id": ""])
            try bridge.emit("pipeline_finished", state: "stopped", ["success": true, "review_timed_out": true])
            try bridge.emit("lifecycle", state: "stopped", ["action": "stopped"])
            XCTAssertEqual(model.runtimeState, .stopped)
            XCTAssertNil(model.pendingDecision, "An expired request can no longer be answered")
            XCTAssertNil(model.errorMessage)
            XCTAssertEqual(model.reviewDraft?.summary, "Unsent owner wording.")
            XCTAssertEqual(model.reviewDraft?.corrections, "Keep these corrections.")
            let host = mount(model, capture: true)
            for _ in 0..<20 { settle(host); try await Task.sleep(for: .milliseconds(10)) }
            let text = try ScarecrowRenderedText.read(host)
            XCTAssertTrue(text.contains("timed out. The generated summary and tasks were kept."), text)
            XCTAssertTrue(text.contains("Synthetic summary."), text)
            XCTAssertFalse(text.contains("Unsent owner wording."), text)
            XCTAssertFalse(text.contains("Accept"), text)
        }
    }

    func testDraftSurvivesAcknowledgementAndFailures() async throws {
        let (bridge, model) = makeModel()
        try bridge.ask(ReviewWire.request("review-v2-c-0"))
        model.clearReviewTasks()
        model.reviewDraft?.corrections = "Keep this."
        model.applyReviewCorrections()
        _ = try await waitForDecision(on: bridge)
        for _ in 0..<20 { await Task.yield() }
        XCTAssertEqual(model.reviewSubmission, .edit, "Acknowledged: the page waits for the next round")
        XCTAssertEqual(model.currentReviewDraft?.corrections, "Keep this.")
        XCTAssertEqual(model.currentReviewDraft?.rows, [])

        // A send that fails re-enables the page with the draft intact.
        let (failing, other) = makeModel()
        failing.decisionError = ScarecrowBridgeClientError.commandFailed("socket closed")
        try failing.ask(ReviewWire.request("review-v2-d-0"))
        other.reviewDraft?.corrections = "Still here."
        other.applyReviewCorrections()
        _ = try await waitForDecision(on: failing)
        for _ in 0..<20 { await Task.yield() }
        XCTAssertNil(other.reviewSubmission)
        XCTAssertNotNil(other.errorMessage)
        XCTAssertEqual(other.currentReviewDraft?.corrections, "Still here.")

        // A failed run closes the page and keeps the draft by its request id.
        try bridge.emit("pipeline_finished", state: "processing", ["success": false])
        XCTAssertNil(model.pendingDecision)
        XCTAssertNil(model.reviewSubmission)
        XCTAssertEqual(model.reviewDraft?.requestID, "review-v2-c-0")
        XCTAssertEqual(model.reviewDraft?.corrections, "Keep this.")
        // The same request asked again finds it.
        try bridge.ask(ReviewWire.request("review-v2-c-0"))
        XCTAssertEqual(model.currentReviewDraft?.corrections, "Keep this.")
    }

    /// TASK-REVIEW-NOT-SHOWN: the legacy task card re-asks with a notice after a typed
    /// correction it cannot apply; the review page keeps showing its own notice.
    func testTaskCardShowsAFailedTaskCorrectionOnTheReask() async throws {
        let (bridge, model) = makeModel()
        func task(_ id: String, notice: Any) -> [String: Any] {
            ["request_id": id, "kind": "task", "prompt": "Review action items", "options": ["accept", "replace"],
             "context": ["tasks": ["Send synthetic recap"], "notice": notice] as [String: Any]]
        }
        try bridge.ask(task("task-review", notice: NSNull()))
        XCTAssertNil(model.pendingDecisionNotice)
        try bridge.ask(ReviewWire.request("review-v2-t-1", notice: "correction_failed"))
        XCTAssertNil(model.pendingDecisionNotice, "The review page shows its own notice")
        try bridge.ask(task("task-review-1", notice: "correction_failed"))
        XCTAssertEqual(model.pendingDecisionNotice, ScarecrowLocalRecorderViewModel.taskCorrectionFailedCopy)

        let host = mount(model, capture: true)
        let found = await accessibility(host, waitingFor: ["scarecrow.decision.correction-failed"])
        XCTAssertEqual(found.first { $0.id == "scarecrow.decision.correction-failed" }?.label,
                       ScarecrowLocalRecorderViewModel.taskCorrectionFailedCopy, "\(found.map(\.id).sorted())")
    }

    func testFailedCorrectionCarriesTheDraftToTheReaskAndWarnsOnThePage() async throws {
        let (bridge, model) = makeModel()
        try bridge.ask(ReviewWire.request("review-v2-e-0"))
        model.removeReviewTask(try XCTUnwrap(model.currentReviewDraft?.rows.first).id)
        model.reviewDraft?.summary = "## Summary\n\nOwner wording."
        model.reviewDraft?.corrections = "Name the synthetic owner."
        model.applyReviewCorrections()
        _ = try await waitForDecision(on: bridge)

        try bridge.ask(ReviewWire.request("review-v2-e-1", notice: "correction_failed"))
        let draft = try XCTUnwrap(model.currentReviewDraft)
        XCTAssertEqual(draft.requestID, "review-v2-e-1")
        XCTAssertEqual(draft.corrections, "Name the synthetic owner.")
        XCTAssertEqual(draft.summary, "## Summary\n\nOwner wording.")
        XCTAssertEqual(draft.rows.map(\.task.text), ["send the synthetic deck"])
        XCTAssertNil(model.reviewSubmission, "The re-ask can be answered again")

        let host = mount(model)
        let found = await accessibility(host, waitingFor: ["scarecrow.review.correction-failed"])
        XCTAssertEqual(found.first { $0.id == "scarecrow.review.correction-failed" }?.label,
                       ScarecrowLocalRecorderViewModel.reviewCorrectionFailedCopy, "\(found.map(\.id).sorted())")
        let editors = textViews(in: host).map(\.string)
        XCTAssertTrue(editors.contains("Name the synthetic owner."),
                      "The Corrections text is on screen after the re-ask: \(editors)")
        let pixels = try ReviewPixels(host)
        try pixels.retain(as: "review-page-correction-failed")
        XCTAssertNotNil(pixels.bounds(of: ReviewPixels.ink(.scarecrowWarning), tolerance: 0.03),
                        "The warning symbol is drawn in the warning colour")

        // The next answer resends the carried edits under the new id.
        model.applyReviewCorrections()
        let resent = try await waitForDecision(on: bridge, count: 2)
        XCTAssertEqual(resent.request.id, "review-v2-e-1")
        let value = try ReviewWire.object(resent.value)
        XCTAssertEqual(value["feedback"] as? String, "Name the synthetic owner.")
        XCTAssertEqual(value["tasks"] as? [[String: AnyHashable]],
                       [["text": "send the synthetic deck", "owner": NSNull()]])
    }

    func testASuccessfulRoundStartsFreshAndAReplayKeepsTyping() throws {
        let (bridge, model) = makeModel()
        try bridge.ask(ReviewWire.request("review-v2-f-0"))
        model.reviewDraft?.corrections = "Typed before the replay."
        try bridge.ask(ReviewWire.request("review-v2-f-0"))
        XCTAssertEqual(model.currentReviewDraft?.corrections, "Typed before the replay.")

        try bridge.ask(ReviewWire.request("review-v2-f-1", tasks: [ReviewWire.rows[1]]))
        XCTAssertEqual(model.currentReviewDraft?.corrections, "")
        XCTAssertEqual(model.currentReviewDraft?.rows.map(\.task.text), ["send the synthetic deck"])
    }

    // MARK: Rendering

    func testPageRendersTheSummaryRowsAndActions() async throws {
        let (bridge, model) = makeModel()
        try bridge.ask(ReviewWire.request("review-v2-g-0",
            substitutions: [["from": "Aldewood", "to": "Alderwood", "source": "roster"]]))
        let host = mount(model)
        let expected = ["scarecrow.summary-review", "scarecrow.summary-preview", "scarecrow.summary-edit-toggle",
                        "scarecrow.review.no-tasks", "scarecrow.review.corrections", "scarecrow.review.substitutions",
                        "scarecrow.review.apply-corrections", "scarecrow.review.accept", "scarecrow.review.remove-task"]
        let items = await accessibility(host, waitingFor: expected)
        let ids = Set(items.map(\.id))
        for id in expected { XCTAssertTrue(ids.contains(id), "\(id) is on the page: \(ids.sorted())") }
        XCTAssertEqual(items.filter { $0.id == "scarecrow.review.remove-task" }.map(\.label),
                       ["Remove task", "Remove task"])
        XCTAssertEqual(items.filter { $0.id == "scarecrow.review.task-owner" }.map(\.label), ["No owner", "No owner"])
        XCTAssertFalse(ids.contains("scarecrow.review.correction-failed"))
        XCTAssertFalse(ids.contains("scarecrow.review.restore-tasks"), "Restore appears only after a row edit")
        XCTAssertNil(try ReviewPixels(host).bounds(of: ReviewPixels.ink(.scarecrowWarning), tolerance: 0.03),
                     "Without a failed correction nothing draws in the warning colour")

        model.clearReviewTasks()
        let cleared = Set(await accessibility(host, waitingFor: ["scarecrow.review.tasks-empty",
                                                                 "scarecrow.review.restore-tasks"]).map(\.id))
        XCTAssertTrue(cleared.contains("scarecrow.review.restore-tasks"))
        XCTAssertFalse(cleared.contains("scarecrow.review.remove-task"))
        try ReviewPixels(host).retain(as: "review-page-no-tasks")
    }

    // MARK: Speaker edits during Process

    func testSpeakerEditsAreRefusedWithAPlainReasonWhileProcessing() async throws {
        let (bridge, model) = makeModel()
        try bridge.emit("state", state: "recording", ["session_id": "/synthetic/recordings/run"])
        XCTAssertNil(model.speakerEditsUnavailableReason)
        try bridge.emit("state", state: "processing", ["session_id": "/synthetic/recordings/run"])
        XCTAssertEqual(model.speakerEditsUnavailableReason,
                       "Speaker changes are unavailable while the recording processes.")
        do {
            try await model.sendSpeakerOp(.exclude(entryID: "entry-1"))
            XCTFail("An edit while processing must not be sent")
        } catch let error as ScarecrowBridgeClientError {
            XCTAssertEqual(error, .commandFailed(ScarecrowLocalRecorderViewModel.speakerEditsProcessingCopy,
                                                 code: "invalid_state"))
        }
        XCTAssertFalse(bridge.speakerOps.contains("exclude"), "The edit never reached the runtime")
        _ = try? await model.sendSpeakerOp(.snapshot())
        XCTAssertTrue(bridge.speakerOps.contains("snapshot"), "A read-only snapshot still goes")
        try bridge.emit("state", state: "recording", ["session_id": "/synthetic/recordings/next"])
        XCTAssertNil(model.speakerEditsUnavailableReason)
    }

    // MARK: Helpers

    private func makeModel() -> (bridge: ReviewBridge, model: ScarecrowLocalRecorderViewModel) {
        let bridge = ReviewBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge, microphonePermission: CaptureFakePermission())
        model.connectionState = .connected
        addTeardownBlock { @MainActor in model.disconnect() }
        return (bridge, model)
    }

    private struct Answer {
        let raw: String
        let object: [String: Any]
        var tasks: [[String: AnyHashable]]? { object["tasks"] as? [[String: AnyHashable]] }
    }

    /// Asks the synthetic review on a fresh model, applies `edit`, answers, and returns the value.
    private func answer(_ action: ScarecrowReviewAnswer.Action,
                        after edit: (ScarecrowLocalRecorderViewModel) -> Void) async throws -> Answer {
        let (bridge, model) = makeModel()
        try bridge.ask(ReviewWire.request("review-v2-answer-0"))
        edit(model)
        if action == .accept { model.acceptReview() } else { model.applyReviewCorrections() }
        let sent = try await waitForDecision(on: bridge)
        XCTAssertTrue(sent.accepted)
        XCTAssertNil(sent.note)
        return Answer(raw: sent.value, object: try ReviewWire.object(sent.value))
    }

    private func waitForDecision(on bridge: ReviewBridge, count: Int = 1) async throws -> ReviewBridge.Sent {
        for _ in 0..<200 where bridge.decisions.count < count { await Task.yield() }
        XCTAssertEqual(bridge.decisions.count, count)
        return try XCTUnwrap(bridge.decisions.last)
    }

    private func mount(_ model: ScarecrowLocalRecorderViewModel, capture: Bool = false) -> NSView {
        let page: AnyView
        if capture {
            page = AnyView(ScarecrowMacContentView(model: model,
                recordingsDirectory: URL(fileURLWithPath: "/synthetic/recordings")).captureScreen)
        } else {
            let request = model.pendingDecision!
            page = AnyView(ScarecrowReviewPage(model: model, request: request).id(request.id))
        }
        let root = page
            .padding(ScarecrowDesign.Spacing.m)
            .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
            .background(Color.scarecrowBackground)
        let host = NSHostingView(rootView: AnyView(root))
        host.sizingOptions = []
        host.frame = NSRect(x: 0, y: 0, width: 760, height: 720)
        host.appearance = NSAppearance(named: .darkAqua)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        addTeardownBlock { @MainActor in
            window.contentView = nil
            window.close()
        }
        return host
    }

    private func settle(_ host: NSView) {
        host.layoutSubtreeIfNeeded()
        host.window?.displayIfNeeded()
        _ = RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.005))
    }

    private func textViews(in host: NSView) -> [NSTextView] {
        func descendants(_ view: NSView) -> [NSView] { [view] + view.subviews.flatMap(descendants) }
        return descendants(host).compactMap { $0 as? NSTextView }
    }

    /// Identifier and label pairs from the mounted tree, once every one of `ids` is in it.
    /// SwiftUI builds the accessibility tree lazily, so the wait is generous; it ends early.
    private func accessibility(_ host: NSView, waitingFor ids: [String]) async -> [(id: String, label: String)] {
        enableAccessibility()
        let deadline = Date().addingTimeInterval(30)
        var items: [(id: String, label: String)] = []
        repeat {
            settle(host)
            // Hit testing makes SwiftUI build its lazy accessibility nodes; it never clicks.
            for x in stride(from: 40.0, to: host.bounds.width, by: 120) {
                for y in stride(from: 40.0, to: host.bounds.height, by: 120) {
                    _ = host.window?.accessibilityHitTest(NSPoint(x: x, y: y))
                }
            }
            try? await Task.sleep(for: .milliseconds(20))
            items = accessibilityItems(host)
        } while !Set(ids).isSubset(of: items.map(\.id)) && Date() < deadline
        settle(host)
        return items
    }

    /// SwiftUI builds no accessibility tree in this process until an assistive client
    /// (VoiceOver, a window manager) sets `AXEnhancedUserInterface` on the app, which no
    /// client does while the console is locked. Make that same request in-process, and
    /// restore the prior value so later tests inherit nothing.
    private func enableAccessibility() {
        let attribute = "AXEnhancedUserInterface" as NSString
        let set = NSSelectorFromString("accessibilitySetValue:forAttribute:")
        let get = NSSelectorFromString("accessibilityAttributeValue:")
        let prior = NSApp.perform(get, with: attribute)?.takeUnretainedValue() ?? NSNumber(value: false)
        _ = NSApp.perform(set, with: NSNumber(value: true), with: attribute)
        addTeardownBlock { @MainActor in _ = NSApp.perform(set, with: prior, with: attribute) }
    }

    private func accessibilityItems(_ host: NSView) -> [(id: String, label: String)] {
        var seen = Set<ObjectIdentifier>()
        var items: [(id: String, label: String)] = []
        func value(_ object: NSObject, _ key: String) -> AnyObject? {
            let selector = NSSelectorFromString(key)
            guard object.responds(to: selector) else { return nil }
            return object.perform(selector)?.takeUnretainedValue()
        }
        func walk(_ object: NSObject, depth: Int) {
            guard depth < 32, seen.count < 2_000, seen.insert(ObjectIdentifier(object)).inserted else { return }
            if let id = value(object, "accessibilityIdentifier") as? String, !id.isEmpty {
                items.append((id, value(object, "accessibilityLabel") as? String ?? ""))
            }
            if let view = object as? NSView {
                for child in view.subviews { walk(child, depth: depth + 1) }
                for child in NSAccessibility.unignoredChildren(from: view.subviews) as? [NSObject] ?? [] {
                    walk(child, depth: depth + 1)
                }
            }
            for key in ["accessibilityChildren", "accessibilityVisibleChildren", "accessibilityChildrenInNavigationOrder"] {
                for child in value(object, key) as? [NSObject] ?? [] { walk(child, depth: depth + 1) }
            }
            if let actual = NSAccessibility.unignoredDescendant(of: object) as? NSObject,
               actual !== object { walk(actual, depth: depth + 1) }
        }
        // SwiftUI may ignore NSHostingView; the owned fixture window is its entry point.
        // Never traverse NSApplication or another window.
        if let window = host.window { walk(window, depth: 0) }
        walk(host, depth: 0)
        return items
    }
}

/// The mounted page drawn offscreen into sRGB bytes; points use a top-left origin.
@MainActor
private struct ReviewPixels {
    typealias Ink = (r: Double, g: Double, b: Double)
    let width: Int
    let height: Int
    let scale: CGFloat
    let bytes: [UInt8]
    let image: CGImage

    static func ink(_ color: Color) -> Ink {
        guard let value = NSColor(color).usingColorSpace(.sRGB) else { return (0, 0, 0) }
        return (Double(value.redComponent), Double(value.greenComponent), Double(value.blueComponent))
    }

    init(_ host: NSView) throws {
        host.layoutSubtreeIfNeeded()
        let rep = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
        host.effectiveAppearance.performAsCurrentDrawingAppearance { host.cacheDisplay(in: host.bounds, to: rep) }
        let image = try XCTUnwrap(rep.cgImage)
        let space = try XCTUnwrap(CGColorSpace(name: CGColorSpace.sRGB))
        var buffer = [UInt8](repeating: 0, count: image.width * image.height * 4)
        let drawn = buffer.withUnsafeMutableBytes { raw -> Bool in
            guard let context = CGContext(data: raw.baseAddress, width: image.width, height: image.height,
                                          bitsPerComponent: 8, bytesPerRow: image.width * 4, space: space,
                                          bitmapInfo: CGImageAlphaInfo.premultipliedLast.rawValue) else { return false }
            context.draw(image, in: CGRect(x: 0, y: 0, width: image.width, height: image.height))
            return true
        }
        XCTAssertTrue(drawn)
        self.image = image
        width = image.width
        height = image.height
        scale = CGFloat(image.width) / host.bounds.width
        bytes = buffer
    }

    /// Bounds, in points, of opaque pixels within `tolerance` of `ink`; nil below four pixels.
    func bounds(of ink: Ink, tolerance: Double) -> CGRect? {
        let target = [ink.r, ink.g, ink.b].map { $0 * 255 }
        let limit = tolerance * 255
        var minX = width, minY = height, maxX = -1, maxY = -1, count = 0
        for y in 0..<height {
            for x in 0..<width {
                let offset = (y * width + x) * 4
                guard bytes[offset + 3] > 242,
                      abs(Double(bytes[offset]) - target[0]) <= limit,
                      abs(Double(bytes[offset + 1]) - target[1]) <= limit,
                      abs(Double(bytes[offset + 2]) - target[2]) <= limit else { continue }
                count += 1
                minX = min(minX, x); minY = min(minY, y); maxX = max(maxX, x); maxY = max(maxY, y)
            }
        }
        guard count >= 4 else { return nil }
        return CGRect(x: CGFloat(minX) / scale, y: CGFloat(minY) / scale,
                      width: CGFloat(maxX - minX + 1) / scale, height: CGFloat(maxY - minY + 1) / scale)
    }

    /// Writes the offscreen render for review only when the run names an absolute directory.
    func retain(as name: String) throws {
        guard let path = ProcessInfo.processInfo.environment["SCARECROW_REVIEW_PAGE_RENDER_DIR"],
              (path as NSString).isAbsolutePath else { return }
        let png = try XCTUnwrap(NSBitmapImageRep(cgImage: image).representation(using: .png, properties: [:]))
        try png.write(to: URL(fileURLWithPath: path).appendingPathComponent("\(name).png"), options: .atomic)
    }
}

extension ScarecrowReviewPageTests {
    func testRichReviewIdentityEchoesOnlyFromValidDecode() throws {
        let hash = String(repeating: "a", count: 64)
        let binding = ["version_id": "v1", "manifest_digest": hash, "summary_digest": hash,
                       "input_digest": hash, "admission_digest": hash]
        let raw: [String: Any] = ["text": "Keep task", "owner": NSNull(), "source": "generated", "item_id": "stable_task",
                                  "kind": "task", "section": "action_items", "done": true, "item_binding": binding]
        var row = try XCTUnwrap(ScarecrowReviewTask.decodeList([raw])?.first)
        row.text = "Changed wording"
        let answer = ScarecrowReviewAnswer(action: .accept, tasks: [row.normalized])
        let rows = try XCTUnwrap(ReviewWire.object(answer.wireValue)["tasks"] as? [[String: Any]])
        XCTAssertEqual(rows[0]["item_id"] as? String, "stable_task")
        XCTAssertEqual(rows[0]["item_binding"] as? [String: String], binding)
        XCTAssertEqual(rows[0]["done"] as? Bool, true)
        XCTAssertEqual(rows[0]["text"] as? String, "Changed wording")
        for key in ["item_id", "item_binding", "kind", "section", "done"] {
            var bad = raw; bad[key] = NSNull()
            let task = try XCTUnwrap(ScarecrowReviewTask.decodeList([bad])?.first)
            XCTAssertNil(task.richIdentity, key)
            let value = try ReviewWire.object(ScarecrowReviewAnswer(action: .accept, tasks: [task]).wireValue)
            XCTAssertNil((value["tasks"] as? [[String: Any]])?.first?["item_id"])
        }
    }
    func testUntouchedRichReviewTasksRemainNull() throws {
        let hash = String(repeating: "a", count: 64)
        let row: [String: Any] = ["text": "Keep task", "owner": NSNull(), "source": "generated", "item_id": "stable_task",
            "kind": "task", "section": "action_items", "done": false,
            "item_binding": ["version_id": "v1", "manifest_digest": hash, "summary_digest": hash,
                             "input_digest": hash, "admission_digest": hash]]
        let (bridge, model) = makeModel()
        try bridge.ask(ReviewWire.request("rich-review", tasks: [row]))
        let request = try XCTUnwrap(model.pendingDecision)
        let draft = try XCTUnwrap(model.currentReviewDraft)
        XCTAssertTrue(try ReviewWire.object(draft.answer(.accept, for: request).wireValue)["tasks"] is NSNull)
    }
}
