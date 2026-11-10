import CryptoKit
import Foundation
import SwiftUI
import XCTest
@testable @_spi(Testing) import ScarecrowMac
@_spi(Testing) import ScarecrowShared

@MainActor
extension ScarecrowMacTests {
    func testRecorderSessionAnchorSurvivesPauseAndResume() {
        // `elapsed` excludes paused time while wall time keeps running, so a
        // client that derives its anchor as `now - elapsed` slides it forward
        // by the whole pause — relabelling every line recorded before it.
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        let anchor = Date(timeIntervalSince1970: 1_767_225_000)
        bridge.emitConnection(.connected)
        bridge.emit(stateEvent(.recording, elapsed: 600, startedAt: anchor))
        XCTAssertEqual(model.sessionStart, anchor)
        XCTAssertEqual(model.elapsed, 600)

        bridge.emit(stateEvent(.paused, elapsed: 600, startedAt: anchor))
        XCTAssertEqual(model.sessionStart, anchor)
        // A long pause: the recorder's anchor is unchanged and elapsed is frozen.
        bridge.emit(stateEvent(.recording, elapsed: 600, startedAt: anchor))
        XCTAssertEqual(model.sessionStart, anchor)
        XCTAssertEqual(model.elapsed, 600)

        // Ordinary progress after the resume still advances only elapsed.
        bridge.emit(stateEvent(.recording, elapsed: 640, startedAt: anchor))
        XCTAssertEqual(model.sessionStart, anchor)
        XCTAssertEqual(model.elapsed, 640)
    }

    func testReconnectRestoresTheSameSessionAnchor() {
        // A client that attaches to a capture already in progress gets the
        // recorder's own anchor, not one reconstructed from its own clock.
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        let anchor = Date(timeIntervalSince1970: 1_767_225_000)
        bridge.emitConnection(.connected)
        bridge.emit(stateEvent(.recording, elapsed: 4_000, startedAt: anchor))
        XCTAssertEqual(model.sessionStart, anchor)
    }

    func testWithoutARecorderAnchorTheDerivedOneIsStillUsed() {
        // Older recorders send no anchor. The previous reconstruction stays,
        // so a mixed-version pair degrades instead of showing no clock at all.
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        bridge.emitConnection(.connected)
        bridge.emit(stateEvent(.recording, elapsed: 600, startedAt: nil))
        let derived = try? XCTUnwrap(model.sessionStart)
        XCTAssertEqual(
            derived?.timeIntervalSinceNow ?? 0, -600, accuracy: 5)
    }

    func testAFailedAnnotationRequestIsSurfacedInsteadOfSilentlyIgnored() {
        // A refused reply carries no projection, so before response
        // correlation it was indistinguishable from any other command error
        // and the pane kept showing a list it could no longer vouch for.
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        bridge.emitConnection(.connected)
        bridge.emit(stateEvent(.recording, elapsed: 0, startedAt: nil))
        bridge.emit(snapshotEvent(revision: 1, session: "/r/session-a", [Self.noteA]))
        XCTAssertEqual(model.savedAnnotations.count, 1)

        bridge.emit(.init(
            name: "annotation_snapshot", state: nil, text: "capture is not active",
            source: nil, micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            success: false, errorCode: "invalid-state", responseCommand: "annotations"))
        XCTAssertTrue(
            model.status.localizedCaseInsensitiveContains("annotation"),
            "expected the failure to reach the status line, got \(model.status)")
        // The list it could not refresh is left alone rather than emptied.
        XCTAssertEqual(model.savedAnnotations.count, 1)
    }

    func testRefusedCommandDiagnosticIsContentFree() throws {
        let sink = ScarecrowMemoryLogSink()
        ScarecrowLog.shared.replaceSinks([sink])
        defer { ScarecrowLog.shared.replaceSinks([]) }

        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        let privateReplyText = "owner-private recorder reply"
        bridge.emit(.init(
            name: "command_error", state: .idle, text: privateReplyText, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            success: false, errorCode: "busy", responseCommand: "start"))

        let record = try XCTUnwrap(sink.drain().first {
            $0.category == ScarecrowLogCategory.bridge
                && $0.message.contains("command_refused")
        })
        XCTAssertEqual(
            record.message,
            "command_refused command=start error_code=busy state=idle")
        XCTAssertFalse(record.message.contains(privateReplyText))
        XCTAssertFalse(record.message.contains("payload"))
    }

