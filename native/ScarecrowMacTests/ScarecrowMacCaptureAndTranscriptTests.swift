import CryptoKit
import Foundation
import SwiftUI
import XCTest
@testable @_spi(Testing) import ScarecrowMac
@_spi(Testing) import ScarecrowShared

@MainActor
extension ScarecrowMacTests {
    // MARK: - Capture ring interaction model (row 0p)

    func testCaptureRingOffersPauseWhileRecordingAndResumeWhilePaused() {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: FakeMicrophonePermission(granted: true))
        bridge.emitConnection(.connected)

        func ringAction() -> ScarecrowMacCaptureRingAction? {
            ScarecrowMacCaptureRingAction.resolve(
                canPause: model.canPause, canResume: model.canResume, canStart: model.canStart)
        }

        XCTAssertEqual(ringAction(), .start)

        bridge.emit(.init(
            name: "state", state: .recording, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
        XCTAssertEqual(ringAction(), .pause)
        XCTAssertEqual(ringAction()?.controlDiameter, 92)

        bridge.emit(.init(
            name: "state", state: .paused, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
        XCTAssertEqual(ringAction(), .resume)
        XCTAssertEqual(ringAction()?.controlDiameter, 92)
        // Terminal actions are offered from the paused state.
        XCTAssertTrue(model.canStop)

        bridge.emit(.init(
            name: "state", state: .processing, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
        // The rail owns the actions while processing; the ring is inert.
        XCTAssertNil(ringAction())
    }

    func testActiveMicrophoneLabelUsesSelectedDeviceAndLoadingFallback() {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: FakeMicrophonePermission(granted: true))
        bridge.emitConnection(.connected)

        XCTAssertEqual(model.activeInputLabel, "Active mic: Loading…")

        bridge.emit(.init(
            name: "input_devices", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            inputDevices: [
                .init(id: 3, name: "Built-in Microphone"),
                .init(id: 7, name: "USB Mic"),
            ],
            activeInputID: 7))

        XCTAssertEqual(model.activeInputLabel, "Active mic: USB Mic")

        bridge.emit(.init(
            name: "input_devices", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            inputDevices: []))
        XCTAssertEqual(model.activeInputLabel, "Active mic: No microphone available")
    }

    func testInputInventoryIsInvalidatedAcrossConnectionAndRecoversOnFreshInventory() {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: FakeMicrophonePermission(granted: true))
        bridge.emitConnection(.connected)
        bridge.emit(.init(
            name: "capabilities", state: .recording, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            capabilities: ["input_devices"]))
        bridge.emit(.init(
            name: "input_devices", state: .recording, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            inputDevices: [.init(id: 7, name: "USB Mic")], activeInputID: 7))

        XCTAssertEqual(model.activeInputLabel, "Active mic: USB Mic")
        XCTAssertFalse(model.canSwitchInput, "Inventory discovery does not advertise an input mutation")
        bridge.emit(.init(
            name: "capabilities", state: .recording, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            capabilities: ["input_devices", "switch_input"]))
        XCTAssertTrue(model.canSwitchInput)

        bridge.emitConnection(.disconnected)
        XCTAssertFalse(model.hasLoadedInputDevices)
        XCTAssertTrue(model.inputDevices.isEmpty)
        XCTAssertNil(model.selectedInputID)
        XCTAssertEqual(model.activeInputLabel, "Active mic: Unavailable")
        XCTAssertFalse(model.canSwitchInput)

        bridge.emitConnection(.connected)
        XCTAssertEqual(model.activeInputLabel, "Active mic: Loading…")
        XCTAssertFalse(model.canSwitchInput)
        bridge.emit(.init(
            name: "capabilities", state: .recording, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            capabilities: ["input_devices", "switch_input"]))
        XCTAssertFalse(model.canSwitchInput, "Negotiation cannot reuse the previous connection's inventory")

        bridge.emit(.init(
            name: "input_devices", state: .recording, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            inputDevices: [.init(id: 11, name: "Desk Mic")], activeInputID: 11))
        XCTAssertEqual(model.activeInputLabel, "Active mic: Desk Mic")
        XCTAssertTrue(model.canSwitchInput)
    }

    func testPauseIsPendingImmediatelyAndRepeatedTapsSendOneCommand() async {
        let bridge = FakeBridge()
        let model = modelWithLiveSession(bridge)
        bridge.delaysCommands = true

        model.pause()
        model.pause()
        await waitForCommandCount(1, on: bridge)

        XCTAssertTrue(model.isPausing)
        XCTAssertEqual(model.status, "Pausing…")
        XCTAssertEqual(bridge.actionCommands.map(\.name), ["pause"])
        XCTAssertFalse(model.canPause)
        XCTAssertTrue(model.canStop)
        XCTAssertEqual(ScarecrowMacCaptureRingAction.resolve(
            canPause: model.canPause, canResume: model.canResume, canStart: model.canStart,
            isPausePending: model.isPausing), .pause)

        bridge.emit(stateEvent(.paused, elapsed: model.elapsed, startedAt: nil))
        bridge.resumeCommand()
        XCTAssertFalse(model.isPausing)
        XCTAssertTrue(model.canResume)
    }

    func testPauseFailureClearsPendingAndAllowsRetry() async {
        let bridge = FakeBridge()
        let model = modelWithLiveSession(bridge)
        bridge.commandErrors["pause"] = ScarecrowBridgeClientError.commandFailed("pause failed")

        model.pause()
        await waitForCommandCount(1, on: bridge)
        for _ in 0..<100 where model.isPausing { await Task.yield() }

        XCTAssertFalse(model.isPausing)
        XCTAssertEqual(model.errorMessage, "pause failed")
        XCTAssertTrue(model.canPause)

        bridge.commandErrors.removeValue(forKey: "pause")
        model.pause()
        await waitForCommandCount(2, on: bridge)
        XCTAssertTrue(model.isPausing)
    }

    func testPauseTimeoutKeepsPendingUntilRecorderStateResolves() async {
        let bridge = FakeBridge()
        let model = modelWithLiveSession(bridge)
        bridge.commandErrors["pause"] = ScarecrowBridgeClientError.responseTimeout

        model.pause()
        await waitForCommandCount(1, on: bridge)
        for _ in 0..<100 where model.errorMessage == nil { await Task.yield() }

        XCTAssertTrue(model.isPausing)
        model.pause()
        XCTAssertEqual(bridge.actionCommands.map(\.name), ["pause"])

        bridge.emit(stateEvent(.paused, elapsed: model.elapsed, startedAt: nil))
        XCTAssertFalse(model.isPausing)
        XCTAssertTrue(model.canResume)
        XCTAssertNil(model.errorMessage)
    }

    func testCaptureRingOffersNoActionWhileStartIsPending() {
        XCTAssertNil(
            ScarecrowMacCaptureRingAction.resolve(
                canPause: false, canResume: false, canStart: false))
        XCTAssertEqual(
            ScarecrowMacCaptureRingAction.title(for: nil, isStartPending: true, isPausePending: false),
            "Starting…", "The inert ring keeps its Start look while the start runs")
    }

    func testStartLeaseClearsOnDeniedPermissionAndRecordingState() async {
        let bridge = FakeBridge()
        let denied = FakeMicrophonePermission(state: .notRequested, requestedState: .denied)
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge, microphonePermission: denied)
        bridge.emitConnection(.connected)

        model.start()
        XCTAssertTrue(model.isStarting)
        await waitForPermission(on: denied)
        for _ in 0..<100 where model.isStarting { await Task.yield() }
        XCTAssertFalse(model.isStarting)
        XCTAssertEqual(model.runtimeState, .idle)

        let granted = FakeMicrophonePermission(granted: true)
        let second = ScarecrowLocalRecorderViewModel(bridge: bridge, microphonePermission: granted)
        bridge.emitConnection(.connected)
        second.start()
        XCTAssertTrue(second.isStarting)
        await waitForStart(on: bridge)
        XCTAssertTrue(second.isStarting)
        bridge.emit(.init(
            name: "state", state: .recording, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
        XCTAssertFalse(second.isStarting)
    }

    func testFailedStartRestoresActionableStartWithoutRecordingPresentation() async {
        let bridge = FakeBridge()
        bridge.commandErrors["start"] = ScarecrowBridgeClientError.commandFailed("start failed")
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: FakeMicrophonePermission(granted: true))
        bridge.emitConnection(.connected)

        model.start()
        bridge.emit(.init(
            name: "capabilities", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            capabilities: ["input_devices"]))
        await waitForStart(on: bridge)
        await waitForCommandCount(2, on: bridge)
        for _ in 0..<100 where model.isStarting { await Task.yield() }

        XCTAssertFalse(model.isStarting)
        XCTAssertEqual(model.runtimeState, .idle)
        XCTAssertEqual(bridge.actionCommands.map(\.name), ["start", "input_devices"])
        XCTAssertEqual(
            ScarecrowMacCaptureRingAction.resolve(
                canPause: model.canPause, canResume: model.canResume, canStart: model.canStart),
            .start)
    }

    func testAnnotationsAreMutableOnlyDuringRecordingOrPause() {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: FakeMicrophonePermission(granted: true))

        XCTAssertFalse(model.canAnnotate)

        bridge.emit(.init(
            name: "state", state: .recording, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
        XCTAssertTrue(model.canAnnotate)

        bridge.emit(.init(
            name: "state", state: .paused, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
        XCTAssertTrue(model.canAnnotate)

        bridge.emit(.init(
            name: "state", state: .processing, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
        XCTAssertFalse(model.canAnnotate)

        bridge.emit(.init(
            name: "state", state: .stopped, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
        XCTAssertFalse(model.canAnnotate)
    }

    func testLevelMeterUsesNonlinearScaleAndClearsPeakAtZero() {
        XCTAssertEqual(ScarecrowMacLevelMeterBehavior.litSegments(0), 0)
        XCTAssertEqual(ScarecrowMacLevelMeterBehavior.litSegments(0.06), 3)
        XCTAssertEqual(ScarecrowMacLevelMeterBehavior.litSegments(0.20), 6)
        XCTAssertEqual(ScarecrowMacLevelMeterBehavior.litSegments(0, muted: true), 0)
        XCTAssertNotNil(ScarecrowMacLevelMeterBehavior.peakIndex(0.20))
        XCTAssertNil(ScarecrowMacLevelMeterBehavior.peakIndex(0))
        XCTAssertNil(ScarecrowMacLevelMeterBehavior.peakIndex(0, muted: true))
    }

    func testCaptureRingActionTitlesAndSymbolsNeverOfferStop() {
        XCTAssertEqual(ScarecrowMacCaptureRingAction.start.title, "Start")
        XCTAssertEqual(ScarecrowMacCaptureRingAction.pause.title, "Pause")
        XCTAssertEqual(ScarecrowMacCaptureRingAction.resume.title, "Resume")
        XCTAssertEqual(ScarecrowMacCaptureRingAction.pause.symbolName, "pause.fill")
        XCTAssertEqual(ScarecrowMacCaptureRingAction.resume.symbolName, "play.fill")
        XCTAssertEqual(
            ScarecrowMacCaptureRingAction.pause.accessibilityLabel, "Pause recording")
        XCTAssertEqual(ScarecrowMacCaptureRingAction.start.controlDiameter, 92)
        XCTAssertEqual(ScarecrowMacCaptureRingAction.pause.controlDiameter, 92)
        XCTAssertEqual(ScarecrowMacCaptureRingAction.resume.controlDiameter, 92)
    }

    // MARK: - Transcript table geometry (row 0b)

    /// The owner asked for the TUI's shape: a narrow time column, then
    /// microphone, system messages, and system audio.
    func testTranscriptRowsSplitLanesIntoTheOwnerSpecifiedColumns() {
        let rows = ScarecrowTranscriptBucket.rows(from: [
            .init(lane: .microphone, text: "question", elapsed: 1),
            .init(lane: .event, text: "segment 2", elapsed: 2),
            .init(lane: .system, text: "roadmap", elapsed: 3),
        ])
        XCTAssertEqual(rows.count, 1)
        XCTAssertEqual(rows[0].microphone, ["question"])
        XCTAssertEqual(rows[0].events, ["segment 2"])
        XCTAssertEqual(rows[0].system, ["roadmap"])
    }

    /// The two speech lanes drain on different schedules, so a system line for
    /// an earlier slice routinely arrives after a later microphone line. Rows
    /// are keyed by slice index precisely so that still aligns.
    func testTranscriptRowsMergeByTimeSliceNotArrivalOrder() {
        let rows = ScarecrowTranscriptBucket.rows(from: [
            .init(lane: .microphone, text: "later mic", elapsed: 12),
            .init(lane: .system, text: "earlier sys", elapsed: 2),
            .init(lane: .microphone, text: "earlier mic", elapsed: 4),
        ])
        XCTAssertEqual(rows.map(\.index), [0, 2])
        XCTAssertEqual(rows[0].microphone, ["earlier mic"])
        XCTAssertEqual(rows[0].system, ["earlier sys"])
        XCTAssertEqual(rows[1].microphone, ["later mic"])
        XCTAssertTrue(rows[1].system.isEmpty)
    }

    func testTranscriptRowsStartAtTheirSliceBoundary() {
        let rows = ScarecrowTranscriptBucket.rows(from: [
            .init(lane: .microphone, text: "a", elapsed: 7.9)
        ])
        XCTAssertEqual(rows[0].index, 1)
        XCTAssertEqual(rows[0].startElapsed, 5, accuracy: 0.0001)
    }

    /// `Grid` is not lazy, so an unbounded row count would make a long
    /// session's view grow without limit. Matches the TUI's cap.
    func testTranscriptRowsAreCappedToTheNewestSlices() {
        let lines = (0..<400).map {
            ScarecrowTranscriptLine(
                lane: .microphone, text: "line \($0)",
                elapsed: Double($0) * ScarecrowTranscriptBucket.span)
        }
        let rows = ScarecrowTranscriptBucket.rows(from: lines)
        XCTAssertEqual(rows.count, ScarecrowTranscriptBucket.retainedRows)
        XCTAssertEqual(rows.last?.microphone, ["line 399"])
    }

    // MARK: - Transcript retention and incremental row projection (GitHub issue #1, F5 / row 26)

    /// A long session must not accumulate `transcriptLines` without limit; the
    /// durable record is `transcript.jsonl` on disk, so trimming in-memory
    /// history loses nothing real.
    func testTranscriptLinesAreBoundedToARetentionWindow() {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: FakeMicrophonePermission(granted: true))
        bridge.emitConnection(.connected)
        let span = ScarecrowTranscriptBucket.span
        let totalLines = 5000
        for i in 0..<totalLines {
            bridge.emit(.init(
                name: "transcript", state: nil, text: "line \(i)", source: "mic",
                micLevel: nil, systemLevel: nil, elapsed: Double(i) * span, decision: nil))
        }
        XCTAssertLessThan(model.transcriptLines.count, totalLines)
        guard let oldest = model.transcriptLines.first, let newest = model.transcriptLines.last else {
            return XCTFail("expected retained transcript lines")
        }
        // The display window's oldest bucket (125 rows * 5s each) must never be
        // starved of lines mid-slice, so retention must cover at least that span.
        let displayWindow = Double(ScarecrowTranscriptBucket.retainedRows) * span
        XCTAssertGreaterThanOrEqual(newest.elapsed - oldest.elapsed, displayWindow - span)
    }

    func testTranscriptAppendRevisionAdvancesWhenRetentionKeepsLineCountStable() {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: FakeMicrophonePermission(granted: true))
        bridge.emitConnection(.connected)

        bridge.emit(.init(
            name: "transcript", state: nil, text: "first", source: "mic",
            micLevel: nil, systemLevel: nil, elapsed: 0, decision: nil))
        let stableCount = model.transcriptLines.count
        let firstRevision = model.transcriptAppendRevision

        let elapsedBeyondRetention = Double(ScarecrowTranscriptBucket.retainedRows + 1)
            * ScarecrowTranscriptBucket.span + 1
        bridge.emit(.init(
            name: "transcript", state: nil, text: "second", source: "mic",
            micLevel: nil, systemLevel: nil, elapsed: elapsedBeyondRetention, decision: nil))

        XCTAssertEqual(model.transcriptLines.count, stableCount)
        XCTAssertEqual(model.transcriptAppendRevision, firstRevision + 1)
    }

    /// The row projection is maintained by the model as lines arrive, not
    /// recomputed by the view on every render.
    func testTranscriptRowsUpdateIncrementallyAsLinesArrive() {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: FakeMicrophonePermission(granted: true))
        bridge.emitConnection(.connected)
        let span = ScarecrowTranscriptBucket.span

        bridge.emit(.init(
            name: "transcript", state: nil, text: "first", source: "mic",
            micLevel: nil, systemLevel: nil, elapsed: 1, decision: nil))
        XCTAssertEqual(model.transcriptRows.map(\.microphone), [["first"]])

        bridge.emit(.init(
            name: "transcript", state: nil, text: "second", source: "sys",
            micLevel: nil, systemLevel: nil, elapsed: 2, decision: nil))
        XCTAssertEqual(model.transcriptRows.count, 1)
        XCTAssertEqual(model.transcriptRows[0].system, ["second"])

        bridge.emit(.init(
            name: "transcript", state: nil, text: "third", source: "mic",
            micLevel: nil, systemLevel: nil, elapsed: span + 1, decision: nil))
        XCTAssertEqual(model.transcriptRows.count, 2)
        XCTAssertEqual(model.transcriptRows[1].microphone, ["third"])

        XCTAssertEqual(
            model.transcriptRows,
            ScarecrowTranscriptBucket.rows(from: model.transcriptLines))
    }

    func testTranscriptElapsedLabelMatchesTheTuiFormat() {
        XCTAssertEqual(ScarecrowTranscriptBucket.elapsedLabel(0), "00:00")
        XCTAssertEqual(ScarecrowTranscriptBucket.elapsedLabel(65), "01:05")
        XCTAssertEqual(ScarecrowTranscriptBucket.elapsedLabel(3661), "1:01:01")
        // Negative input would otherwise render as "-1:59:55".
        XCTAssertEqual(ScarecrowTranscriptBucket.elapsedLabel(-5), "00:00")
    }

    /// A session picked up mid-flight must date its rows from the real start,
    /// not from the moment this app happened to connect.
    func testSessionStartAnchorsFromBridgeElapsedNotArrivalTime() {
        let bridge = FakeBridge()
        let model = modelWithLiveSession(bridge)
        bridge.emit(.init(
            name: "meter", state: .recording, text: nil, source: nil,
            micLevel: 0.1, systemLevel: 0.1, elapsed: 600, decision: nil))
        guard let start = model.sessionStart else {
            return XCTFail("a recording session must have a start epoch")
        }
        XCTAssertEqual(
            start.timeIntervalSinceNow, -600, accuracy: 5,
            "epoch should be 600s ago, not the moment the app connected")
    }

    /// The lane prefix is dropped on screen but must survive for VoiceOver,
    /// which has no horizontal position to read.
    func testTranscriptLineKeepsPrefixedTextForAccessibility() {
        let mic = ScarecrowTranscriptLine(lane: .microphone, text: "question")
        XCTAssertEqual(mic.text, "question")
        XCTAssertEqual(mic.displayText, "[MIC] question")
    }

    // MARK: - Live transcript follow-vs-read state (GitHub issue #1, F4 / row 25)

    func testTranscriptFollowsByDefaultAndStopsOnScrollUp() {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: FakeMicrophonePermission(granted: true))

        XCTAssertTrue(model.isFollowingTranscript)

        model.setIsFollowingTranscript(false)
        XCTAssertFalse(model.isFollowingTranscript)
    }

    func testJumpToLatestTranscriptResumesFollowing() {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: FakeMicrophonePermission(granted: true))

        model.setIsFollowingTranscript(false)
        XCTAssertFalse(model.isFollowingTranscript)

        model.jumpToLatestTranscript()
        XCTAssertTrue(model.isFollowingTranscript)
    }

    func testFollowLeavesOnlyWhenTheOwnerScrollsAwayFromTheBottom() {
        typealias F = ScarecrowTranscriptFollow
        // Appended lines push the sentinel off screen without a user scroll: keep following.
        XCTAssertTrue(F.next(isFollowing: true, atBottom: false, userIsScrolling: false))
        // The owner scrolling up leaves follow mode.
        XCTAssertFalse(F.next(isFollowing: true, atBottom: false, userIsScrolling: true))
        // Once left, new content (not at bottom, no user scroll) does not re-enter.
        XCTAssertFalse(F.next(isFollowing: false, atBottom: false, userIsScrolling: false))
        // Only a manual return to the bottom re-enters; layout changes preserve hold.
        XCTAssertTrue(F.next(isFollowing: false, atBottom: true, userIsScrolling: true))
        XCTAssertFalse(F.next(isFollowing: false, atBottom: true, userIsScrolling: false))
    }

    func testTranscriptFollowStateResetsToTrueOnNewSession() {
        let bridge = FakeBridge()
        let model = modelWithLiveSession(bridge)

        model.setIsFollowingTranscript(false)
        XCTAssertFalse(model.isFollowingTranscript)

        bridge.emit(.init(
            name: "state", state: .stopped, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))

        XCTAssertTrue(model.isFollowingTranscript)
    }
}
