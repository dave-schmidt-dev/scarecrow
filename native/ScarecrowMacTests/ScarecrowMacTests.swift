import CloudKit
import CryptoKit
import Foundation
import SwiftUI
import XCTest
@testable @_spi(Testing) import ScarecrowMac
@_spi(Testing) import ScarecrowShared

@MainActor
final class ScarecrowMacTests: XCTestCase {
    func testNearbyReceiverDiagnosticsExposeOnlyTransferBoundariesAndElapsedTime() throws {
        XCTAssertEqual(
            ScarecrowNearbyReceiverRuntime.diagnostic(.connectionReady, elapsedMilliseconds: 7),
            .init(
                level: .notice,
                category: ScarecrowLogCategory.outbox,
                message: "boundary=connection_ready outcome=succeeded elapsed_ms=7"))
        XCTAssertEqual(
            ScarecrowNearbyReceiverRuntime.diagnostic(.authenticatedHello, elapsedMilliseconds: 8),
            .init(
                level: .notice,
                category: ScarecrowLogCategory.outbox,
                message: "boundary=authenticated_hello outcome=succeeded elapsed_ms=8"))
        XCTAssertEqual(
            ScarecrowNearbyReceiverRuntime.diagnostic(.durableReceipt, elapsedMilliseconds: 9),
            .init(
                level: .notice,
                category: ScarecrowLogCategory.outbox,
                message: "boundary=durable_receipt outcome=sent elapsed_ms=9"))
        XCTAssertEqual(
            ScarecrowNearbyReceiverRuntime.diagnostic(.failed(.transfer), elapsedMilliseconds: 10),
            .init(
                level: .error,
                category: ScarecrowLogCategory.outbox,
                message: "boundary=transfer outcome=failed elapsed_ms=10"))

        let start = Date(timeIntervalSinceReferenceDate: 1_000)
        var deadline = ScarecrowNearbyTransferDeadline(
            now: start,
            handshakeInterval: 2,
            idleInterval: 1,
            overallInterval: 10)
        let slowCommitFinishedAt = start.addingTimeInterval(1.5)
        XCTAssertThrowsError(try deadline.remaining(at: slowCommitFinishedAt, handshake: false))
        XCTAssertEqual(
            try ScarecrowNearbyReceiverRuntime.receiptSendTimeout(
                deadline: &deadline,
                now: slowCommitFinishedAt),
            1,
            accuracy: 0.000_001)
    }

    func testNearbyReceiverBoundsEveryAuthenticatedTransferSend() async throws {
        final class Counter: @unchecked Sendable {
            let lock = NSLock()
            var cancellations = 0
            var completions = 0
        }

        let queue = DispatchQueue(label: "com.zerodelta.scarecrow.tests.nearby-runtime")
        let stalled = Counter()
        do {
            try await ScarecrowNearbyReceiverRuntime.awaitBoundedSend(
                timeout: 0.01,
                phase: "idle transfer",
                queue: queue,
                cancel: { stalled.lock.withLock { stalled.cancellations += 1 } },
                start: { completion in
                    queue.asyncAfter(deadline: .now() + 0.05) {
                        stalled.lock.withLock { stalled.completions += 1 }
                        completion(nil)
                    }
                })
            XCTFail("expected bounded send timeout")
        } catch let error as ScarecrowNearbyError {
            XCTAssertEqual(error, .timeout("idle transfer"))
        }
        try await Task.sleep(nanoseconds: 100_000_000)
        XCTAssertEqual(stalled.cancellations, 1)
        XCTAssertEqual(stalled.completions, 1)

        let completed = Counter()
        try await ScarecrowNearbyReceiverRuntime.awaitBoundedSend(
            timeout: 0.1,
            phase: "handshake",
            queue: queue,
            cancel: { completed.lock.withLock { completed.cancellations += 1 } },
            start: { completion in
                completed.lock.withLock { completed.completions += 1 }
                completion(nil)
            })
        XCTAssertEqual(completed.cancellations, 0)
        XCTAssertEqual(completed.completions, 1)
    }

    func testLocalRecorderModelOwnsLifecycleStreamsAndAnnotations() async {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: FakeMicrophonePermission(granted: true))
        bridge.emitConnection(.connected)
        XCTAssertTrue(model.canStart)

        model.sessionName = "weekly-review"
        model.start()
        await waitForStart(on: bridge)
        XCTAssertEqual(bridge.commands.first?.name, "start")
        XCTAssertEqual(bridge.commands.first?.payload["session_name"], "weekly-review")

        bridge.emit(.init(name: "meter", state: .recording, text: nil, source: nil, micLevel: 0.4, systemLevel: 0.7, elapsed: 9, decision: nil))
        bridge.emit(.init(name: "transcript", state: .recording, text: "question", source: "mic", micLevel: nil, systemLevel: nil, elapsed: 8, decision: nil))
        bridge.emit(.init(name: "transcript", state: .recording, text: "roadmap", source: "system", micLevel: nil, systemLevel: nil, elapsed: 9, decision: nil))
        bridge.emit(.init(name: "transcript", state: .recording, text: "bookmark added", source: "injection", micLevel: nil, systemLevel: nil, elapsed: 10, decision: nil))
        XCTAssertEqual(model.runtimeState, .recording)
        XCTAssertEqual(model.micLevel, 0.4)
        XCTAssertEqual(model.systemLevel, 0.7)
        XCTAssertEqual(model.transcriptLines.map(\.lane), [.microphone, .system, .event])
        XCTAssertEqual(model.transcriptLines.map(\.displayText), [
            "[MIC] question",
            "[SYSTEM] roadmap",
            "[EVENT] bookmark added",
        ])
        // Each line carries the recording position it arrived at, which is what
        // the transcript's shared time column groups on.
        XCTAssertEqual(model.transcriptLines.map(\.elapsed), [8, 9, 10])

