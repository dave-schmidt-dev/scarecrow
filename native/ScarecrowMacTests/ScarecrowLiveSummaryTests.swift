import Foundation
import XCTest
@testable import ScarecrowMac

private final class LiveSummaryTestBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var commandNames: [String] = []
    var lastCommandName: String?
    var lastCommandPayload: [String: Any]?

    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {}

    func sendDocumentCommand(
        name: String,
        payload: [String: Any],
        requestID: String
    ) async throws -> ScarecrowRecordingDocumentResponse {
        commandNames.append(name)
        lastCommandName = name
        lastCommandPayload = payload
        return ScarecrowRecordingDocumentResponse(
            requestID: requestID,
            command: name,
            ok: true,
            state: "recording",
            payloadData: Data(),
            errorCode: nil,
            error: nil)
    }
}

@MainActor
final class ScarecrowLiveSummaryTests: XCTestCase {
    private func makeModel(bridge: LiveSummaryTestBridge) -> ScarecrowLocalRecorderViewModel {
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge, microphonePermission: CaptureFakePermission())
        model.connectionState = .connected
        model.runtimeState = .recording
        return model
    }

    private func event(summary: ScarecrowLiveSummary) -> ScarecrowBridgeEvent {
        ScarecrowBridgeEvent(
            name: "live_summary", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            liveSummary: summary)
    }

    private func settle() async {
        try? await Task.sleep(nanoseconds: 50_000_000)
    }

    func testActivityDecodeTimingReasonsAndLegacyCompatibility() throws {
        var payload: [String: Any] = ["session_id": "s1", "revision": 0, "updated_at": 0,
            "sections": ["overview": "Previous notes"],
            "activity": ["phase": "inference", "reason": "new_conversation",
                         "elapsed_seconds": 4, "sampled_at": 100]]
        let summary = try ScarecrowLiveSummary.decode(payload)
        let activity = try XCTUnwrap(summary.activity)
        XCTAssertEqual(activity.elapsed(at: Date(timeIntervalSince1970: 103)), 7)
        XCTAssertEqual(activity.reasonText, "new conversation")
        XCTAssertEqual(summary.overview, "Previous notes")
        payload["activity"] = ["phase": "yielding", "reason": "speaker_changes",
                               "elapsed_seconds": 7, "sampled_at": 100]
        let yielded = try XCTUnwrap(ScarecrowLiveSummary.decode(payload).activity)
        XCTAssertEqual(yielded.elapsed(at: Date(timeIntervalSince1970: 1000)), 7)
        XCTAssertEqual(yielded.reasonText, "speaker changes")
        payload["activity"] = ["phase": "preparing", "reason": "updated_notes_tasks",
                               "elapsed_seconds": Double.nan, "sampled_at": 100]
        XCTAssertNil(try ScarecrowLiveSummary.decode(payload).activity)
        payload.removeValue(forKey: "activity")
        XCTAssertNil(try ScarecrowLiveSummary.decode(payload).activity)
    }

    func testActivityRejectsInvalidTimersAndContentTimestampBounds() throws {
        for value: Any in [true, -1, Double.nan, Double.infinity] {
            let payload: [String: Any] = ["phase": "inference", "reason": "updated_notes_tasks",
                                          "elapsed_seconds": value, "sampled_at": 100]
            XCTAssertNil(ScarecrowLiveSummaryActivity.decode(payload))
            var invalidSample = payload
            invalidSample["elapsed_seconds"] = 0
            invalidSample["sampled_at"] = value
            XCTAssertNil(ScarecrowLiveSummaryActivity.decode(invalidSample))
            XCTAssertThrowsError(try ScarecrowLiveSummary.decode([
                "session_id": "s1", "revision": 0, "updated_at": value]))
        }
    }

    func testStatusOnlySameRevisionPreservesContentAndSessionFence() throws {
        let model = makeModel(bridge: LiveSummaryTestBridge())
        model.annotationSessionID = "s1"
        let payload: [String: Any] = ["session_id": "s1", "revision": 2, "updated_at": 100,
            "sections": ["overview": "Retained notes"],
            "activity": ["phase": "yielding", "reason": "updated_notes_tasks",
                         "elapsed_seconds": 5, "sampled_at": 110]]
        let active = try ScarecrowLiveSummary.decode(payload)
        model.applyLiveSummary(active)
        XCTAssertEqual(model.liveSummary?.activity?.elapsed(at: Date(timeIntervalSince1970: 200)), 5)
        var idle = payload
        idle.removeValue(forKey: "activity")
        model.applyLiveSummary(try ScarecrowLiveSummary.decode(idle))
        XCTAssertNil(model.liveSummary?.activity)
        XCTAssertEqual(model.liveSummary?.overview, "Retained notes")
        XCTAssertEqual(model.liveSummary?.updatedAt, active.updatedAt)
        idle["session_id"] = "old"
        idle["revision"] = 100
        model.applyLiveSummary(try ScarecrowLiveSummary.decode(idle))
        XCTAssertEqual(model.liveSummary?.sessionID, "s1")
    }

    func testExplicitActivityFramesNeverReplaceContentOrCancelAssembly() throws {
        let model = makeModel(bridge: LiveSummaryTestBridge())
        model.annotationSessionID = "s1"
        let content = ScarecrowLiveSummary(sessionID: "s1", revision: 2, updatedAt: Date(timeIntervalSince1970: 100), overview: "Retained notes")
        model.applyLiveSummary(content)
        var frame: [String: Any] = ["session_id": "s1", "revision": 2, "updated_at": 100, "activity_only": true,
            "status": "annotations_unavailable", "warnings": [] as [String], "annotation_status": [["status": "pending"]],
            "activity": ["phase": "inference", "reason": "updated_notes_tasks", "elapsed_seconds": 5, "sampled_at": 110]]
        model.applyLiveSummary(try ScarecrowLiveSummary.decode(frame))
        XCTAssertEqual(model.liveSummary?.overview, content.overview)
        XCTAssertEqual(model.liveSummary?.revision, 2)
        XCTAssertTrue(model.liveSummary?.annotationRefreshPending == true)
        XCTAssertEqual(model.liveSummary?.activity?.phase, "inference")
        let part: [String: Any] = ["session_id": "s1", "schema": 2, "revision": 3, "updated_at": 101, "status": "ok",
            "summary_chunk": ["snapshot_id": "pending", "index": 0, "count": 2],
            "sections": ["overview": "New", "key_points": [], "decisions": [], "action_items": [], "open_questions": []]]
        model.applyLiveSummary(try ScarecrowLiveSummary.decode(part))
        XCTAssertTrue(model.liveSummaryAssembly.hasPending)
        frame["activity"] = NSNull()
        model.applyLiveSummary(try ScarecrowLiveSummary.decode(frame))
        XCTAssertTrue(model.liveSummaryAssembly.hasPending)
        XCTAssertEqual(model.liveSummaryAssembly.snapshotID, "pending")
        XCTAssertNil(model.liveSummary?.activity)
        XCTAssertEqual(model.liveSummary?.overview, "Retained notes")
        let rejected: [[String: Any]] = [["session_id": "other"], ["revision": 1], ["revision": 3], ["updated_at": 99]]
        for changes in rejected {
            var invalid = frame
            invalid.merge(changes) { _, new in new }
            invalid["status"] = "invalid_output"
            model.applyLiveSummary(try ScarecrowLiveSummary.decode(invalid))
            XCTAssertEqual(model.liveSummary?.status, "annotations_unavailable")
            XCTAssertTrue(model.liveSummaryAssembly.hasPending)
        }
        model.resetLiveSummaryTransport()
        model.liveSummary = nil
        model.applyLiveSummary(try ScarecrowLiveSummary.decode(part))
        model.applyLiveSummary(try ScarecrowLiveSummary.decode(frame))
        XCTAssertNil(model.liveSummary)
        XCTAssertTrue(model.liveSummaryAssembly.hasPending)
        var pendingActivity = frame
        pendingActivity["revision"] = 3
        pendingActivity["updated_at"] = 101
        pendingActivity["status"] = "invalid_output"
        model.applyLiveSummary(try ScarecrowLiveSummary.decode(pendingActivity))
        var wrongTimestamp = pendingActivity
        wrongTimestamp["updated_at"] = 99
        wrongTimestamp["status"] = "ok"
        model.applyLiveSummary(try ScarecrowLiveSummary.decode(wrongTimestamp))
        XCTAssertNil(model.liveSummary)
        XCTAssertTrue(model.liveSummaryAssembly.hasPending)
        var lastPart = part
        lastPart.removeValue(forKey: "status")
        lastPart["summary_chunk"] = ["snapshot_id": "pending", "index": 1, "count": 2]
        lastPart["sections"] = ["key_points": [], "decisions": [], "action_items": [], "open_questions": []]
        model.applyLiveSummary(try ScarecrowLiveSummary.decode(lastPart))
        XCTAssertFalse(model.liveSummaryAssembly.hasPending)
        XCTAssertEqual(model.liveSummary?.overview, "New")
        XCTAssertEqual(model.liveSummary?.status, "invalid_output")
        XCTAssertNil(model.liveSummaryPendingActivity)
        model.resetLiveSummaryTransport()
    }

    func testNewerTransportFailureNeverLeavesInferenceOnRetainedContent() throws {
        let model = makeModel(bridge: LiveSummaryTestBridge())
        model.annotationSessionID = "s1"
        model.applyLiveSummary(ScarecrowLiveSummary(sessionID: "s1", revision: 2, updatedAt: Date(timeIntervalSince1970: 100), overview: "Durable"))
        let active: [String: Any] = ["phase": "inference", "reason": "new_conversation", "elapsed_seconds": 5, "sampled_at": 101]
        model.applyLiveSummary(try ScarecrowLiveSummary.decode([
            "session_id": "s1", "revision": 3, "updated_at": 101, "activity": active,
            "summary_transport_error": ["code": "capacity"]]))
        XCTAssertEqual(model.liveSummary?.overview, "Durable")
        XCTAssertEqual(model.liveSummary?.revision, 2)
        XCTAssertNil(model.liveSummary?.activity)
        XCTAssertTrue(model.liveSummary?.warnings.contains("summary_transport_unavailable") == true)
        model.applyLiveSummary(try ScarecrowLiveSummary.decode([
            "session_id": "s1", "revision": 3, "updated_at": 101, "activity_only": true,
            "status": "ok", "warnings": [] as [String], "annotation_status": [] as [[String: Any]], "activity": NSNull()]))
        XCTAssertNil(model.liveSummary?.activity)
        XCTAssertEqual(model.liveSummary?.revision, 2)
        model.resetLiveSummaryTransport()
    }

    // MARK: - Decode

    func testScopedFailuresDecodeIntoPanelWarningLines() throws {
        let cases = [
            ("context_rebase_unavailable", "Earlier notes couldn't be updated for new context or speaker names. Newer notes use them."),
            ("summary_unavailable", "Live summary stopped: the model rejected its output format. Recording continues."),
            ("annotations_stopped", "Notes and tasks can't be folded in for the rest of this recording."),
        ]
        for (code, message) in cases {
            for (warnings, status) in [([code], "ok"), ([], code), ([code], code)] {
                let summary = try ScarecrowLiveSummary.decode([
                    "session_id": "synthetic", "revision": 1, "updated_at": 100,
                    "warnings": warnings, "status": status,
                ])
                XCTAssertEqual(summary.warnings, warnings)
                XCTAssertEqual(summary.status, status)
                XCTAssertEqual(ScarecrowLiveSummaryPanel.warningMessages(summary).map(\.message), [message])
            }
        }
    }

    func testStoppedAnnotationsSuppressRetryAndDuplicateWarning() throws {
        for status in ["ok", "annotations_stopped"] {
            let summary = try ScarecrowLiveSummary.decode([
                "session_id": "synthetic", "revision": 1, "updated_at": 100,
                "status": status,
                "warnings": status == "ok" ? ["annotations_stopped", "annotations_unavailable"] : ["annotations_unavailable"],
                "annotation_status": [["status": "failed"], ["status": "pending"]],
            ])
            let messages = ScarecrowLiveSummaryPanel.warningMessages(summary).map(\.message)
            XCTAssertEqual(messages, ["Notes and tasks can't be folded in for the rest of this recording."])
            XCTAssertFalse(messages.joined().contains("Edit them to retry."))
        }
        XCTAssertFalse(ScarecrowLiveSummaryPanel.annotationMessage(pending: false, failed: true, stopped: true)
            .contains("Edit them to retry."))
    }

    func testRetryableAnnotationWarningStillOffersEdit() throws {
        let summary = try ScarecrowLiveSummary.decode([
            "session_id": "synthetic", "revision": 1, "updated_at": 100,
            "warnings": ["annotations_unavailable"],
            "annotation_status": [["status": "failed"]],
        ])
        XCTAssertEqual(ScarecrowLiveSummaryPanel.warningMessages(summary).map(\.message),
            ["Some notes and tasks could not be folded in. Edit them to retry."])
    }

    func testDecodeToleratesMissingSectionsAndDropsNonStringItems() throws {
        let minimal = try ScarecrowLiveSummary.decode([
            "session_id": "s1",
            "revision": 3,
            "updated_at": 1_700_000_000.5,
            "status": "ok",
        ])
        XCTAssertEqual(minimal.sessionID, "s1")
        XCTAssertEqual(minimal.revision, 3)
        XCTAssertEqual(minimal.updatedAt.timeIntervalSince1970, 1_700_000_000.5, accuracy: 0.001)
        XCTAssertEqual(minimal.status, "ok")
        XCTAssertTrue(minimal.overview.isEmpty)
        XCTAssertTrue(minimal.keyPoints.isEmpty)
        XCTAssertTrue(minimal.decisions.isEmpty)
        XCTAssertTrue(minimal.actionItems.isEmpty)
        XCTAssertTrue(minimal.openQuestions.isEmpty)

        let mixed = try ScarecrowLiveSummary.decode([
            "session_id": "s2",
            "revision": 4,
            "updated_at": 1_700_000_100,
            "status": "invalid_output",
            "sections": [
                "overview": "Scope agreed.",
                "key_points": ["One", 7, "Two", true] as [Any],
                "decisions": ["Ship Friday"],
                "action_items": [] as [Any],
                "open_questions": NSNull(),
            ] as [String: Any],
        ])
        XCTAssertEqual(mixed.overview, "Scope agreed.")
        XCTAssertEqual(mixed.keyPoints, [.init("One"), .init("Two")])
        XCTAssertEqual(mixed.decisions, [.init("Ship Friday")])
        XCTAssertTrue(mixed.actionItems.isEmpty)
        XCTAssertTrue(mixed.openQuestions.isEmpty)
    }

    func testDecodeSchemaTwoItemsKeepTheirTimeAndDropMalformedOnes() throws {
        let summary = try ScarecrowLiveSummary.decode([
            "session_id": "s3",
            "revision": 5,
            "updated_at": 1_700_000_200,
            "sections": [
                "overview": "",
                "key_points": [
                    ["text": "Budget agreed", "t": 75.5],
                    ["text": "No time"],
                    ["t": 9],
                    ["text": "Flag time", "t": true],
                    "Legacy string",
                ] as [Any],
            ] as [String: Any],
        ])
        XCTAssertEqual(summary.keyPoints, [
            .init("Budget agreed", t: 75.5),
            .init("No time"),
            .init("Flag time"),
            .init("Legacy string"),
        ])
    }

    func testSummaryItemIdentitiesSurviveAnnotationRemovalAndEdit() throws {
        let items: [ScarecrowLiveSummaryItem] = [.init("Retained", t: 10), .init("Note", t: 20, id: "note-1"),
                                               .init("Later", t: 30)]
        let before = ScarecrowLiveSummary.itemIdentities(items)
        XCTAssertEqual(ScarecrowLiveSummary.itemIdentities([items[0], items[2]]), [before[0], before[2]])
        XCTAssertEqual(ScarecrowLiveSummary.itemIdentities([.init("Edited", t: 20, id: "note-1")]), [before[1]])
        let duplicate = ScarecrowLiveSummary.itemIdentities([items[0], items[0]])
        XCTAssertEqual(Set(duplicate).count, 2)
        let decoded = try ScarecrowLiveSummary.decode(["session_id": "s", "revision": 1, "updated_at": 100,
            "sections": ["key_points": [["text": "Note", "t": 20, "id": "note-1"]]]])
        XCTAssertEqual(decoded.keyPoints.first?.id, "note-1")
    }

    func testCompactRecencyPreservesFullAccessibleCopy() {
        let then = Date(timeIntervalSince1970: 100)
        XCTAssertEqual(ScarecrowLiveSummaryPanel.updatedText(since: then, now: then.addingTimeInterval(65), compact: true), "1m")
        XCTAssertEqual(ScarecrowLiveSummaryPanel.updatedText(since: then, now: then.addingTimeInterval(65)), "Updated 1m ago")
    }

    func testTimeLabelsAppearAtMostEveryTwoMinutesPerSection() {
        let items = [0, 30, 130, 200, 260].map { ScarecrowLiveSummaryItem("x", t: Double($0)) }
        XCTAssertEqual(ScarecrowLiveSummary.labelIndexes(items), [0, 2, 4])
        let unstamped = [ScarecrowLiveSummaryItem("a"), .init("b", t: 500)]
        XCTAssertEqual(ScarecrowLiveSummary.labelIndexes(unstamped), [1])
    }

    func testAllElapsedFormattersSharePaddedMinutesAndHours() {
        for (seconds, expected) in [(5.0, "00:05"), (65.0, "01:05"),
                                    (600.0, "10:00"), (3725.0, "1:02:05")] {
            XCTAssertEqual(ScarecrowTranscriptBucket.elapsedLabel(seconds), expected)
            XCTAssertEqual(ScarecrowLiveSummary.formatElapsed(seconds), expected)
            XCTAssertEqual(ScarecrowMacContentView.formatElapsed(seconds), expected)
        }
    }

    func testCanonicalElapsedFormatterClampsBeforeIntegerConversion() {
        for seconds in [Double.infinity, -.infinity, .nan, -1e30] {
            XCTAssertEqual(ScarecrowTranscriptBucket.elapsedLabel(seconds), "00:00")
        }
        XCTAssertEqual(ScarecrowTranscriptBucket.elapsedLabel(1e30), "99:59:59")
    }

    func testElapsedFormatsMinutesThenHours() {
        XCTAssertEqual(ScarecrowLiveSummary.formatElapsed(59), "00:59")
        XCTAssertEqual(ScarecrowLiveSummary.formatElapsed(754), "12:34")
        XCTAssertEqual(ScarecrowLiveSummary.formatElapsed(3725), "1:02:05")
    }

    func testDecodeRejectsMissingIdentityAndTimestamp() {
        XCTAssertThrowsError(try ScarecrowLiveSummary.decode(["revision": 1, "updated_at": 1.0]))
        XCTAssertThrowsError(try ScarecrowLiveSummary.decode(["session_id": "s", "updated_at": 1.0]))
        XCTAssertThrowsError(try ScarecrowLiveSummary.decode(["session_id": "s", "revision": 1]))
    }

    // MARK: - Apply

    func testSummaryForAnotherSessionIsIgnored() {
        let model = makeModel(bridge: LiveSummaryTestBridge())
        model.annotationSessionID = "active"
        model.apply(event: event(summary: .init(
            sessionID: "active", revision: 1, updatedAt: Date(), overview: "Active")))
        XCTAssertEqual(model.liveSummary?.overview, "Active")

        model.apply(event: event(summary: .init(
            sessionID: "foreign", revision: 9, updatedAt: Date(), overview: "Foreign")))
        XCTAssertEqual(model.liveSummary?.sessionID, "active")
        XCTAssertEqual(model.liveSummary?.overview, "Active")
    }

    func testNewerRevisionReplacesOlderAndOlderRevisionIsIgnored() {
        let model = makeModel(bridge: LiveSummaryTestBridge())
        model.annotationSessionID = "s"
        model.applyLiveSummary(.init(sessionID: "s", revision: 2, updatedAt: Date(), overview: "two"))
        XCTAssertEqual(model.liveSummary?.revision, 2)

        model.applyLiveSummary(.init(sessionID: "s", revision: 1, updatedAt: Date(), overview: "one"))
        XCTAssertEqual(model.liveSummary?.revision, 2)
        XCTAssertEqual(model.liveSummary?.overview, "two")

        model.applyLiveSummary(.init(sessionID: "s", revision: 3, updatedAt: Date(), overview: "three"))
        XCTAssertEqual(model.liveSummary?.revision, 3)
        XCTAssertEqual(model.liveSummary?.overview, "three")
    }

    func testNewSessionReplacesPreviousSummary() {
        let model = makeModel(bridge: LiveSummaryTestBridge())
        model.annotationSessionID = "first"
        model.applyLiveSummary(.init(sessionID: "first", revision: 8, updatedAt: Date(), overview: "First"))

        model.annotationSessionID = "second"
        model.applyLiveSummary(.init(sessionID: "second", revision: 0, updatedAt: Date(), overview: "Second"))
        XCTAssertEqual(model.liveSummary?.sessionID, "second")
        XCTAssertEqual(model.liveSummary?.revision, 0)
    }

    func testFailedStatusIsExposed() throws {
        let summary = try ScarecrowLiveSummary.decode([
            "session_id": "s",
            "revision": 5,
            "updated_at": 1_700_000_000.0,
            "status": "invalid_output",
        ])
        XCTAssertEqual(summary.status, "invalid_output")
        XCTAssertEqual(
            ScarecrowLiveSummaryPanel.statusMessage(summary.status),
            "Last update failed; showing the previous summary.")
        XCTAssertEqual(
            ScarecrowLiveSummaryPanel.statusMessage("attribution_may_lag"),
            "Speaker changes will be reflected in the final summary.")
        XCTAssertNil(ScarecrowLiveSummaryPanel.statusMessage("ok"))
    }

    // MARK: - Snapshot request

    func testSnapshotRequestedOncePerSessionAndAgainOnResync() async {
        let bridge = LiveSummaryTestBridge()
        let model = makeModel(bridge: bridge)
        model.annotationSessionID = "sess_1"

        model.requestLiveSummarySnapshot()
        await settle()
        XCTAssertEqual(bridge.commandNames, ["live_summary_snapshot"])
        XCTAssertEqual(bridge.lastCommandPayload?["session_id"] as? String, "sess_1")

        model.requestLiveSummarySnapshot()
        await settle()
        XCTAssertEqual(bridge.commandNames.count, 1)

        model.requestLiveSummarySnapshot(force: true)
        await settle()
        XCTAssertEqual(bridge.commandNames.count, 2)
    }

    func testResyncEventRequestsTheSummarySnapshot() async throws {
        let bridge = LiveSummaryTestBridge()
        let model = makeModel(bridge: bridge)
        model.annotationSessionID = "sess_resync"

        let update = try ScarecrowLiveUpdate.decode([
            "kind": "resync",
            "recording_id": "live-1",
            "address": "live-1",
            "seq": 1,
            "generation": 0,
            "count": 0,
            "prefix_digest": "p",
            "projection_digest": "d",
            "reason": "reconnect",
        ])
        model.apply(event: ScarecrowBridgeEvent(
            name: "recording_live", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            liveUpdate: update))
        await settle()

        XCTAssertTrue(bridge.commandNames.contains("live_summary_snapshot"))
    }

    // MARK: - Layout

    func testCaptureLayoutSubtractsTheLiveSummaryWidth() {
        let withoutPanel = ScarecrowMacContentView.captureLayout(windowWidth: 1200, sidebarWidth: 200)
        let withPanel = ScarecrowMacContentView.captureLayout(
            windowWidth: 1200, sidebarWidth: 200, panelWidth: 400)
        XCTAssertEqual(withoutPanel.controlsComposition, .horizontal)
        XCTAssertEqual(withPanel.controlsComposition, .stacked)
        XCTAssertEqual(
            withoutPanel,
            ScarecrowMacContentView.captureLayout(windowWidth: 1200, sidebarWidth: 200, panelWidth: 0))
    }

    func testStoredPanelNeverStarvesCapture() {
        let sidebarWidths = [
            ScarecrowMacContentView.sidebarRailWidth + 1,
            ScarecrowMacContentView.sidebarWidth + 1,
        ]
        for windowWidth: CGFloat in [720, 900, 1440] {
            for sidebarWidth in sidebarWidths {
                let panelWidth = ScarecrowMacContentView.liveSummaryPanelWidth(
                    windowWidth: windowWidth,
                    sidebarWidth: sidebarWidth,
                    stored: 520,
                    collapsed: false)
                let captureWidth = windowWidth - sidebarWidth - 1
                    - ScarecrowMacContentView.liveSummaryHandleWidth - panelWidth
                XCTAssertGreaterThanOrEqual(
                    captureWidth, ScarecrowMacContentView.captureMinimumWidth,
                    "window \(windowWidth) sidebar \(sidebarWidth) left capture \(captureWidth)")
            }
        }
    }

    func testPanelUsesItsRailWhenCollapsedOrAtTheLabeledMinimumWindow() {
        XCTAssertEqual(
            ScarecrowMacContentView.liveSummaryPanelWidth(
                windowWidth: 1440, sidebarWidth: ScarecrowMacContentView.sidebarWidth + 1,
                stored: 520, collapsed: true),
            ScarecrowMacContentView.liveSummaryRailWidth)
        XCTAssertEqual(
            ScarecrowMacContentView.liveSummaryPanelWidth(
                windowWidth: 720, sidebarWidth: ScarecrowMacContentView.sidebarWidth + 1,
                stored: 520, collapsed: false),
            ScarecrowMacContentView.liveSummaryRailWidth)
    }

    func testExpandedPanelClampsStoredWidthToTheRoomAvailable() {
        let panelWidth = ScarecrowMacContentView.liveSummaryPanelWidth(
            windowWidth: 1440, sidebarWidth: ScarecrowMacContentView.sidebarWidth + 1,
            stored: 520, collapsed: false)
        XCTAssertEqual(panelWidth, 520)
        XCTAssertEqual(
            ScarecrowMacContentView.liveSummaryPanelWidth(
                windowWidth: 900, sidebarWidth: ScarecrowMacContentView.sidebarWidth + 1,
                stored: 100, collapsed: false),
            ScarecrowMacContentView.liveSummaryMinimumWidth)
    }

    func testSpokenElapsedNamesEachNonzeroUnit() {
        XCTAssertEqual(ScarecrowLiveSummary.spokenElapsed(0), "0 seconds")
        XCTAssertEqual(ScarecrowLiveSummary.spokenElapsed(125), "2 minutes 5 seconds")
        XCTAssertEqual(ScarecrowLiveSummary.spokenElapsed(3660), "1 hour 1 minute")
    }

    func testNonFiniteTimesAreDroppedAndNeverTrap() throws {
        let summary = try ScarecrowLiveSummary.decode([
            "session_id": "s", "revision": 1, "updated_at": 0,
            "sections": ["key_points": [
                ["text": "nan", "t": Double.nan],
                ["text": "inf", "t": Double.infinity],
                ["text": "negative", "t": -3.0],
            ]],
        ])
        XCTAssertEqual(summary.keyPoints.map(\.t), [nil, nil, nil])
        XCTAssertEqual(ScarecrowLiveSummary.formatElapsed(.infinity), "00:00")
        XCTAssertEqual(ScarecrowLiveSummary.spokenElapsed(.nan), "0 seconds")
        XCTAssertEqual(ScarecrowLiveSummary.formatElapsed(1e30), "99:59:59")
    }
}
