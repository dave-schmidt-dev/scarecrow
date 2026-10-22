import XCTest
@testable import ScarecrowMac

@MainActor
final class CaptureFakePermission: ScarecrowMacMicrophonePermissionProviding {
    var recordingPermission: ScarecrowMacMicrophonePermissionState = .allowed
    func requestRecordingPermission() async -> Bool { true }
}

/// Every send is acknowledged explicitly; barriers observe dispatch, never elapsed time.
@MainActor
final class CaptureFakeBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    struct Call {
        let name: String
        let payload: [String: String]
        let continuation: CheckedContinuation<Void, Error>
    }
    var calls: [Call] = []
    var barriers: [(Int, XCTestExpectation)] = []
    var completedCalls: Set<Int> = []
    var completionBarriers: [(Int, XCTestExpectation)] = []
    private var finishedCalls: Set<Int> = []
    private(set) var aborted = false
    func connect() async {}
    func disconnect() { onConnectionState?(.disconnected) }
    func reconfigure(recordingsDirectory: URL) async {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {}
    func send(command: String, payload: [String: String]) async throws {
        guard !aborted else { throw CancellationError() }
        let index = calls.count
        defer {
            completedCalls.insert(index)
            let ready = completionBarriers.filter { $0.0 == index }
            completionBarriers.removeAll { $0.0 == index }
            for (_, barrier) in ready { barrier.fulfill() }
        }
        try await withCheckedThrowingContinuation { continuation in
            calls.append(.init(name: command, payload: payload, continuation: continuation))
            let ready = barriers.filter { calls.count > $0.0 }
            barriers.removeAll { calls.count > $0.0 }
            for (_, barrier) in ready { barrier.fulfill() }
        }
    }
    @discardableResult
    func dispatched(_ index: Int, file: StaticString = #filePath, line: UInt = #line) async -> Bool {
        let observed = await waitForEvent(index, completed: false)
        XCTAssertTrue(observed, "Timed out waiting for dispatch \(index)", file: file, line: line)
        return observed
    }
    @discardableResult
    func completed(_ index: Int, file: StaticString = #filePath, line: UInt = #line) async -> Bool {
        let observed = await waitForEvent(index, completed: true)
        XCTAssertTrue(observed, "Timed out waiting for completion \(index)", file: file, line: line)
        return observed
    }
    /// Event-driven deadlines remove their expectation and cancel pending sends
    /// on timeout, so a failed observation cannot strand a model task.
    func waitForEvent(_ index: Int, completed: Bool, timeout: TimeInterval = 2) async -> Bool {
        if completed ? completedCalls.contains(index) : calls.count > index { return true }
        guard !aborted else { return false }
        let expectation = XCTestExpectation(description: "\(completed ? "completion" : "dispatch") \(index)")
        if completed { completionBarriers.append((index, expectation)) }
        else { barriers.append((index, expectation)) }
        let result = await XCTWaiter.fulfillment(of: [expectation], timeout: timeout)
        barriers.removeAll { $0.1 === expectation }
        completionBarriers.removeAll { $0.1 === expectation }
        guard result == .completed else {
            aborted = true
            for pending in calls.indices where !finishedCalls.contains(pending) {
                finish(pending, error: CancellationError())
            }
            return false
        }
        return completed ? completedCalls.contains(index) : calls.count > index
    }
    func finish(_ index: Int, error: Error? = nil) {
        // A timed-out observation already failed the test. Do not index a missing
        // request or resume a continuation twice while its caller unwinds.
        guard calls.indices.contains(index), finishedCalls.insert(index).inserted else { return }
        if let error { calls[index].continuation.resume(throwing: error) }
        else { calls[index].continuation.resume() }
    }
    static func model(_ bridge: CaptureFakeBridge) -> ScarecrowLocalRecorderViewModel {
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge, microphonePermission: CaptureFakePermission())
        model.connectionState = .connected
        model.runtimeState = .recording
        model.capabilities = ["capture_snapshot", "capture_preferences_update", "mute", "gain", "input_devices", "switch_input"]
        model.inputDevices = [.init(id: 7, name: "Synthetic microphone"), .init(id: 8, name: "Synthetic alternate")]
        model.hasLoadedInputDevices = true
        return model
    }
    static func snapshot(revision: Int = 0, generation: Int? = 41, gain: String = "normal",
                         applied: Double? = 1, device: Int = 7, inventoryRevision: Int = 1,
                         routingMode: String = "all", emptyInventory: Bool = false,
                         micMuted: Bool = false) throws -> ScarecrowCaptureSnapshot {
        let payload: [String: Any] = [
            "preferences": ["schema_version": 1, "revision": revision, "routing_mode": routingMode,
                            "include_bundle_ids": ["test.synthetic.absent"], "exclude_bundle_ids": [],
                            "mic_gain": gain, "sys_gain": "normal"],
            "inventory": ["availability": "available", "revision": inventoryRevision, "generation": 1,
                          "apps": emptyInventory ? [] : [
                              ["bundle_id": "com.zerodelta.scarecrow.mac", "selectable": false],
                              ["bundle_id": "test.synthetic.music", "running": true, "output_active": true, "selectable": true]]],
            "capture_generation": generation as Any? ?? NSNull(), "active_device_id": device,
            "gain": ["mic": ["state": "applied", "applied": applied as Any? ?? NSNull()]],
            "mute": ["mic": ["applied": micMuted], "sys": ["applied": false]],
            "routing": ["state": "unsupported", "applied": NSNull(), "timing": ["availability": "unavailable"]],
        ]
        return try JSONDecoder().decode(ScarecrowCaptureSnapshot.self, from: JSONSerialization.data(withJSONObject: payload))
    }
    func reply(_ snapshot: ScarecrowCaptureSnapshot?, command: String, id: String = UUID().uuidString,
               ok: Bool = true, state: ScarecrowBridgeRuntimeState = .recording) {
        onEvent?(.init(name: "command_response", state: state, text: nil, source: nil,
                       micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
                       activeInputID: snapshot?.activeDeviceID, success: ok, requestID: id,
                       responseCommand: command, captureSnapshot: snapshot))
    }
    func hydrate(_ model: ScarecrowLocalRecorderViewModel) async throws {
        model.requestCaptureSnapshot()
        guard await dispatched(0) else { throw CancellationError() }
        reply(try Self.snapshot(), command: "capture_snapshot")
        finish(0)
        await model.automaticMetadataRefreshTask?.value
    }
}

