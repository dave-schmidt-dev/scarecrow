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

        bridge.emit(.init(
            name: "state", state: .recording, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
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
        let permission = FakeMicrophonePermission(state: .notRequested, requestedState: .denied)
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge, microphonePermission: permission)
        bridge.emitConnection(.connected)

        model.start()
        bridge.emit(.init(
            name: "capabilities", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            capabilities: ["input_devices"]))
        await waitForPermission(on: permission)
        await waitForCommandCount(1, on: bridge)

        XCTAssertEqual(permission.requestCount, 1)
        XCTAssertFalse(bridge.commands.contains { $0.name == "start" })
        XCTAssertEqual(bridge.actionCommands.map(\.name), ["input_devices"])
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
            name: "state", state: .recording, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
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

    func testStartWaitsForIdleInputInventoryWithoutBusyCollision() async {
        let bridge = FakeBridge()
        bridge.rejectsOverlappingCommands = true
        bridge.holdReadCommands = true
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: FakeMicrophonePermission(granted: true))
        bridge.emitConnection(.connected)
        bridge.beforeCommandReturns = { command in
            switch command {
            case "input_devices":
                bridge.emit(.init(
                    name: "input_devices", state: .idle, text: nil, source: nil,
                    micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
                    inputDevices: [.init(id: 7, name: "USB Mic")], activeInputID: 7,
                    success: true, responseCommand: "input_devices"))
            case "start":
                bridge.emit(.init(
                    name: "state", state: .recording, text: nil, source: nil,
                    micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
            case "annotations":
                bridge.emit(.init(
                    name: "annotation_snapshot", state: .recording, text: nil, source: nil,
                    micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
                    success: true, annotations: [], annotationRevision: 1,
                    responseCommand: "annotations"))
            default:
                break
            }
        }

        bridge.emit(.init(
            name: "capabilities", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            capabilities: ["input_devices"]))
        await waitForCommandCount(1, on: bridge)
        XCTAssertEqual(bridge.actionCommands.map(\.name), ["input_devices"])

        model.start()
        XCTAssertTrue(model.isStarting, "Start must become visibly pending before the inventory read returns")
        await Task.yield()
        XCTAssertTrue(model.isStarting, "The held inventory read must not clear Start pending state")
        XCTAssertEqual(bridge.actionCommands.map(\.name), ["input_devices"])

        try? await Task.sleep(for: .milliseconds(80))
        await waitForStart(on: bridge)
        await waitForAnnotationRequest(on: bridge)
        XCTAssertEqual(bridge.actionCommands.prefix(2).map(\.name), ["input_devices", "start"])
        XCTAssertEqual(model.runtimeState, .recording)
        XCTAssertTrue(bridge.commands.contains { $0.name == "annotations" })
        XCTAssertNil(model.errorMessage)
        XCTAssertFalse(model.status.contains("operation is active"))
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
        bridge.commandErrors["start"] = ScarecrowBridgeClientError.responseTimeout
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
        bridge.commandErrors["start"] = ScarecrowBridgeClientError.responseTimeout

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
    func modelWithLiveSession(_ bridge: FakeBridge) -> ScarecrowLocalRecorderViewModel {
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: FakeMicrophonePermission(granted: true))
        bridge.emitConnection(.connected)
        bridge.emit(.init(
            name: "input_devices", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            inputDevices: [.init(id: 3, name: "Built-in")]))
        // The recorder's STATE event precedes the first meter; a meter carries no state.
        bridge.emit(.init(
            name: "state", state: .recording, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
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

    func snapshotEvent(
        revision: Int, session: String, _ items: [ScarecrowBridgeAnnotation]
    ) -> ScarecrowBridgeEvent {
        .init(
            name: "annotation_snapshot", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            annotations: items, annotationRevision: revision,
            annotationSessionID: session)
    }

    static let noteA = ScarecrowBridgeAnnotation(
        id: "3F2504E0-4F89-11D3-9A0C-0305E82C3301", command: "note",
        text: "durable one", elapsed: 12, source: "mac")
    static let noteB = ScarecrowBridgeAnnotation(
        id: "3F2504E0-4F89-11D3-9A0C-0305E82C3302", command: "speaker",
        text: "mic:Dave", elapsed: 30, source: "mac")

    func stateEvent(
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

    func parseDiagnosticField(_ message: String, key: String) -> Int? {
        let components = message.split(separator: " ")
        for comp in components {
            let prefix = key + "="
            if comp.hasPrefix(prefix) {
                let val = comp.dropFirst(prefix.count)
                return Int(val)
            }
        }
        return nil
    }

    func waitForStart(on bridge: FakeBridge) async {
        for _ in 0..<100 {
            if bridge.commands.contains(where: { $0.name == "start" }) { return }
            await Task.yield()
        }
    }

    func waitForCommandCount(_ count: Int, on bridge: FakeBridge) async {
        for _ in 0..<100 {
            if bridge.actionCommands.count >= count { return }
            await Task.yield()
        }
    }

    func waitForAnnotationRequest(on bridge: FakeBridge) async {
        for _ in 0..<100 {
            if bridge.commands.contains(where: { $0.name == "annotations" }) { return }
            await Task.yield()
        }
    }

    func waitForDecisionCount(_ count: Int, on bridge: FakeBridge) async {
        for _ in 0..<100 {
            if bridge.decisions.count >= count { return }
            await Task.yield()
        }
    }

    func waitForAnnotationMutationToFinish(
        on model: ScarecrowLocalRecorderViewModel
    ) async {
        for _ in 0..<100 {
            if !model.isAnnotationMutationInFlight { return }
            await Task.yield()
        }
    }

    func waitForPermission(on permission: FakeMicrophonePermission) async {
        for _ in 0..<100 {
            if permission.requestCount == 1 { return }
            await Task.yield()
        }
    }

}