        model.contextText = "Acme is spelled ACME"
        model.submitContext()
        await Task.yield()
        model.taskText = "Send the recap"
        model.submitTask()
        await Task.yield()
        model.speakerHints = "mic:Dave sys:Alex"
        model.submitSpeakerHints()
        await Task.yield()
        model.noteText = "Decision moved to Friday"
        model.submitNote()
        await Task.yield()
        XCTAssertTrue(bridge.commands.contains { $0.name == "context" && $0.payload["text"] == "Acme is spelled ACME" })
        XCTAssertTrue(bridge.commands.contains { $0.name == "task" && $0.payload["text"] == "Send the recap" })
        XCTAssertTrue(bridge.commands.contains { $0.name == "speaker" && $0.payload["text"] == "mic:Dave sys:Alex" })
        XCTAssertTrue(bridge.commands.contains { $0.name == "note" && $0.payload["text"] == "Decision moved to Friday" })
        XCTAssertEqual(model.contextText, "")
        XCTAssertEqual(model.taskText, "")
        XCTAssertEqual(model.speakerHints, "")
        XCTAssertEqual(model.noteText, "")
        XCTAssertEqual(model.annotationNotice, "Notes saved.")
        XCTAssertFalse(model.annotationNoticeIsError)
    }

    func testDeniedMicrophonePermissionNeverSendsStart() async {
        let bridge = FakeBridge()
        let permission = FakeMicrophonePermission(granted: false)
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge, microphonePermission: permission)
        bridge.emitConnection(.connected)

        model.start()
        await waitForPermission(on: permission)

        XCTAssertEqual(permission.requestCount, 1)
        XCTAssertFalse(bridge.commands.contains { $0.name == "start" })
        XCTAssertEqual(model.status, "Microphone access required")
        XCTAssertEqual(
            model.errorMessage,
            "Microphone access is required to record. Allow Scarecrow in System Settings, then try again.")
    }

    func testGrantedMicrophonePermissionSendsStart() async {
        let bridge = FakeBridge()
        let permission = FakeMicrophonePermission(granted: true)
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge, microphonePermission: permission)
        bridge.emitConnection(.connected)

        model.start()
        await waitForStart(on: bridge)

        XCTAssertEqual(permission.requestCount, 1)
        XCTAssertEqual(bridge.commands.map(\.name), ["start"])
    }

    func testLateTranscriptWindowTimestampDoesNotRewindRecordingClock() {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        bridge.emitConnection(.connected)

        bridge.emit(.init(
            name: "meter", state: .recording, text: nil, source: nil,
            micLevel: 0.5, systemLevel: 0.2, elapsed: 260, decision: nil))
        bridge.emit(.init(
            name: "transcript", state: .recording, text: "late system line",
            source: "system", micLevel: nil, systemLevel: nil, elapsed: 61,
            decision: nil))

        XCTAssertEqual(model.elapsed, 260)
        XCTAssertEqual(model.transcriptLines.map(\.elapsed), [61])
        XCTAssertEqual(model.transcriptRows.flatMap(\.system), ["late system line"])

        bridge.emit(.init(
            name: "state", state: .stopped, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
        bridge.emit(.init(
            name: "meter", state: .recording, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: 2, decision: nil))
        XCTAssertEqual(model.elapsed, 2)
    }

    func testStartDefersBusyInputInventoryUntilPostStartRefresh() async {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: FakeMicrophonePermission(granted: true))
        bridge.emitConnection(.connected)
        bridge.beforeCommandReturns = { command in
            switch command {
            case "start":
                bridge.emit(.init(
                    name: "capabilities", state: nil, text: nil, source: nil,
                    micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
                    capabilities: ["input_devices"]))
                bridge.emit(.init(
                    name: "state", state: .recording, text: nil, source: nil,
                    micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
            case "input_devices":
                bridge.emit(.init(
                    name: "input_devices", state: .recording, text: nil, source: nil,
                    micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
                    inputDevices: [.init(id: 7, name: "USB Mic")], activeInputID: 7,
                    success: true, responseCommand: "input_devices"))
            default:
                break
            }
        }

        model.start()
        await waitForStart(on: bridge)
        await waitForCommandCount(2, on: bridge)

        let inputQueries = bridge.actionCommands.filter { $0.name == "input_devices" }
        XCTAssertEqual(inputQueries.count, 1)
        XCTAssertEqual(bridge.actionCommands.map(\.name), ["start", "input_devices"])
        XCTAssertNil(model.errorMessage)
        XCTAssertEqual(model.selectedInputID, 7)
        XCTAssertEqual(model.inputDevices.first?.name, "USB Mic")
    }

    func testPostStartMetadataReadsAreSerializedAndInputDiscoverySurvives() async {
        let bridge = FakeBridge()
        bridge.rejectsOverlappingCommands = true
        bridge.holdReadCommands = true
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: FakeMicrophonePermission(granted: true))
        bridge.emitConnection(.connected)
        bridge.beforeCommandReturns = { command in
            switch command {
            case "start":
                bridge.emit(.init(
                    name: "capabilities", state: nil, text: nil, source: nil,
                    micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
                    capabilities: ["input_devices"]))
                bridge.emit(.init(
                    name: "state", state: .recording, text: nil, source: nil,
                    micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
            case "annotations":
                bridge.emit(.init(
                    name: "annotation_snapshot", state: .recording, text: nil, source: nil,
                    micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
                    success: true, annotations: [], annotationRevision: 1,
                    responseCommand: "annotations"))
            case "input_devices":
                bridge.emit(.init(
                    name: "input_devices", state: .recording, text: nil, source: nil,
                    micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
                    inputDevices: [.init(id: 7, name: "USB Mic")], activeInputID: 7,
                    success: true, responseCommand: "input_devices"))
            default:
                break
            }
        }

        model.start()
        await waitForStart(on: bridge)
        try? await Task.sleep(for: .milliseconds(80))

        let readCommands = bridge.commands
            .filter { $0.name == "annotations" || $0.name == "input_devices" }
            .map(\.name)
        XCTAssertEqual(readCommands, ["annotations", "input_devices"])
        XCTAssertEqual(model.selectedInputID, 7)
        XCTAssertEqual(model.inputDevices.first?.name, "USB Mic")
        XCTAssertNil(model.errorMessage)
        XCTAssertFalse(model.status.contains("operation is active"))
    }

    func testReconnectMetadataReadsAreSerializedWithoutDuplicateInventory() async {
        let bridge = FakeBridge()
        bridge.rejectsOverlappingCommands = true
        bridge.holdReadCommands = true
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        bridge.emitConnection(.connected)
        bridge.beforeCommandReturns = { command in
            switch command {
            case "annotations":
                bridge.emit(.init(
                    name: "annotation_snapshot", state: .recording, text: nil, source: nil,
                    micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
                    success: true, annotations: [], annotationRevision: 1,
                    responseCommand: "annotations"))
            case "input_devices":
                bridge.emit(.init(
                    name: "input_devices", state: .recording, text: nil, source: nil,
                    micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
                    inputDevices: [.init(id: 7, name: "USB Mic")], activeInputID: 7,
                    success: true, responseCommand: "input_devices"))
            default:
                break
            }
        }

        bridge.emit(.init(
            name: "capabilities", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            capabilities: ["input_devices"]))
        bridge.emit(.init(
            name: "state", state: .recording, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: 10, decision: nil))
        try? await Task.sleep(for: .milliseconds(80))

        let readCommands = bridge.commands
            .filter { $0.name == "annotations" || $0.name == "input_devices" }
            .map(\.name)
        XCTAssertEqual(readCommands, ["annotations", "input_devices"])
        XCTAssertEqual(model.selectedInputID, 7)
        XCTAssertEqual(model.inputDevices.first?.name, "USB Mic")
        XCTAssertNil(model.errorMessage)
        XCTAssertFalse(model.status.contains("operation is active"))
    }

    func testFailedAnnotationRefreshStillLoadsCurrentInput() async {
        let bridge = FakeBridge()
        bridge.rejectsOverlappingCommands = true
        bridge.holdReadCommands = true
        bridge.commandErrors["annotations"] = ScarecrowBridgeClientError.commandFailed("snapshot refused")
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: FakeMicrophonePermission(granted: true))
        bridge.emitConnection(.connected)
        bridge.beforeCommandReturns = { command in
            if command == "start" {
                bridge.emit(.init(
                    name: "capabilities", state: nil, text: nil, source: nil,
                    micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
                    capabilities: ["input_devices"]))
                bridge.emit(.init(
                    name: "state", state: .recording, text: nil, source: nil,
                    micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
            } else if command == "input_devices" {
                bridge.emit(.init(
                    name: "input_devices", state: .recording, text: nil, source: nil,
                    micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
                    inputDevices: [.init(id: 7, name: "USB Mic")], activeInputID: 7,
                    success: true, responseCommand: "input_devices"))
            }
        }

        model.start()
        await waitForStart(on: bridge)
        try? await Task.sleep(for: .milliseconds(80))

        XCTAssertEqual(model.selectedInputID, 7)
        XCTAssertEqual(model.inputDevices.first?.name, "USB Mic")
        XCTAssertFalse(model.status.contains("operation is active"))
        XCTAssertNotEqual(model.errorMessage, "command operation is active")
    }

    func testStaleSessionDoesNotContinueQueuedInputRefresh() async {
        let bridge = FakeBridge()
        bridge.holdReadCommands = true
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        bridge.emitConnection(.connected)
        bridge.beforeCommandReturns = { command in
            if command == "annotations" {
                bridge.emit(.init(
                    name: "state", state: .stopped, text: nil, source: nil,
                    micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
            }
        }

        bridge.emit(.init(
            name: "capabilities", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            capabilities: ["input_devices"]))
        bridge.emit(.init(
            name: "state", state: .recording, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: 10, decision: nil))
        await waitForAnnotationRequest(on: bridge)
        try? await Task.sleep(for: .milliseconds(80))

        XCTAssertEqual(model.runtimeState, .stopped)
        XCTAssertFalse(bridge.commands.contains { $0.name == "input_devices" })
    }

    func testInputInventoryRetriesOnceAfterRecorderSlotIsBusy() async {
        let bridge = FakeBridge()
        bridge.busyInputResponsesRemaining = 1
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        bridge.emitConnection(.connected)
        bridge.beforeCommandReturns = { command in
            guard command == "input_devices" else { return }
            bridge.emit(.init(
                name: "input_devices", state: .idle, text: nil, source: nil,
                micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
                inputDevices: [.init(id: 7, name: "USB Mic")], activeInputID: 7,
                success: true, responseCommand: "input_devices"))
        }

        bridge.emit(.init(
            name: "capabilities", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            capabilities: ["input_devices"]))
        try? await Task.sleep(for: .milliseconds(250))

        XCTAssertEqual(bridge.commands.filter { $0.name == "input_devices" }.count, 2)
        XCTAssertEqual(model.selectedInputID, 7)
        XCTAssertEqual(model.inputDevices.first?.name, "USB Mic")
    }

    func testLateStartTimeoutIsSuppressedAfterRecordingStateArrives() async {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: FakeMicrophonePermission(granted: true))
        bridge.emitConnection(.connected)
        bridge.commandErrors["start"] = ScarecrowBridgeClientError.commandFailed(
            "Recorder response timed out.")
        bridge.beforeCommandReturns = { command in
            guard command == "start" else { return }
            bridge.emit(.init(
                name: "state", state: .recording, text: nil, source: nil,
                micLevel: nil, systemLevel: nil, elapsed: 0, decision: nil))
        }

        model.start()
        await waitForStart(on: bridge)
        for _ in 0..<100 where model.runtimeState != .recording {
            await Task.yield()
        }
        await Task.yield()

        XCTAssertEqual(model.runtimeState, .recording)
        XCTAssertNil(model.errorMessage)
    }

    func testStartTimeoutStillSurfacesWhileRecorderRemainsIdle() async {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: FakeMicrophonePermission(granted: true))
        bridge.emitConnection(.connected)
        bridge.commandErrors["start"] = ScarecrowBridgeClientError.commandFailed(
            "Recorder response timed out.")

        model.start()
        await waitForStart(on: bridge)
        for _ in 0..<100 where model.errorMessage == nil {
            await Task.yield()
        }

        XCTAssertEqual(model.runtimeState, .idle)
        XCTAssertEqual(model.errorMessage, "Recorder response timed out.")
    }

    func testMicrophonePermissionStatesHaveTruthfulSettingsPresentation() {
        XCTAssertEqual(ScarecrowMacMicrophonePermissionState.allowed.label, "Allowed")
        XCTAssertEqual(ScarecrowMacMicrophonePermissionState.notRequested.label, "Not requested")
        XCTAssertEqual(ScarecrowMacMicrophonePermissionState.denied.label, "Denied")
        XCTAssertTrue(ScarecrowMacMicrophonePermissionState.denied.detail.contains("System Settings"))
        XCTAssertEqual(
            ScarecrowMacContentView.systemAudioPermissionGuidance,
            "macOS requests System Audio Recording when the first tap-backed recording starts.")
    }

    func testSettingsMicrophoneRequestRefreshesPermissionWithoutStarting() async {
        let bridge = FakeBridge()
        let permission = FakeMicrophonePermission(
            state: .notRequested, requestedState: .allowed)
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge, microphonePermission: permission)

        model.requestMicrophonePermission()
        XCTAssertTrue(model.isRequestingMicrophonePermission)
        await waitForPermission(on: permission)
        for _ in 0..<100 where model.isRequestingMicrophonePermission {
            await Task.yield()
        }

        XCTAssertEqual(model.microphonePermissionState, .allowed)
        XCTAssertFalse(model.isRequestingMicrophonePermission)
        XCTAssertEqual(permission.requestCount, 1)
        XCTAssertFalse(bridge.commands.contains { $0.name == "start" })
    }

    // MARK: - Session-state lifecycle (row 0o)

    /// Builds a model that has already accumulated a full session's worth of state.
    private func modelWithLiveSession(_ bridge: FakeBridge) -> ScarecrowLocalRecorderViewModel {
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: FakeMicrophonePermission(granted: true))
        bridge.emitConnection(.connected)
        bridge.emit(.init(
            name: "input_devices", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            inputDevices: [.init(id: 3, name: "Built-in")]))
        bridge.emit(.init(
            name: "meter", state: .recording, text: nil, source: nil,
            micLevel: 0.4, systemLevel: 0.7, elapsed: 12, decision: nil, wordCount: 25))
        bridge.emit(.init(
            name: "transcript", state: .recording, text: "prior session", source: "mic",
            micLevel: nil, systemLevel: nil, elapsed: 12, decision: nil))
        model.sessionName = "old-session"
        model.contextText = "old context"
        model.taskText = "old task"
        model.speakerHints = "mic:Dave"
        model.noteText = "old note"
        return model
    }

    // MARK: - Task 2.1: annotation reconnect replay

    private func snapshotEvent(
        revision: Int, session: String, _ items: [ScarecrowBridgeAnnotation]
    ) -> ScarecrowBridgeEvent {
        .init(
            name: "annotation_snapshot", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            annotations: items, annotationRevision: revision,
            annotationSessionID: session)
    }

    private static let noteA = ScarecrowBridgeAnnotation(
        id: "3F2504E0-4F89-11D3-9A0C-0305E82C3301", command: "note",
        text: "durable one", elapsed: 12, source: "mac")
    private static let noteB = ScarecrowBridgeAnnotation(
        id: "3F2504E0-4F89-11D3-9A0C-0305E82C3302", command: "speaker",
        text: "mic:Dave", elapsed: 30, source: "mac")

    private func stateEvent(
        _ state: ScarecrowBridgeRuntimeState,
        elapsed: Double?,
        startedAt: Date?,
        session: String = "/r/session-a"
    ) -> ScarecrowBridgeEvent {
        .init(
            name: "state", state: state, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: elapsed, decision: nil,
            annotationSessionID: session, sessionStartedAt: startedAt)
    }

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
        bridge.commandErrors["input_devices"] = ScarecrowBridgeClientError.commandFailed(
            "Recorder response timed out.")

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
        bridge.commandError = ScarecrowBridgeClientError.commandFailed(
            "Recorder response timed out.")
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

        bridge.emitConnection(.restarting(attempt: 1))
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
        bridge.emitConnection(.degraded("venv missing"))

        bridge.emit(.init(
            name: "state", state: .stopped, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))

        XCTAssertEqual(model.errorMessage, "venv missing")
    }

    func testTerminalTransitionRestoresConnectionDegradedReasonAfterSessionWarning() {
        let bridge = FakeBridge()
        let model = modelWithLiveSession(bridge)
        bridge.emitConnection(.degraded("venv missing"))
        bridge.emit(.init(
            name: "warning", state: .recording, text: "AEC degraded",
            source: nil, micLevel: nil, systemLevel: nil, elapsed: nil,
            decision: nil))

        bridge.emit(.init(
            name: "state", state: .stopped, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))

        XCTAssertEqual(model.errorMessage, "venv missing")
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

        bridge.emit(.init(
            name: "state", state: .paused, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
        XCTAssertEqual(ringAction(), .resume)
        // Terminal actions are offered from the paused state.
        XCTAssertTrue(model.canStop)

        bridge.emit(.init(
            name: "state", state: .processing, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
        // The rail owns the actions while processing; the ring is inert.
        XCTAssertNil(ringAction())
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
        bridge.commandErrors["pause"] = ScarecrowBridgeClientError.commandFailed(
            "Recorder response timed out.")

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

    func testCaptureRingKeepsYellowStartPresentationWhileStartIsPending() {
        XCTAssertEqual(
            ScarecrowMacCaptureRingAction.resolve(
                canPause: false, canResume: false, canStart: false, isStartPending: true),
            .start)
        XCTAssertNil(
            ScarecrowMacCaptureRingAction.resolve(
                canPause: false, canResume: false, canStart: false))
    }

    func testStartLeaseClearsOnDeniedPermissionAndRecordingState() async {
        let bridge = FakeBridge()
        let denied = FakeMicrophonePermission(granted: false)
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
        await waitForStart(on: bridge)
        for _ in 0..<100 where model.isStarting { await Task.yield() }

        XCTAssertFalse(model.isStarting)
        XCTAssertEqual(model.runtimeState, .idle)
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

    func testTerminalStateKeepsAnUnansweredSummaryDecisionReadable() {
        let bridge = FakeBridge()
        let model = modelWithLiveSession(bridge)
        let request = ScarecrowBridgeDecisionRequest(
            id: "summary-9", kind: "summary", prompt: "Review generated summary",
            options: ["accept", "edit"], summary: "## Summary\n\nStanding draft")
        bridge.emit(.init(name: "decision_request", state: .processing, text: nil, source: nil,
                          micLevel: nil, systemLevel: nil, elapsed: nil, decision: request))
        XCTAssertEqual(model.decisionText, "## Summary\n\nStanding draft")

        // Skip-summary emits pipeline_finished without clearing the request,
        // then the runtime goes terminal. The card is still on screen and the
        // owner has yet to answer it, so its body must survive.
        bridge.emit(.init(name: "pipeline_finished", state: .processing, text: nil, source: nil,
                          micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
                          success: true, summarySkipped: true))
        bridge.emit(.init(name: "lifecycle", state: .stopped, text: nil, source: nil,
                          micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))

        XCTAssertEqual(model.pendingDecision, request)
        XCTAssertEqual(model.decisionText, "## Summary\n\nStanding draft")
        // Session drafts are not the decision's, and still clear.
        XCTAssertEqual(model.sessionName, "")
        XCTAssertEqual(model.noteText, "")
        XCTAssertTrue(model.transcriptLines.isEmpty)
    }

    private func waitForStart(on bridge: FakeBridge) async {
        for _ in 0..<100 {
            if bridge.commands.contains(where: { $0.name == "start" }) { return }
            await Task.yield()
        }
    }

    private func waitForCommandCount(_ count: Int, on bridge: FakeBridge) async {
        for _ in 0..<100 {
            if bridge.actionCommands.count >= count { return }
            await Task.yield()
        }
    }

    private func waitForAnnotationRequest(on bridge: FakeBridge) async {
        for _ in 0..<100 {
            if bridge.commands.contains(where: { $0.name == "annotations" }) { return }
            await Task.yield()
        }
    }

    private func waitForDecisionCount(_ count: Int, on bridge: FakeBridge) async {
        for _ in 0..<100 {
            if bridge.decisions.count >= count { return }
            await Task.yield()
        }
    }

    private func waitForAnnotationMutationToFinish(
        on model: ScarecrowLocalRecorderViewModel
    ) async {
        for _ in 0..<100 {
            if !model.isAnnotationMutationInFlight { return }
            await Task.yield()
        }
    }

    private func waitForPermission(on permission: FakeMicrophonePermission) async {
        for _ in 0..<100 {
            if permission.requestCount == 1 { return }
            await Task.yield()
        }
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
            id: "decision-1", kind: "task", prompt: "Review tasks", options: ["accept", "replace"])
        bridge.emit(.init(
            name: "decision", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: firstRequest))
        XCTAssertEqual(model.pendingDecision?.id, "decision-1")

        bridge.delaysDecisions = true
        model.acceptTasks()
        await waitForDecisionCount(1, on: bridge)

        let secondRequest = ScarecrowBridgeDecisionRequest(
            id: "decision-2", kind: "task", prompt: "Review newer tasks", options: ["accept", "replace"])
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

    func testTranscriptFollowSentinelIgnoresUnsettledProgrammaticScroll() {
        let now = Date(timeIntervalSinceReferenceDate: 10)
        XCTAssertFalse(ScarecrowMacContentView.shouldApplyTranscriptFollowSentinel(
            viewportHeight: 0, programmaticScrollUntil: nil, now: now))
        XCTAssertFalse(ScarecrowMacContentView.shouldApplyTranscriptFollowSentinel(
            viewportHeight: 300,
            programmaticScrollUntil: now.addingTimeInterval(0.5),
            now: now))
        XCTAssertTrue(ScarecrowMacContentView.shouldApplyTranscriptFollowSentinel(
            viewportHeight: 300,
            programmaticScrollUntil: now.addingTimeInterval(-0.5),
            now: now))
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

    func testRetryConnectionDisconnectsBeforeConnecting() async {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        model.retryConnection()
        await Task.yield()
        XCTAssertEqual(bridge.connectionCalls, ["disconnect", "connect"])
        XCTAssertTrue(model.isRetrying)
        XCTAssertTrue(model.showsConnectionProgress)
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
        XCTAssertEqual(model.decisionText, "## Summary\n\nFirst draft")
        model.decisionText = "## Summary\n\nRevised draft"
        model.sendSummaryForRevision()
        XCTAssertEqual(model.errorMessage, "Enter revision instructions before sending.")
        XCTAssertTrue(bridge.decisions.isEmpty || bridge.decisions.last?.request != summaryRequest)
        model.summaryRevisionInstructions = "Shorten the conclusion and correct the date."
        model.sendSummaryForRevision()
        await Task.yield()
        XCTAssertEqual(bridge.decisions.last?.value, "edit")
        XCTAssertEqual(
            bridge.decisions.last?.note,
            "Shorten the conclusion and correct the date.")
        XCTAssertEqual(model.decisionText, "## Summary\n\nRevised draft")
        XCTAssertEqual(model.summaryRevisionInstructions, "")
        XCTAssertEqual(model.pendingDecision, summaryRequest)
        XCTAssertTrue(model.isAwaitingSummaryRevision)

        let revisedSummaryRequest = ScarecrowBridgeDecisionRequest(
            id: "summary-2", kind: "summary", prompt: "Review generated summary",
            options: ["accept", "edit"], summary: "## Summary\n\nGenerated second draft")
        bridge.emit(.init(name: "decision_request", state: .processing, text: nil, source: nil,
                          micLevel: nil, systemLevel: nil, elapsed: nil, decision: revisedSummaryRequest))
        XCTAssertEqual(model.decisionText, "## Summary\n\nGenerated second draft")
        XCTAssertFalse(model.isAwaitingSummaryRevision)
        model.decisionText = "## Summary\n\nOwner-edited draft"
        model.acceptSummary()
        await Task.yield()
        XCTAssertEqual(bridge.decisions.last?.value, "accept")
        XCTAssertEqual(bridge.decisions.last?.note, "## Summary\n\nOwner-edited draft")
        XCTAssertNil(model.pendingDecision)

        let taskRequest = ScarecrowBridgeDecisionRequest(
            id: "task-1", kind: "task", prompt: "Review action items", options: ["accept", "replace"],
            tasks: ["Send recap", "Follow up"])
        bridge.emit(.init(name: "decision_request", state: .processing, text: nil, source: nil,
                          micLevel: nil, systemLevel: nil, elapsed: nil, decision: taskRequest))
        XCTAssertEqual(model.decisionText, "")
        model.decisionText = "Send recap\nFollow up next week"
        model.replaceTasks()
        await Task.yield()
        XCTAssertEqual(bridge.decisions.last?.value, "replace")
        XCTAssertEqual(bridge.decisions.last?.note, "Send recap\nFollow up next week")

        bridge.emitConnection(.restarting(attempt: 2))
        XCTAssertTrue(model.status.contains("restart 2"))
        bridge.emitConnection(.degraded("venv missing"))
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

    func testFailedPipelineFinishClearsAnyPendingSummaryDecision() {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        let request = ScarecrowBridgeDecisionRequest(
            id: "summary-timeout", kind: "summary", prompt: "Review generated summary",
            options: ["accept", "edit"], summary: "## Summary\n\nDraft")
        bridge.emit(.init(
            name: "decision_request", state: .processing, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: request))
        model.summaryRevisionInstructions = "Make it shorter"

        bridge.emit(.init(
            name: "pipeline_finished", state: .processing,
            text: nil, source: nil, micLevel: nil, systemLevel: nil,
            elapsed: nil, decision: nil, success: false))

        XCTAssertNil(model.pendingDecision)
        XCTAssertEqual(model.decisionText, "")
        XCTAssertEqual(model.summaryRevisionInstructions, "")
        XCTAssertFalse(model.isAwaitingSummaryRevision)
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

    func testFieldSignalVisibleFixturesCoverEveryRequiredState() {
        let expected: [ScarecrowDesign.FieldSignalState] = [
            .idle, .recording, .paused, .processing,
            .pending, .degraded, .interrupted, .error,
        ]

        XCTAssertEqual(ScarecrowDesign.fieldSignalFixtures, expected)
        XCTAssertEqual(expected.map(\.label), [
            "IDLE", "RECORDING", "PAUSED", "PROCESSING",
            "PENDING", "DEGRADED", "INTERRUPTED", "ERROR",
        ])
        for state in ScarecrowDesign.fieldSignalFixtures {
            XCTAssertFalse(state.label.isEmpty)
            XCTAssertFalse(state.title.isEmpty)
            XCTAssertFalse(state.defaultDetail.isEmpty)
            XCTAssertEqual(state.label, state.rawValue.uppercased())
        }
    }

    func testSharedDestinationMetadataDescribesAllCrossPlatformSurfaces() {
        XCTAssertEqual(
            ScarecrowDesign.Destination.allCases.map(\.title),
            ["Capture", "Recordings", "Inputs", "Connections", "Settings"])
        XCTAssertEqual(
            ScarecrowDesign.Destination.allCases.map(\.navigationIdentifier),
            ["scarecrow.nav.capture", "scarecrow.nav.recordings", "scarecrow.nav.inputs", "scarecrow.nav.connections", "scarecrow.nav.settings"])
        XCTAssertEqual(
            ScarecrowDesign.Destination.allCases.map(\.pageIdentifier),
            ["scarecrow.page.capture", "scarecrow.page.recordings", "scarecrow.page.inputs", "scarecrow.page.connections", "scarecrow.page.settings"])
        XCTAssertTrue(ScarecrowDesign.Destination.allCases.allSatisfy { !$0.symbolName.isEmpty })
    }

    func testMacShellDestinationsExcludeInputsAndConnections() {
        let destinations = ScarecrowDesign.Destination.allCases.filter { $0 != .inputs && $0 != .connections }
        XCTAssertEqual(destinations.map(\.title), ["Capture", "Recordings", "Settings"])
    }

    func testMacSettingsUseSharedThreeCardOrderAndPhoneLikeContentWidth() {
        XCTAssertEqual(
            ScarecrowMacContentView.settingsCards.map(\.title),
            ["Device & transfer", "Recordings", "Access"])
        XCTAssertEqual(ScarecrowMacContentView.settingsCards.count, 3)
        XCTAssertGreaterThanOrEqual(ScarecrowMacContentView.settingsContentMaxWidth, 620)
        XCTAssertLessThanOrEqual(ScarecrowMacContentView.settingsContentMaxWidth, 680)
    }

    func testExactManifestThenChunkFetchAndTranscript() async throws {
        let fixture = try Fixture()
        let database = FakeDatabase(records: fixture.records)
        let speech = FakeSpeech(result: "hello from mac")
        let coordinator = fixture.coordinator(database: database, speech: speech)
        let result = try await coordinator.run(sessionID: fixture.sessionID, onProgress: { _ in }, onTranscript: { _ in })
        XCTAssertEqual(result.chunkRecordName, fixture.chunkName)
        XCTAssertEqual(result.transcript, "hello from mac")
        XCTAssertEqual(database.requestedNames, [fixture.manifestName, fixture.chunkName])
    }

    func testAssetsAreCopiedBeforeRead() async throws {
        let fixture = try Fixture()
        let staging = try temporaryDirectory()
        let database = FakeDatabase(records: fixture.records)
        let coordinator = fixture.coordinator(database: database, speech: FakeSpeech(result: "ok"), staging: staging)
        _ = try await coordinator.run(sessionID: fixture.sessionID, onProgress: { _ in }, onTranscript: { _ in })
        let staged = try FileManager.default.contentsOfDirectory(at: staging, includingPropertiesForKeys: nil)
        XCTAssertEqual(staged.count, 2)
        XCTAssertTrue(staged.allSatisfy { $0.path.contains(staging.path) })
    }

    func testSizeDigestWAVAndVADFailures() async throws {
        let fixture = try Fixture()
        do {
            let db = FakeDatabase(records: fixture.records, mutateChunk: { record in
                record["sha256"] = "0".repeated(64) as NSString
            })
            _ = try await fixture.coordinator(database: db, speech: FakeSpeech(result: "unused")).run(sessionID: fixture.sessionID, onProgress: { _ in }, onTranscript: { _ in })
            XCTFail("expected digest failure")
        } catch let error as ScarecrowMacError {
            guard case .invalidRecord = error else { return XCTFail("unexpected error: \(error)") }
        }

        let badFixture = try Fixture(audio: Data(repeating: 0, count: 20))
        do {
            _ = try await badFixture.coordinator(database: FakeDatabase(records: badFixture.records), speech: FakeSpeech(result: "unused")).run(sessionID: badFixture.sessionID, onProgress: { _ in }, onTranscript: { _ in })
            XCTFail("expected WAV failure")
        } catch let error as ScarecrowMacError {
            guard case .invalidWAV = error else { return XCTFail("unexpected error: \(error)") }
        }

        let silent = try Fixture(audio: Fixture.wav(samples: Array(repeating: 0, count: 800)))
        do {
            _ = try await silent.coordinator(database: FakeDatabase(records: silent.records), speech: FakeSpeech(result: "unused")).run(sessionID: silent.sessionID, onProgress: { _ in }, onTranscript: { _ in })
            XCTFail("expected VAD failure")
        } catch let error as ScarecrowMacError {
            guard case .vadRejected = error else { return XCTFail("unexpected error: \(error)") }
        }
    }

    func testBusyTimeoutAndAccountErrors() async throws {
        let fixture = try Fixture()
        do {
            _ = try await fixture.coordinator(database: FakeDatabase(records: fixture.records), speech: FakeSpeech(error: .busy)).run(sessionID: fixture.sessionID, onProgress: { _ in }, onTranscript: { _ in })
            XCTFail("expected busy")
        } catch let error as ScarecrowMacError { XCTAssertEqual(error, .busy) }

        do {
            let speech = FakeSpeech(result: "never", delay: 1)
            let coordinator = fixture.coordinator(database: FakeDatabase(records: fixture.records), speech: speech, speechTimeout: 0.01)
            _ = try await coordinator.run(sessionID: fixture.sessionID, onProgress: { _ in }, onTranscript: { _ in })
            XCTFail("expected timeout")
        } catch let error as ScarecrowMacError {
            XCTAssertEqual(error, .timeout("speech request"))
        }

        do {
            let database = FakeDatabase(records: [:], cloudError: .accountUnavailable)
            _ = try await fixture.coordinator(database: database, speech: FakeSpeech(result: "unused")).run(sessionID: fixture.sessionID, onProgress: { _ in }, onTranscript: { _ in })
            XCTFail("expected account error")
        } catch let error as ScarecrowMacError { XCTAssertEqual(error, .accountUnavailable) }
    }

    func testSessionIDValidation() {
        XCTAssertTrue(ScarecrowMacCoordinator.isValidSessionID("2026-08-23_01.test"))
        XCTAssertFalse(ScarecrowMacCoordinator.isValidSessionID("../../private"))
        XCTAssertFalse(ScarecrowMacCoordinator.isValidSessionID(""))
    }

    func testSpeechStackEndpointPrefersRuntimeOverrideAndRejectsBlankValues() {
        XCTAssertEqual(
            ScarecrowSpeechStackEndpoint.resolve(override: " /tmp/override.sock ", stamped: "/tmp/stamped.sock"),
            "/tmp/override.sock")
        XCTAssertEqual(
            ScarecrowSpeechStackEndpoint.resolve(override: "  ", stamped: " /tmp/stamped.sock\n"),
            "/tmp/stamped.sock")
        XCTAssertNil(ScarecrowSpeechStackEndpoint.resolve(override: nil, stamped: "\n"))
    }

    func testSpeechDaemonProtocolMatchesVersionTwoFraming() throws {
        let frame = try ScarecrowSpeechDaemonProtocol.request(
            audioPath: "/tmp/capture.wav", requestID: "request-1", timeout: 20)
        XCTAssertEqual(Array(frame.prefix(5)), [0, 0, 0, UInt8(frame.count - 4), 1])
        let object = try XCTUnwrap(
            JSONSerialization.jsonObject(with: frame.dropFirst(5)) as? [String: Any])
        XCTAssertEqual(object["protocol_version"] as? Int, 2)
        XCTAssertEqual(object["kind"] as? String, "stt_path")
        XCTAssertEqual((object["params"] as? [String: String])?["audio_path"], "/tmp/capture.wav")

        let payload = try JSONSerialization.data(withJSONObject: ["result": ["text": "hello"]])
        XCTAssertEqual(
            try ScarecrowSpeechDaemonProtocol.transcript(frameType: 2, payload: payload),
            "hello")
    }

    func testRecordingMetadataUsesSessionSidecarWithoutMovingCanonicalAssets() throws {
        let root = try temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let sessionID = "2026-08-29_11-00-00"
        let session = root.appendingPathComponent(sessionID, isDirectory: true)
        try FileManager.default.createDirectory(at: session, withIntermediateDirectories: true)
        try Data([1, 2, 3]).write(to: session.appendingPathComponent("audio.wav"))
        try Data("{}\n".utf8).write(to: session.appendingPathComponent("transcript.jsonl"))
        let manifestURL = session.appendingPathComponent("manifest.json")
        let manifest = Data("immutable-manifest".utf8)
        try manifest.write(to: manifestURL)

        let store = ScarecrowMacRecordingMetadataStore(recordingsDirectory: root)
        try store.update(sessionID: sessionID, displayTitle: "  Weekly review  ", details: " Decisions ")
        let row = try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: root).load().first)

        XCTAssertEqual(row.id, sessionID)
        XCTAssertEqual(row.canonicalDirectoryName, sessionID)
        XCTAssertEqual(row.name, "Weekly review")
        XCTAssertEqual(row.details, "Decisions")
        XCTAssertEqual(row.location, .mac)
        XCTAssertNil(row.transferBadge)
        XCTAssertEqual(row.enabledActions, Set(ScarecrowMacRecordingRow.Action.allCases))
        XCTAssertTrue(FileManager.default.fileExists(atPath: session.path))
        XCTAssertEqual(try Data(contentsOf: manifestURL), manifest)
        XCTAssertTrue(FileManager.default.fileExists(atPath: root.appendingPathComponent(
            ScarecrowMacRecordingMetadataStore.sidecarName).path))
    }

    func testArtifactLoaderNormalizesTranscriptAndBoundsCanonicalReads() async throws {
        let root = try temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let session = root.appendingPathComponent("2026-08-30_18-30-59")
        try FileManager.default.createDirectory(at: session, withIntermediateDirectories: true)
        try Data([1, 2, 3]).write(to: session.appendingPathComponent("audio.wav"))
        let transcript = """
        {"type":"transcript","source":"mic","text":"Hello"}
        {"type":"transcript","source":"sys","text":"Hi back"}
        {"type":"note","text":"Decision captured"}

        """
        try Data(transcript.utf8).write(to: session.appendingPathComponent("transcript.jsonl"))
        try Data("# Summary\n\nReadable".utf8).write(to: session.appendingPathComponent("summary.md"))
        let row = try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: root).load().first)
        let loader = ScarecrowMacArtifactLoader(recordingsDirectory: root)
        let transcriptArtifact = try XCTUnwrap(row.artifacts.first { $0.kind == .transcript })
        let summaryArtifact = try XCTUnwrap(row.artifacts.first { $0.kind == .summary })

        let loadedTranscript = try await loader.load(transcriptArtifact)
        XCTAssertEqual(
            loadedTranscript.text,
            "[MIC] Hello\n\n[SYSTEM] Hi back\n\n[EVENT] Decision captured")
        let loadedSummary = try await loader.load(summaryArtifact)
        XCTAssertEqual(loadedSummary.text, "# Summary\n\nReadable")

        let outside = root.deletingLastPathComponent().appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: outside, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: outside) }
        let outsideURL = outside.appendingPathComponent("summary.md")
        try Data("private".utf8).write(to: outsideURL)
        do {
            _ = try await loader.load(.init(kind: .summary, url: outsideURL))
            XCTFail("expected containment failure")
        } catch let error as ScarecrowMacArtifactLoadError {
            XCTAssertEqual(error, .outsideLibrary)
        }

        let boundedLoader = ScarecrowMacArtifactLoader(recordingsDirectory: root, maximumBytes: 4)
        do {
            _ = try await boundedLoader.load(summaryArtifact)
            XCTFail("expected size failure")
        } catch let error as ScarecrowMacArtifactLoadError {
            XCTAssertEqual(error, .tooLarge(maximumBytes: 4))
        }
    }

    func testRecordingRailExposesOnlyActivelyRenderedElapsedText() {
        let active = ScarecrowRecordingRail(
            isRecording: true,
            elapsed: "00:27",
            accessibilityIdentifier: "active",
            action: {},
            leading: { EmptyView() },
            trailing: { EmptyView() })
        let idle = ScarecrowRecordingRail(
            isRecording: false,
            elapsed: "00:00",
            accessibilityIdentifier: "idle",
            action: {},
            leading: { EmptyView() },
            trailing: { EmptyView() })
        XCTAssertEqual(active.visibleElapsedText, "00:27")
        XCTAssertNil(idle.visibleElapsedText)
    }

    func testArtifactButtonIdentifiersAreRecordingSpecificAndDeterministic() {
        XCTAssertEqual(
            ScarecrowMacContentView.artifactButtonIdentifier(
                sessionID: "2026-08-30_18-30-59", kind: .transcript),
            "scarecrow.recording.2026-08-30_18-30-59.artifact.transcript")
        XCTAssertEqual(
            ScarecrowMacContentView.artifactButtonIdentifier(
                sessionID: "2026-08-30_18-30-59", kind: .summary),
            "scarecrow.recording.2026-08-30_18-30-59.artifact.summary")
        XCTAssertNotEqual(
            ScarecrowMacContentView.artifactButtonIdentifier(
                sessionID: "2026-08-30_18-30-59", kind: .summary),
            ScarecrowMacContentView.artifactButtonIdentifier(
                sessionID: "2026-08-30_18-31-00", kind: .summary))
        XCTAssertEqual(
            ScarecrowMacContentView.artifactButtonAccessibilityLabel(
                sessionID: "2026-08-30_18-30-59", kind: .transcript),
            "Open transcript for 2026-08-30_18-30-59")
        XCTAssertEqual(
            ScarecrowMacContentView.artifactButtonAccessibilityLabel(
                sessionID: "2026-08-30_18-30-59", kind: .summary),
            "Open summary for 2026-08-30_18-30-59")
    }

    func testArtifactViewerDismissControlHasFixedFooterAutomationContract() {
        XCTAssertEqual(
            ScarecrowMacContentView.artifactViewerFooterIdentifier,
            "scarecrow.artifact-viewer.footer")
        XCTAssertEqual(
            ScarecrowMacContentView.artifactViewerDismissIdentifier,
            "scarecrow.artifact-viewer.footer.done")
    }

    func testSummaryMarkdownParserSupportsGeneratedSummaryBlocksAndInlineMarkup() throws {
        let fence = "\u{60}\u{60}\u{60}"
        let markdown = """
        # Review

        A **bold** paragraph with \u{60}inline code\u{60} and a [link](https://example.com).

        - First item
        * Second item

        1. Ordered one
        2. Ordered two

        \(fence)swift
        let answer = 42
        \(fence)
        """
        XCTAssertEqual(
            ScarecrowSummaryMarkdown.blocks(from: markdown),
            [
                .heading(level: 1, text: "Review"),
                .paragraph(
                    "A **bold** paragraph with \u{60}inline code\u{60} and a [link](https://example.com)."),
                .unorderedList(["First item", "Second item"]),
                .orderedList(["Ordered one", "Ordered two"]),
                .code(language: "swift", text: "let answer = 42"),
            ])
        let inline = try XCTUnwrap(ScarecrowSummaryMarkdown.inlineAttributedString(
            "**Bold** with \u{60}code\u{60} and a [link](https://example.com)"))
        XCTAssertEqual(String(inline.characters), "Bold with code and a link")
    }

    func testSummaryMarkdownParserFallsBackToSelectablePlainTextOnFailure() {
        let malformed = "Before\n\n\u{60}\u{60}\u{60}swift\nlet unfinished = true"
        XCTAssertEqual(
            ScarecrowSummaryMarkdown.blocks(from: malformed),
            [.plain(malformed)])
    }

    func testRecordingResolverSeparatesLocationTransferAndActionGuards() {
        let received = ScarecrowMacRecordingResolver.resolve(
            hasValidatedMacAsset: true,
            hasVerifiedIPhoneAsset: false,
            isComplete: true,
            isQuarantined: false,
            transferBadge: .received)
        XCTAssertEqual(received.location, .mac)
        XCTAssertEqual(received.transferBadge, .received)
        XCTAssertEqual(received.enabledActions, Set(ScarecrowMacRecordingRow.Action.allCases))

        let both = ScarecrowMacRecordingResolver.resolve(
            hasValidatedMacAsset: true,
            hasVerifiedIPhoneAsset: true,
            isComplete: true,
            isQuarantined: false,
            transferBadge: .received)
        XCTAssertEqual(both.location, .both)

        for guarded in [
            ScarecrowMacRecordingResolver.resolve(
                hasValidatedMacAsset: false, hasVerifiedIPhoneAsset: false,
                isComplete: true, isQuarantined: false, transferBadge: nil),
            ScarecrowMacRecordingResolver.resolve(
                hasValidatedMacAsset: true, hasVerifiedIPhoneAsset: false,
                isComplete: false, isQuarantined: false, transferBadge: nil),
            ScarecrowMacRecordingResolver.resolve(
                hasValidatedMacAsset: true, hasVerifiedIPhoneAsset: false,
                isComplete: true, isQuarantined: true, transferBadge: nil),
        ] {
            XCTAssertTrue(guarded.enabledActions.isEmpty)
        }
    }

    func testLibrarySummaryAggregatesKnownPositiveBytesDeterministically() {
        let directory = URL(fileURLWithPath: "/tmp/recordings/../recordings")
        func row(id: String, bytes: Int64?) -> ScarecrowMacRecordingRow {
            ScarecrowMacRecordingRow(
                id: id,
                canonicalDirectoryName: id,
                recordedAt: Date(timeIntervalSince1970: 1),
                source: .local,
                byteCount: bytes,
                location: .mac,
                transferBadge: nil,
                enabledActions: [],
                audioURL: directory.appendingPathComponent("\(id).wav"))
        }
        let summary = ScarecrowMacLibrarySummary(
            rows: [row(id: "one", bytes: 10), row(id: "two", bytes: nil), row(id: "three", bytes: -5), row(id: "four", bytes: 32)],
            recordingsDirectory: directory)
        XCTAssertEqual(summary.recordingCount, 4)
        XCTAssertEqual(summary.totalLocalBytes, 42)
        XCTAssertEqual(summary.unknownSizeCount, 2)
        XCTAssertEqual(summary.recordingsDirectory.path, "/tmp/recordings")
    }

    func testNearbyRefreshRestoresExplicitUnpairedStateAndStatus() {
        let keychain = ScarecrowNearbyKeychain(service: "com.zerodelta.scarecrow.tests.\(UUID().uuidString)")
        let model = ScarecrowMacNearbyViewModel(keychain: keychain)
        model.refresh()
        XCTAssertEqual(model.state, .notPaired)
        XCTAssertEqual(model.status, "No iPhone paired.")
        XCTAssertNil(model.peerInstallID)
        XCTAssertNil(model.peerDisplayName)
    }

    func testNearbyRefreshExposesStoredPeerNameWithoutReplacingIdentity() throws {
        let suiteName = "scarecrow-mac-pair-\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suiteName))
        defer { defaults.removePersistentDomain(forName: suiteName) }
        let keychain = ScarecrowNearbyKeychain(
            service: "com.zerodelta.scarecrow.tests.\(UUID().uuidString)",
            defaults: defaults,
            useVolatileStore: true)
        let identity = ScarecrowInstallIdentity.make()
        let pair = try ScarecrowNearbyPairRecord.make(
            peerInstallID: identity.installID,
            peerDisplayName: "Dave’s iPhone",
            peerPublicIdentity: identity.publicKeyRaw)
        try keychain.savePair(pair)
        defer { try? keychain.removePair(pair.pairID) }
        XCTAssertEqual(try keychain.selectedPair(), pair)
        let model = ScarecrowMacNearbyViewModel(keychain: keychain)
        XCTAssertEqual(model.peerDisplayName, "Dave’s iPhone")
        XCTAssertEqual(model.peerInstallID, identity.installID)
    }

    func testLibraryLocationResolutionPrioritizesEnvironmentAndPersistsStandardLocalPath() throws {
        let home = URL(fileURLWithPath: "/Users/tester")
        XCTAssertEqual(
            ScarecrowMacLibraryLocation.resolve(
                environment: ["SCARECROW_DEFAULT_RECORDINGS_DIR": "/tmp/env/../override"],
                savedPath: "/tmp/saved",
                homeDirectory: home).path,
            "/tmp/override")
        XCTAssertEqual(
            ScarecrowMacLibraryLocation.resolve(environment: [:], savedPath: "/tmp/saved/../library", homeDirectory: home).path,
            "/tmp/library")
        XCTAssertEqual(
            ScarecrowMacLibraryLocation.resolve(environment: [:], savedPath: nil, homeDirectory: home).path,
            "/Users/tester/recordings")
        XCTAssertTrue(ScarecrowMacLibraryLocation.hasEnvironmentOverride(
            environment: ["SCARECROW_DEFAULT_RECORDINGS_DIR": "/tmp/override"]))
        XCTAssertFalse(ScarecrowMacLibraryLocation.hasEnvironmentOverride(environment: [:]))

        let root = try temporaryDirectory()
        let suiteName = "scarecrow.tests.library-location.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suiteName))
        defer {
            defaults.removePersistentDomain(forName: suiteName)
            try? FileManager.default.removeItem(at: root)
        }
        let persisted = try ScarecrowMacLibraryLocation.validateAndPersist(
            root.appendingPathComponent("nested/../library"), defaults: defaults)
        XCTAssertEqual(persisted.path, root.appendingPathComponent("library").path)
        XCTAssertEqual(defaults.string(forKey: ScarecrowMacLibraryLocation.userDefaultsKey), persisted.path)
    }

    func testFolderChangeIsDisabledWhileRecorderHasActiveWorkAndReconnectsWhenIdle() async {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        for state in [ScarecrowBridgeRuntimeState.recording, .paused, .processing] {
            bridge.emit(.init(name: "status", state: state, text: nil, source: nil, micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
            XCTAssertFalse(model.canChangeRecordingsDirectory)
        }
        bridge.emit(.init(name: "status", state: .idle, text: nil, source: nil, micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
        XCTAssertTrue(model.canChangeRecordingsDirectory)
        let directory = URL(fileURLWithPath: "/tmp/recordings/../new-library")
        await model.reconfigure(recordingsDirectory: directory)
        XCTAssertEqual(bridge.reconfiguredDirectories, ["/tmp/new-library"])
    }

    func testCatalogAndNearbyModelsReconfigureTheirRecordingRoot() {
        let first = URL(fileURLWithPath: "/tmp/recordings")
        let selected = URL(fileURLWithPath: "/tmp/recordings/../new-library")
        let catalog = ScarecrowMacRecordingsViewModel(recordingsDirectory: first)
        catalog.reconfigure(recordingsDirectory: selected)
        XCTAssertEqual(catalog.recordingsDirectory.path, "/tmp/new-library")

        let keychain = ScarecrowNearbyKeychain(service: "com.zerodelta.scarecrow.tests.\(UUID().uuidString)")
        let nearby = ScarecrowMacNearbyViewModel(keychain: keychain, recordingsDirectory: first)
        nearby.reconfigure(recordingsDirectory: selected)
        XCTAssertEqual(nearby.recordingsDirectory.path, "/tmp/new-library")

        nearby.receiveReceiverStatus("Receiving direct recording")
        XCTAssertTrue(nearby.isTransferActive)
        XCTAssertFalse(nearby.reconfigure(recordingsDirectory: first))
        XCTAssertEqual(nearby.recordingsDirectory.path, "/tmp/new-library")
        nearby.receiveReceiverStatus("Direct recording committed")
        XCTAssertFalse(nearby.isTransferActive)
        XCTAssertTrue(nearby.reconfigure(recordingsDirectory: first))
        XCTAssertEqual(nearby.recordingsDirectory.path, "/tmp/recordings")
    }

    func testCatalogRejectsSameSizeTamperingOfImportedAudio() async throws {
        let root = try temporaryDirectory()
        defer { try? FileManager.default.removeItem(at: root) }
        let audio = Data("original-audio".utf8)
        let digest = SHA256.hash(data: audio).map { String(format: "%02x", $0) }.joined()
        let made = try SessionManifestDocument.make(
            sessionID: "10000000-0000-4000-8000-0000000000aa",
            chunkSHA256: digest,
            chunkBytes: Int64(audio.count),
            createdAt: Date(timeIntervalSince1970: 1_777_000_400))
        let committed = try await ScarecrowMacCanonicalCommitter(recordingsDirectory: root).commit(
            .init(
                document: made.document,
                manifestDigest: made.manifestDigest,
                audioData: audio,
                eventsData: nil),
            onProgress: { _ in })
        let directory = try XCTUnwrap(committed.receiptURL?.deletingLastPathComponent())
        let audioURL = directory.appendingPathComponent("audio.wav")

        XCTAssertEqual(try ScarecrowMacRecordingCatalog(recordingsDirectory: root).load().count, 1)
        try Data("tampered-audio".utf8).write(to: audioURL, options: .atomic)
        XCTAssertEqual(try Data(contentsOf: audioURL).count, audio.count)
        XCTAssertTrue(try ScarecrowMacRecordingCatalog(recordingsDirectory: root).load().isEmpty)
    }

    func testShareExporterSanitizesCopyAndRejectsOutsideOrGuardedAssets() throws {
        let root = try temporaryDirectory()
        let exports = try temporaryDirectory()
        defer {
            try? FileManager.default.removeItem(at: root)
            try? FileManager.default.removeItem(at: exports)
        }
        let session = root.appendingPathComponent("2026-08-29_11-30-00", isDirectory: true)
        try FileManager.default.createDirectory(at: session, withIntermediateDirectories: true)
        let audio = session.appendingPathComponent("audio.wav")
        let bytes = Data([9, 8, 7, 6])
        try bytes.write(to: audio)
        let row = ScarecrowMacRecordingRow(
            id: "2026-08-29_11-30-00",
            canonicalDirectoryName: "2026-08-29_11-30-00",
            displayTitle: "../Quarterly / Review",
            recordedAt: Date(timeIntervalSince1970: 1),
            source: .local,
            byteCount: Int64(bytes.count),
            location: .mac,
            transferBadge: nil,
            enabledActions: Set(ScarecrowMacRecordingRow.Action.allCases),
            audioURL: audio)
        let exporter = ScarecrowMacShareExporter(recordingsDirectory: root, exportDirectory: exports)
        let exported = try exporter.export(row)
        XCTAssertEqual(try Data(contentsOf: exported), bytes)
        XCTAssertFalse(exported.lastPathComponent.contains(".."))
        XCTAssertEqual(try Data(contentsOf: audio), bytes)

        let guarded = ScarecrowMacRecordingRow(
            id: row.id,
            canonicalDirectoryName: row.canonicalDirectoryName,
            recordedAt: row.recordedAt,
            source: row.source,
            byteCount: row.byteCount,
            location: row.location,
            transferBadge: row.transferBadge,
            enabledActions: [],
            audioURL: row.audioURL)
        XCTAssertThrowsError(try exporter.export(guarded))

        let outside = root.deletingLastPathComponent().appendingPathComponent("outside-\(UUID().uuidString).wav")
        try bytes.write(to: outside)
        defer { try? FileManager.default.removeItem(at: outside) }
        let escaped = ScarecrowMacRecordingRow(
            id: row.id,
            canonicalDirectoryName: row.canonicalDirectoryName,
            recordedAt: row.recordedAt,
            source: row.source,
            byteCount: row.byteCount,
            location: row.location,
            transferBadge: row.transferBadge,
            enabledActions: [.shareAudio],
            audioURL: outside)
        XCTAssertThrowsError(try exporter.export(escaped))
    }
}

@MainActor
private final class FakeBridge: ScarecrowBridgeServing {
    struct SentCommand { let name: String; let payload: [String: String] }
    struct SentDecision { let request: ScarecrowBridgeDecisionRequest; let value: String; let accepted: Bool; let note: String? }
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var commands: [SentCommand] = []
    /// Everything except the read-only annotation snapshot request, which the
    /// model now issues on its own whenever it attaches to a live session.
    /// Tests that count or index the owner's ACTIONS want this one.
    var actionCommands: [SentCommand] { commands.filter { $0.name != "annotations" } }
    var decisions: [SentDecision] = []
    var connectionCalls: [String] = []
    var reconfiguredDirectories: [String] = []
    var commandError: Error?
    var commandErrors: [String: Error] = [:]
    var beforeCommandReturns: ((String) -> Void)?
    var delaysCommands = false
    var delaysDecisions = false
    var rejectsOverlappingCommands = false
    var holdReadCommands = false
    var busyInputResponsesRemaining = 0
    private var inFlightCommand: String?
    private var commandContinuation: CheckedContinuation<Void, Never>?
    private var decisionContinuation: CheckedContinuation<Void, Never>?

    func connect() async { connectionCalls.append("connect") }
    func disconnect() { connectionCalls.append("disconnect") }
    func reconfigure(recordingsDirectory: URL) async {
        reconfiguredDirectories.append(recordingsDirectory.standardizedFileURL.path)
    }
    func send(command: String, payload: [String: String]) async throws {
        commands.append(.init(name: command, payload: payload))
        var ownsAdmission = false
        defer {
            if ownsAdmission { inFlightCommand = nil }
        }
        if rejectsOverlappingCommands {
            if let inFlightCommand {
                emit(.init(
                    name: "warning", state: .recording, text: "command operation is active",
                    source: nil, micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
                throw ScarecrowBridgeClientError.commandFailed("command operation is active")
            }
            inFlightCommand = command
            ownsAdmission = true
        }
        if delaysCommands {
            await withCheckedContinuation { continuation in
                commandContinuation = continuation
            }
        }
        if holdReadCommands && (command == "annotations" || command == "input_devices") {
            try await Task.sleep(for: .milliseconds(30))
        }
        if command == "input_devices", busyInputResponsesRemaining > 0 {
            busyInputResponsesRemaining -= 1
            emit(.init(
                name: "warning", state: .idle, text: "command operation is active",
                source: nil, micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
            throw ScarecrowBridgeClientError.commandFailed("command operation is active")
        }
        beforeCommandReturns?(command)
        if let error = commandErrors[command] { throw error }
        if let commandError { throw commandError }
    }
    func resumeCommand() {
        let continuation = commandContinuation
        commandContinuation = nil
        continuation?.resume()
    }
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {
        decisions.append(.init(request: request, value: value, accepted: accepted, note: note))
        if delaysDecisions {
            await withCheckedContinuation { continuation in
                decisionContinuation = continuation
            }
        }
    }
    func resumeDecision() {
        let continuation = decisionContinuation
        decisionContinuation = nil
        continuation?.resume()
    }
    func emit(_ event: ScarecrowBridgeEvent) { onEvent?(event) }
    func emitConnection(_ state: ScarecrowBridgeConnectionState) { onConnectionState?(state) }
}

@MainActor
private final class FakeMicrophonePermission: ScarecrowMacMicrophonePermissionProviding {
    private(set) var recordingPermission: ScarecrowMacMicrophonePermissionState
    let requestedState: ScarecrowMacMicrophonePermissionState
    private(set) var requestCount = 0

    init(granted: Bool) {
        recordingPermission = granted ? .allowed : .denied
        requestedState = recordingPermission
    }

    init(
        state: ScarecrowMacMicrophonePermissionState,
        requestedState: ScarecrowMacMicrophonePermissionState
    ) {
        recordingPermission = state
        self.requestedState = requestedState
    }

    func requestRecordingPermission() async -> Bool {
        requestCount += 1
        recordingPermission = requestedState
        return requestedState == .allowed
    }
}

private final class FakeDatabase: ScarecrowCloudDatabase, @unchecked Sendable {
    var records: [String: CKRecord]
    var requestedNames: [String] = []
    let cloudError: ScarecrowCloudError?
    let mutateChunk: ((CKRecord) -> Void)?

    init(records: [String: CKRecord], cloudError: ScarecrowCloudError? = nil, mutateChunk: ((CKRecord) -> Void)? = nil) {
        self.records = records; self.cloudError = cloudError; self.mutateChunk = mutateChunk
    }

    func save(_ record: CKRecord) async throws -> CKRecord { record }

    func record(for recordID: CKRecord.ID) async throws -> CKRecord {
        requestedNames.append(recordID.recordName)
        if let cloudError { throw cloudError }
        guard let record = records[recordID.recordName] else { throw ScarecrowCloudError.recordNotFound(recordID.recordName) }
        if record.recordType == ScarecrowRecordType.sessionChunk.rawValue { mutateChunk?(record) }
        return record
    }
}

private final class FakeSpeech: ScarecrowSpeechStack, @unchecked Sendable {
    let result: String
    let error: ScarecrowMacError?
    let delay: TimeInterval

    init(result: String = "", error: ScarecrowMacError? = nil, delay: TimeInterval = 0) { self.result = result; self.error = error; self.delay = delay }

    func transcribe(wavURL: URL, timeout: TimeInterval) async throws -> String {
        if delay > 0 { try await Task.sleep(for: .seconds(delay)) }
        if let error { throw error }
        return result
    }
}

private struct Fixture {
    let sessionID = "mac-fixture-01"
    let audioURL: URL
    let manifestURL: URL
    let digest: String
    let manifestDigest: String
    let manifestName: String
    let chunkName: String
    let records: [String: CKRecord]

    init(audio: Data? = nil) throws {
        let directory = try temporaryDirectory()
        let audioData = audio ?? Self.wav(samples: Array(repeating: 9000, count: 1600))
        audioURL = directory.appendingPathComponent("audio.wav")
        manifestURL = directory.appendingPathComponent("manifest.json")
        try audioData.write(to: audioURL)
        digest = SHA256.hash(data: audioData).map { String(format: "%02x", $0) }.joined()
        let made = try SessionManifestDocument.make(sessionID: sessionID, chunkSHA256: digest, chunkBytes: Int64(audioData.count), createdAt: Date(timeIntervalSince1970: 0))
        manifestDigest = made.manifestDigest
        manifestName = ScarecrowRecordNames.manifest(sessionID: sessionID)
        chunkName = made.document.chunkRecordName
        try made.document.canonicalData().write(to: manifestURL)
        let manifest = try SessionManifestRecord(sessionID: sessionID, manifestDigest: manifestDigest, manifest: CKAsset(fileURL: manifestURL), totalBytes: Int64(audioData.count)).record()
        let chunk = try SessionChunkRecord(sessionID: sessionID, sha256: digest, manifestDigest: manifestDigest, bytes: CKAsset(fileURL: audioURL)).record()
        records = [manifestName: manifest, chunkName: chunk]
    }

    func coordinator(database: any ScarecrowCloudDatabase, speech: any ScarecrowSpeechStack, staging: URL? = nil, speechTimeout: TimeInterval = 2) -> ScarecrowMacCoordinator {
        ScarecrowMacCoordinator(database: database, stagingDirectory: staging ?? audioURL.deletingLastPathComponent().appendingPathComponent("stage"), speechStack: speech, speechTimeout: speechTimeout)
    }

    static func wav(samples: [Int16]) -> Data {
        var data = Data("RIFF".utf8)
        let byteCount = 36 + samples.count * 2
        appendUInt32(&data, UInt32(byteCount)); data.append(contentsOf: Data("WAVEfmt ".utf8)); appendUInt32(&data, 16); appendUInt16(&data, 1); appendUInt16(&data, 1); appendUInt32(&data, 16_000); appendUInt32(&data, 32_000); appendUInt16(&data, 2); appendUInt16(&data, 16); data.append(contentsOf: Data("data".utf8)); appendUInt32(&data, UInt32(samples.count * 2))
        for sample in samples { appendUInt16(&data, UInt16(bitPattern: sample)) }
        return data
    }

    private static func appendUInt16(_ data: inout Data, _ value: UInt16) { data.append(UInt8(value & 255)); data.append(UInt8(value >> 8)) }
    private static func appendUInt32(_ data: inout Data, _ value: UInt32) { appendUInt16(&data, UInt16(value & 65535)); appendUInt16(&data, UInt16(value >> 16)) }
}

private func temporaryDirectory() throws -> URL {
    let url = FileManager.default.temporaryDirectory.appendingPathComponent("scarecrow-mac-\(UUID().uuidString)")
    try FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
    return url
}

private extension String {
    func repeated(_ count: Int) -> String { String(repeating: self, count: count) }
}

final class ScarecrowCaptureSidebarCollapseTests: XCTestCase {
    func testSidebarStaysVisibleWhenPaneClosed() {
        XCTAssertTrue(
            ScarecrowMacContentView.showsSidebar(
                expanded: true, annotationPaneOpen: false, captureContentWidth: 720))
    }

    func testSidebarStaysVisibleWhenWideEnoughWithPaneOpen() {
        XCTAssertTrue(
            ScarecrowMacContentView.showsSidebar(
                expanded: true, annotationPaneOpen: true, captureContentWidth: 1000))
    }

    func testSidebarAutoCollapsesWhenPaneOpenAndNarrow() {
        XCTAssertFalse(
            ScarecrowMacContentView.showsSidebar(
                expanded: true, annotationPaneOpen: true, captureContentWidth: 720))
    }

    func testAutoCollapseDoesNotOverrideAnAlreadyCollapsedPreference() {
        XCTAssertFalse(
            ScarecrowMacContentView.showsSidebar(
                expanded: false, annotationPaneOpen: true, captureContentWidth: 1000))
    }

    func testThresholdIsExclusiveAtTheBoundary() {
        XCTAssertTrue(
            ScarecrowMacContentView.showsSidebar(
                expanded: true, annotationPaneOpen: true,
                captureContentWidth: ScarecrowMacContentView.annotationPaneCollapseThreshold))
        XCTAssertFalse(
            ScarecrowMacContentView.showsSidebar(
                expanded: true, annotationPaneOpen: true,
                captureContentWidth: ScarecrowMacContentView.annotationPaneCollapseThreshold - 1))
    }
}