@MainActor
final class ScarecrowCaptureBusyTests: XCTestCase {
    func testAwaiterPreservesTypedCodeAndRejectsDuplicateReply() async throws {
        let awaiter = ScarecrowBridgeResponseAwaiter()
        let sent = expectation(description: "registered")
        let task = Task {
            try await awaiter.wait(requestID: "inventory", timeout: 2) { sent.fulfill() }
        }
        await fulfillment(of: [sent], timeout: 2)
        let response = ScarecrowBridgeResponse(requestID: "inventory", succeeded: false,
                                               message: "slot occupied", errorCode: "busy")
        XCTAssertTrue(awaiter.resolve(response))
        XCTAssertFalse(awaiter.resolve(response))
        do { try await task.value; XCTFail("busy must throw") }
        catch { XCTAssertEqual(error as? ScarecrowBridgeClientError, .commandFailed("slot occupied", code: "busy")) }
    }

    func testAutomaticInventoryRetriesTypedAndLegacyBusyOnlyOnce() async {
        for error in [ScarecrowBridgeClientError.commandFailed("typed busy", code: "busy"),
                      .commandFailed("command operation is active")] {
            let bridge = CaptureFakeBridge()
            let model = CaptureFakeBridge.model(bridge)
            model.refreshAutomaticMetadata(annotations: false, inputDevices: true)
            let drain = model.automaticMetadataRefreshTask
            guard await bridge.dispatched(0) else { return }
            model.recordCommandFailure(error, command: "input_devices")
            bridge.finish(0, error: error)
            guard await bridge.dispatched(1) else { return }
            XCTAssertEqual(bridge.calls.map(\.name), ["input_devices", "input_devices"])
            bridge.finish(1)
            await drain?.value
            XCTAssertNil(model.errorMessage)
            XCTAssertNil(model.recorderCommandFailure)
        }
    }