    func testEnteringRecordingRequestsTheAnnotationProjection() async {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        bridge.emitConnection(.connected)
        bridge.emit(.init(
            name: "state", state: .recording, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
        await waitForAnnotationRequest(on: bridge)

        XCTAssertTrue(bridge.commands.contains { $0.name == "annotations" })
        XCTAssertEqual(model.runtimeState, .recording)
    }

    func testEnteringRecordingRefreshesInputInventory() async {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        bridge.emitConnection(.connected)
        bridge.emit(.init(
            name: "capabilities", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            capabilities: ["input_devices"]))
        await waitForCommandCount(1, on: bridge)

        bridge.emit(.init(
            name: "state", state: .recording, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
        await waitForCommandCount(2, on: bridge)

        XCTAssertGreaterThanOrEqual(
            bridge.actionCommands.filter { $0.name == "input_devices" }.count, 2)
        bridge.emit(.init(
            name: "input_devices", state: .recording, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            inputDevices: [.init(id: 7, name: "USB Mic")], activeInputID: 7,
            success: true, responseCommand: "input_devices"))
        XCTAssertEqual(model.selectedInputID, 7)
        XCTAssertEqual(model.inputDevices.first?.name, "USB Mic")
    }

    func testAutomaticInputInventoryTimeoutDoesNotSurfacePrimaryErrorAndLateReplyApplies() async {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        bridge.emitConnection(.connected)
        bridge.commandErrors["input_devices"] = ScarecrowBridgeClientError.responseTimeout

        bridge.emit(.init(
            name: "capabilities", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            capabilities: ["input_devices"]))
        await waitForCommandCount(1, on: bridge)
        await Task.yield()

        XCTAssertNil(model.errorMessage)

        bridge.emit(.init(
            name: "input_devices", state: .idle, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            inputDevices: [.init(id: 7, name: "USB Mic")], activeInputID: 7,
            success: true, responseCommand: "input_devices"))
        XCTAssertEqual(model.selectedInputID, 7)
        XCTAssertEqual(model.inputDevices.first?.name, "USB Mic")
    }

    func testSuccessfulBridgeActivityClearsOnlyTransientTimeout() async {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        bridge.commandError = ScarecrowBridgeClientError.responseTimeout
        model.refreshInputDevices()
        await waitForCommandCount(1, on: bridge)
        await Task.yield()
        XCTAssertEqual(model.errorMessage, "Recorder response timed out.")

        bridge.commandError = nil
        model.refreshInputDevices()
        await waitForCommandCount(2, on: bridge)
        await Task.yield()
        XCTAssertNil(model.errorMessage)

        bridge.emit(.init(
            name: "warning", state: .recording, text: "AEC degraded", source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
        bridge.emit(.init(
            name: "command_response", state: .recording, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            success: true, responseCommand: "input_devices"))
        XCTAssertEqual(model.errorMessage, "AEC degraded")
    }

    func testReconnectSnapshotReplacesTheOptimisticAnnotationList() {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        bridge.emitConnection(.connected)
        bridge.emit(.init(
            name: "state", state: .recording, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))

        bridge.emit(snapshotEvent(
            revision: 3, session: "/r/session-a", [Self.noteA, Self.noteB]))

        XCTAssertEqual(model.savedAnnotations.map(\.text), ["durable one", "mic:Dave"])
        XCTAssertEqual(model.savedAnnotations.map(\.command), ["note", "speaker"])
        // A later, emptier snapshot for the same session is a real delete, and
        // must be honored rather than treated as "no data".
        bridge.emit(snapshotEvent(revision: 4, session: "/r/session-a", []))
        XCTAssertTrue(model.savedAnnotations.isEmpty)
    }

    func testSnapshotOlderThanAnAppliedRevisionIsDiscarded() {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        bridge.emitConnection(.connected)
        bridge.emit(.init(
            name: "state", state: .recording, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))

        bridge.emit(snapshotEvent(revision: 7, session: "/r/session-a", [Self.noteA]))
        // A slower reply from an earlier request must not revert the newer one.
        bridge.emit(snapshotEvent(revision: 2, session: "/r/session-a", []))

        XCTAssertEqual(model.savedAnnotations.map(\.text), ["durable one"])
    }

    func testSnapshotFromASupersededSessionIsDiscarded() {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        bridge.emitConnection(.connected)
        bridge.emit(.init(
            name: "state", state: .recording, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            annotationSessionID: "/r/session-a"))
        // Session ends, a new one starts, and only THEN does the first
        // session's snapshot arrive.
        bridge.emit(.init(
            name: "state", state: .stopped, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            annotationSessionID: ""))
        bridge.emit(.init(
            name: "state", state: .recording, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            annotationSessionID: "/r/session-b"))

        bridge.emit(snapshotEvent(
            revision: 9, session: "/r/session-a", [Self.noteA, Self.noteB]))

        XCTAssertTrue(
            model.savedAnnotations.isEmpty,
            "a previous session's annotations were rendered into the live one")
    }

    func testSnapshotForADifferentSessionNeverOverwritesTheCurrentList() {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        bridge.emitConnection(.connected)
        bridge.emit(.init(
            name: "state", state: .recording, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            annotationSessionID: "/r/session-a"))
        bridge.emit(snapshotEvent(revision: 1, session: "/r/session-a", [Self.noteA]))

        bridge.emit(snapshotEvent(revision: 5, session: "/r/session-b", [Self.noteB]))

        XCTAssertEqual(model.savedAnnotations.map(\.text), ["durable one"])
    }

    func testEndingASessionClearsTranscriptLevelsAndDrafts() {
        let bridge = FakeBridge()
        let model = modelWithLiveSession(bridge)
        XCTAssertEqual(model.transcriptLines.count, 1)

        bridge.emit(.init(
            name: "state", state: .stopped, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))

        XCTAssertTrue(model.transcriptLines.isEmpty)
        XCTAssertEqual(model.micLevel, 0)
        XCTAssertEqual(model.systemLevel, 0)
        XCTAssertEqual(model.elapsed, 0)
        XCTAssertEqual(model.wordCount, 0)
        XCTAssertEqual(model.sessionName, "")
        XCTAssertEqual(model.contextText, "")
        XCTAssertEqual(model.taskText, "")
        XCTAssertEqual(model.speakerHints, "")
        XCTAssertEqual(model.noteText, "")
        // Device preferences are not session state and must survive the boundary.
        XCTAssertEqual(model.inputDevices.map(\.id), [3])
    }

    /// The defect the owner hit on 2026-09-04: discarding left the transcript on screen.
    func testDiscardingASessionClearsThePreviousTranscript() {
        let bridge = FakeBridge()
        let model = modelWithLiveSession(bridge)

        bridge.emit(.init(
            name: "state", state: .discarded, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))

        XCTAssertTrue(model.transcriptLines.isEmpty)
        XCTAssertEqual(model.elapsed, 0)
        XCTAssertEqual(model.wordCount, 0)
    }

    func testReconnectToIdlePreservesInterruptedSessionTelemetry() {
        let bridge = FakeBridge()
        let model = modelWithLiveSession(bridge)

        bridge.emitConnection(.restarting(attempt: 1, maximum: 3))
        XCTAssertEqual(model.status, "Recorder interrupted — restart 1 of 3")
        XCTAssertEqual(
            model.errorMessage,
            "Recorder session interrupted — recover it from Recordings.")
        bridge.emitConnection(.connecting)
        XCTAssertEqual(model.status, "Recorder session interrupted — reconnecting…")
        XCTAssertEqual(
            model.errorMessage,
            "Recorder session interrupted — recover it from Recordings.")
        bridge.emitConnection(.connected)
        XCTAssertEqual(model.status, "Recorder session interrupted — checking recovery…")
        XCTAssertEqual(
            model.errorMessage,
            "Recorder session interrupted — recover it from Recordings.")
        // A new worker has no durable session state to replay and reports its
        // initial idle snapshot. That is not an explicit stop for the old one.
        bridge.emit(.init(
            name: "state", state: .idle, text: "Local recorder ready", source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))

        XCTAssertTrue(model.recorderSessionInterrupted)
        XCTAssertEqual(model.transcriptLines.map(\.text), ["prior session"])
        XCTAssertEqual(model.sessionName, "old-session")
        XCTAssertEqual(model.noteText, "old note")
        XCTAssertEqual(
            model.status,
            "Recorder session interrupted — transcript and drafts are preserved. Recover it from Recordings.")
        XCTAssertEqual(
            model.errorMessage,
            "Recorder session interrupted — recover it from Recordings.")
    }

    func testSuccessfulTerminalTransitionsClearEndedSessionError() {
        for terminal in [ScarecrowBridgeRuntimeState.idle,
                         .stopped, .discarded] {
            let bridge = FakeBridge()
            let model = modelWithLiveSession(bridge)
            bridge.emit(.init(
                name: "warning", state: .recording, text: "AEC degraded",
                source: nil, micLevel: nil, systemLevel: nil, elapsed: nil,
                decision: nil))
            XCTAssertEqual(model.errorMessage, "AEC degraded")

            bridge.emit(.init(
                name: "state", state: terminal, text: nil, source: nil,
                micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))

            XCTAssertNil(model.errorMessage)
        }
    }

    func testActiveAndFailedRuntimeStatesPreserveSessionError() {
        for state in [ScarecrowBridgeRuntimeState.paused,
                      .recording, .processing, .error] {
            let bridge = FakeBridge()
            let model = modelWithLiveSession(bridge)
            bridge.emit(.init(
                name: "warning", state: .recording, text: "AEC degraded",
                source: nil, micLevel: nil, systemLevel: nil, elapsed: nil,
                decision: nil))

            bridge.emit(.init(
                name: "state", state: state, text: nil, source: nil,
                micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))

            XCTAssertEqual(model.errorMessage, "AEC degraded")
        }
    }

    func testTerminalTransitionPreservesConnectionDegradedError() {
        let bridge = FakeBridge()
        let model = modelWithLiveSession(bridge)
        bridge.emitConnection(.degraded(.init(
            phase: .launcherValidation, errorKind: .launcherUnavailable, elapsedMilliseconds: 0)))

        bridge.emit(.init(
            name: "state", state: .stopped, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))

        XCTAssertEqual(model.errorMessage,
                       "Scarecrow couldn’t find its recorder. Reinstall the app. Select Retry to reconnect.")
    }

    func testTerminalTransitionRestoresConnectionDegradedReasonAfterSessionWarning() {
        let bridge = FakeBridge()
        let model = modelWithLiveSession(bridge)
        bridge.emitConnection(.degraded(.init(
            phase: .launcherValidation, errorKind: .launcherUnavailable, elapsedMilliseconds: 0)))
        bridge.emit(.init(
            name: "warning", state: .recording, text: "AEC degraded",
            source: nil, micLevel: nil, systemLevel: nil, elapsed: nil,
            decision: nil))

        bridge.emit(.init(
            name: "state", state: .stopped, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))

        XCTAssertEqual(model.errorMessage,
                       "Scarecrow couldn’t find its recorder. Reinstall the app. Select Retry to reconnect.")
    }

    /// A new session never inherits telemetry, even when no terminal event arrived.
    func testStartingASessionDoesNotInheritPriorTelemetry() {
        let bridge = FakeBridge()
        let model = modelWithLiveSession(bridge)

        // `.error` retains state for a retry, so telemetry is still present here.
        bridge.emit(.init(
            name: "state", state: .error, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
        XCTAssertEqual(model.transcriptLines.count, 1)
        XCTAssertEqual(model.sessionName, "old-session")

        bridge.emit(.init(
            name: "state", state: .recording, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))

        XCTAssertTrue(model.transcriptLines.isEmpty)
        XCTAssertEqual(model.micLevel, 0)
        XCTAssertEqual(model.wordCount, 0)
    }

    /// Repeated same-state events must not wipe the transcript being accumulated.
    func testRepeatedRecordingEventsDoNotClearTheTranscript() {
        let bridge = FakeBridge()
        let model = modelWithLiveSession(bridge)

        bridge.emit(.init(
            name: "transcript", state: .recording, text: "second line", source: "system",
            micLevel: nil, systemLevel: nil, elapsed: 14, decision: nil))
        bridge.emit(.init(
            name: "meter", state: .recording, text: nil, source: nil,
            micLevel: 0.2, systemLevel: 0.3, elapsed: 15, decision: nil))

        XCTAssertEqual(model.transcriptLines.count, 2)
        XCTAssertEqual(model.transcriptLines.map(\.text), ["prior session", "second line"])
    }

    /// Pausing is mid-session, not a boundary: nothing may be cleared.
    func testPausingDoesNotClearSessionState() {
        let bridge = FakeBridge()
        let model = modelWithLiveSession(bridge)

        bridge.emit(.init(
            name: "state", state: .paused, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))

        XCTAssertEqual(model.transcriptLines.count, 1)
        XCTAssertEqual(model.sessionName, "old-session")
        XCTAssertEqual(model.elapsed, 12)
    }

    func testRecoverProcessingSendsTargetedCommandAndNeverDisconnects() async {
        // Reprocess/Resume Decision on the Recordings list calls
        // recoverProcessing(sessionID:). It must never reconnect the bridge —
        // that would disconnect a session the backend is actively
        // post-processing — and must always carry the selected row's
        // directory name so the backend recovers that exact session.
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: FakeMicrophonePermission(granted: true))
        bridge.emitConnection(.connected)
        bridge.emit(.init(
            name: "state", state: .processing, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))

        model.recoverProcessing(sessionID: "2026-09-10-120000")

        XCTAssertFalse(bridge.connectionCalls.contains("disconnect"))
        XCTAssertTrue(bridge.actionCommands.isEmpty)

        bridge.emit(.init(
            name: "state", state: .stopped, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))

        model.recoverProcessing(sessionID: "2026-09-10-120000")
        await waitForCommandCount(1, on: bridge)

        XCTAssertFalse(bridge.connectionCalls.contains("disconnect"))
        XCTAssertEqual(bridge.actionCommands.count, 1)
        XCTAssertEqual(bridge.actionCommands[0].name, "recover")
        XCTAssertEqual(bridge.actionCommands[0].payload["session_dir"], "2026-09-10-120000")
    }

    func testRetryConnectionDisconnectsBeforeConnecting() async {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        model.retryConnection()
        await Task.yield()
        XCTAssertEqual(bridge.connectionCalls, ["disconnect", "connect"])
        XCTAssertTrue(model.isRetrying)
        XCTAssertTrue(model.showsConnectionProgress)
    }
}
