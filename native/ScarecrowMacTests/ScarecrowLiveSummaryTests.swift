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

    // MARK: - Decode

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

    func testTimeLabelsAppearAtMostEveryTwoMinutesPerSection() {
        let items = [0, 30, 130, 200, 260].map { ScarecrowLiveSummaryItem("x", t: Double($0)) }
        XCTAssertEqual(ScarecrowLiveSummary.labelIndexes(items), [0, 2, 4])
        let unstamped = [ScarecrowLiveSummaryItem("a"), .init("b", t: 500)]
        XCTAssertEqual(ScarecrowLiveSummary.labelIndexes(unstamped), [1])
    }

    func testElapsedFormatsMinutesThenHours() {
        XCTAssertEqual(ScarecrowLiveSummary.formatElapsed(59), "0:59")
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
            "Speaker changes may take a while to show here.")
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
        XCTAssertEqual(ScarecrowLiveSummary.formatElapsed(.infinity), "0:00")
        XCTAssertEqual(ScarecrowLiveSummary.spokenElapsed(.nan), "0 seconds")
        XCTAssertEqual(ScarecrowLiveSummary.formatElapsed(1e30), "99:59:59")
    }
}