    func testLegacyBusyNormalizationHonorsExplicitCodesAndExactCopy() {
        let legacy = ScarecrowBridgeClientError.commandFailed("command operation is active")
        XCTAssertEqual(legacy.recorderErrorCode, .busy)
        XCTAssertTrue(legacy.isRecorderBusy)
        XCTAssertEqual(legacy.transientRecorderNotice(command: "input_devices")?.kind,
                       .transientRecorderBusy(command: "input_devices"))
        for code in ["validation", "future-code", "invalid_state", ""] {
            let explicit = ScarecrowBridgeClientError.commandFailed("command operation is active", code: code)
            XCTAssertFalse(explicit.isRecorderBusy)
            XCTAssertNil(explicit.transientRecorderNotice(command: "input_devices"))
        }
        for message in ["busy", "command operation is active ", "Command operation is active"] {
            let generic = ScarecrowBridgeClientError.commandFailed(message)
            XCTAssertNil(generic.recorderErrorCode)
            XCTAssertNil(generic.transientRecorderNotice(command: "input_devices"))
        }
    }

    func testMissingDispatchDeadlineReturnsWithoutMissingCallIndexOrWaiterLeak() async {
        let bridge = CaptureFakeBridge()
        let started = Date()
        let observed = await bridge.waitForEvent(0, completed: false, timeout: 0.02)
        XCTAssertFalse(observed)
        XCTAssertLessThan(Date().timeIntervalSince(started), 1)
        XCTAssertTrue(bridge.aborted)
        XCTAssertTrue(bridge.barriers.isEmpty)
        XCTAssertTrue(bridge.completionBarriers.isEmpty)
        bridge.finish(0) // Unwinding a failed observation must not index a missing call.
        do {
            try await bridge.send(command: "input_devices", payload: [:])
            XCTFail("An aborted fake must not create another suspended command")
        } catch { XCTAssertTrue(error is CancellationError) }
    }

    func testMissingCompletionDeadlineResumesPendingSendAndRemovesWaiter() async {
        let bridge = CaptureFakeBridge()
        let send = Task { try await bridge.send(command: "input_devices", payload: [:]) }
        guard await bridge.dispatched(0) else { return }
        let started = Date()
        let observed = await bridge.waitForEvent(0, completed: true, timeout: 0.02)
        XCTAssertFalse(observed)
        XCTAssertLessThan(Date().timeIntervalSince(started), 1)
        do { try await send.value; XCTFail("Pending send must be cancelled") }
        catch { XCTAssertTrue(error is CancellationError) }
        XCTAssertTrue(bridge.completedCalls.contains(0))
        XCTAssertTrue(bridge.barriers.isEmpty)
        XCTAssertTrue(bridge.completionBarriers.isEmpty)
        bridge.finish(0) // Cancellation already resumed this continuation.
    }

    func testSameBusyTextWithDifferentCodeDoesNotRetry() async {
        for code in ["validation", "future-code", "invalid_state"] {
            let bridge = CaptureFakeBridge()
            let model = CaptureFakeBridge.model(bridge)
            model.refreshAutomaticMetadata(annotations: false, inputDevices: true)
            let drain = model.automaticMetadataRefreshTask
            guard await bridge.dispatched(0) else { return }
            let error = ScarecrowBridgeClientError.commandFailed("command operation is active", code: code)
            model.recordCommandFailure(error, command: "input_devices")
            bridge.finish(0, error: error)
            await drain?.value
            XCTAssertEqual(bridge.calls.count, 1)
            XCTAssertEqual(model.errorMessage, "command operation is active")
        }
    }

    func testSuccessfulRetryRetainsUnrelatedAndUnknownFailures() async {
        for command: String? in ["pause", nil] {
            let bridge = CaptureFakeBridge()
            let model = CaptureFakeBridge.model(bridge)
            model.refreshAutomaticMetadata(annotations: false, inputDevices: true)
            let drain = model.automaticMetadataRefreshTask
            guard await bridge.dispatched(0) else { return }
            bridge.finish(0, error: ScarecrowBridgeClientError.commandFailed("slot occupied", code: "busy"))
            guard await bridge.dispatched(1) else { return }
            model.recordCommandFailure(ScarecrowBridgeClientError.responseTimeout, command: command)
            bridge.finish(1)
            await drain?.value
            XCTAssertEqual(model.errorMessage, "Recorder response timed out.")
        }
    }

    func testSuccessfulEventClearsOnlyMatchingKnownTransientCommand() {
        let model = CaptureFakeBridge.model(CaptureFakeBridge())
        model.recordCommandFailure(ScarecrowBridgeClientError.responseTimeout, command: "pause")
        for command: String? in ["input_devices", nil] {
            model.apply(event: .init(name: "command_response", state: nil, text: nil, source: nil,
                micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
                success: true, responseCommand: command))
        }
        XCTAssertEqual(model.errorMessage, "Recorder response timed out.")
        model.apply(event: .init(name: "command_response", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            success: true, responseCommand: "pause"))
        XCTAssertNil(model.errorMessage)
        model.recordCommandFailure(ScarecrowBridgeClientError.commandFailed("invalid input", code: "validation"), command: "input_devices")
        model.clearTransientRecorderFailure(command: "input_devices")
        XCTAssertEqual(model.errorMessage, "invalid input")
    }

    func testSuccessfulCommandClearsUncorrelatedBusyWarningButNotValidationWarning() {
        let model = CaptureFakeBridge.model(CaptureFakeBridge())
        model.apply(event: .init(name: "warning", state: nil, text: "command operation is active",
            source: nil, micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            success: nil, responseCommand: nil))
        XCTAssertEqual(model.errorMessage, "command operation is active")

        model.apply(event: .init(name: "command_response", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            success: true, responseCommand: "input_devices"))
        XCTAssertNil(model.errorMessage, "A later successful command proves the generic busy warning has cleared")

        model.apply(event: .init(name: "warning", state: nil, text: "command operation is active",
            source: nil, micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            success: nil, errorCode: "validation", responseCommand: nil))
        model.apply(event: .init(name: "command_response", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            success: true, responseCommand: "input_devices"))
        XCTAssertEqual(model.errorMessage, "command operation is active",
                       "A validation-coded warning must not be cleared as transient busy state")
    }

    func testTranscriptClearsOnlyTheTranscriptionGapWarning() {
        let copy = "Live transcription missed some audio. Recording continues; missed audio is retried after Stop."
        let model = CaptureFakeBridge.model(CaptureFakeBridge())
        model.apply(event: .init(
            name: "warning", state: .recording, text: copy, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            errorCode: ScarecrowRecorderErrorCode.transcriptionGap.rawValue))
        XCTAssertEqual(model.errorMessage, copy)
        XCTAssertEqual(model.recorderCommandFailure?.error.recorderErrorCode, .transcriptionGap)

        model.apply(event: .init(
            name: "transcript", state: .recording, text: "[NOTE] flagged", source: "event",
            micLevel: nil, systemLevel: nil, elapsed: 3, decision: nil))
        XCTAssertEqual(model.errorMessage, copy, "A saved annotation is not proof that speech resumed")

        model.apply(event: .init(
            name: "transcript", state: .recording, text: "back", source: "mic",
            micLevel: nil, systemLevel: nil, elapsed: 4, decision: nil))
        XCTAssertNil(model.errorMessage)
        XCTAssertNil(model.recorderCommandFailure)
        XCTAssertEqual(model.transcriptLines.last?.text, "back")
    }

    func testTranscriptKeepsAnyOtherWarning() {
        let copy = "Live transcription missed some audio. Recording continues; missed audio is retried after Stop."
        let model = CaptureFakeBridge.model(CaptureFakeBridge())
        model.apply(event: .init(
            name: "warning", state: .recording, text: copy, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            errorCode: "capture_failure"))
        model.apply(event: .init(
            name: "transcript", state: .recording, text: "still recording", source: "mic",
            micLevel: nil, systemLevel: nil, elapsed: 5, decision: nil))
        XCTAssertEqual(model.errorMessage, copy, "A different code is not the transcription gap")

        let other = CaptureFakeBridge.model(CaptureFakeBridge())
        other.apply(event: .init(
            name: "warning", state: .recording, text: "AEC degraded", source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
        other.apply(event: .init(
            name: "transcript", state: .recording, text: "hello", source: "mic",
            micLevel: nil, systemLevel: nil, elapsed: 6, decision: nil))
        XCTAssertEqual(other.errorMessage, "AEC degraded")
    }

    func testSecondBusyDoesNotLoopAndManualInventoryDoesNotRetry() async {
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        model.refreshAutomaticMetadata(annotations: false, inputDevices: true)
        let drain = model.automaticMetadataRefreshTask
        let busy = ScarecrowBridgeClientError.commandFailed("busy", code: "busy")
        guard await bridge.dispatched(0) else { return }; bridge.finish(0, error: busy)
        guard await bridge.dispatched(1) else { return }; bridge.finish(1, error: busy)
        await drain?.value
        XCTAssertEqual(bridge.calls.count, 2)
        model.refreshInputDevices()
        guard await bridge.dispatched(2) else { return }; bridge.finish(2, error: busy)
        guard await bridge.completed(2) else { return }
        XCTAssertEqual(bridge.calls.count, 3)
    }
}
