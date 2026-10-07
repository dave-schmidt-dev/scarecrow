import Foundation
import XCTest
@testable import ScarecrowMac

@MainActor
private final class FakeComponentCommandBridge: ScarecrowBridgeServing, ScarecrowComponentCommandServing {
    struct SentCommand {
        let name: String
        let payload: [String: Any]
        let requestID: String
        let timeout: TimeInterval
    }

    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var sent: [SentCommand] = []
    private var responders: [String: (Result<ScarecrowRecordingDocumentResponse, Error>) -> Void] = [:]
    private var connectionHandlers: [UUID: @MainActor (ScarecrowBridgeConnectionState) -> Void] = [:]
    private var sendObservers: [(minimumCount: Int, action: @MainActor () -> Void)] = []
    private var connectionState: ScarecrowBridgeConnectionState = .disconnected

    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String,
                      accepted: Bool, note: String?) async throws {}
    func stopWithoutSummary() async throws {}
    func speakerRecall() async throws {}
    func subscribeDocumentEvents(_ handler: @escaping @Sendable (ScarecrowRecordingDocumentResponse) -> Void)
        -> ScarecrowBridgeCancellable { ScarecrowBridgeAnyCancellable {} }
    func sendDocumentCommand(name: String, payload: [String: Any], requestID: String) async throws
        -> ScarecrowRecordingDocumentResponse {
        throw ScarecrowBridgeClientError.unsupportedDocuments
    }

    func sendComponentCommand(name: String, payload: [String: Any], requestID: String,
                              timeout: TimeInterval) async throws -> ScarecrowRecordingDocumentResponse {
        try await withCheckedThrowingContinuation { continuation in
            sent.append(.init(name: name, payload: payload, requestID: requestID, timeout: timeout))
            responders[requestID] = { continuation.resume(with: $0) }
            let ready = sendObservers.filter { $0.minimumCount <= sent.count }
            sendObservers.removeAll { $0.minimumCount <= sent.count }
            ready.forEach { $0.action() }
        }
    }

    func whenSent(minimumCount: Int, action: @escaping @MainActor () -> Void) {
        if sent.count >= minimumCount { action() }
        else { sendObservers.append((minimumCount, action)) }
    }

    func subscribeComponentConnectionStates(
        _ handler: @escaping @MainActor (ScarecrowBridgeConnectionState) -> Void
    ) -> ScarecrowBridgeCancellable {
        let id = UUID()
        connectionHandlers[id] = handler
        handler(connectionState)
        return ScarecrowBridgeAnyCancellable { [weak self] in
            Task { @MainActor in self?.connectionHandlers.removeValue(forKey: id) }
        }
    }

    func publish(_ state: ScarecrowBridgeConnectionState) {
        connectionState = state
        connectionHandlers.values.forEach { $0(state) }
    }

    func complete(_ index: Int, with response: ScarecrowRecordingDocumentResponse) {
        responders.removeValue(forKey: sent[index].requestID)?(.success(response))
    }

    func fail(_ index: Int, with error: Error) {
        responders.removeValue(forKey: sent[index].requestID)?(.failure(error))
    }
}

final class ScarecrowComponentObservationClientTests: XCTestCase {
    private let now = Date(timeIntervalSince1970: 100)

    @MainActor
    private func settle() async {
        for _ in 0..<5 { await Task.yield() }
    }

    @MainActor
    private func waitForCommands(_ bridge: FakeComponentCommandBridge, count: Int) async -> Bool {
        guard bridge.sent.count < count else { return true }
        let ready = expectation(description: "component command count reaches \(count)")
        bridge.whenSent(minimumCount: count) { ready.fulfill() }
        await fulfillment(of: [ready], timeout: 2)
        return bridge.sent.count >= count
    }

    @MainActor
    private func waitForPendingCount(_ bridge: FakeComponentCommandBridge, count: Int) async -> Bool {
        let deadline = Date().addingTimeInterval(1)
        while ScarecrowComponentCommandGate.pendingCount(through: bridge) < count,
              Date() < deadline {
            try? await Task.sleep(for: .milliseconds(5))
        }
        let reached = ScarecrowComponentCommandGate.pendingCount(through: bridge) >= count
        if !reached { XCTFail("Component command queue did not reach pending count \(count)") }
        return reached
    }

    private func roleName(_ role: ScarecrowComponentRole) -> String {
        role == .voiceIdentification ? "voice_identification" : role.rawValue
    }

    private func wireIdentity(_ modelID: String) -> [String: Any] {
        ["model_id": modelID]
    }

    private func wireEvidence(_ modelID: String, source: String) -> [String: Any] {
        ["identity": wireIdentity(modelID), "source": source,
         "observed_at": now.timeIntervalSince1970]
    }

    private func wireRows(configuredPrefix: String? = nil,
                          withEvidence: Bool = false) -> [[String: Any]] {
        ScarecrowComponentRole.allCases.map { role in
            var row: [String: Any] = ["role": roleName(role), "state": withEvidence ? "loaded" : "unknown"]
            if let configuredPrefix { row["configured"] = wireIdentity("\(configuredPrefix)-\(role.rawValue)") }
            if withEvidence {
                row["observation"] = [
                    "role": roleName(role), "state": "loaded", "source": "runtime probe",
                    "observed_at": now.timeIntervalSince1970,
                    "asset": wireEvidence("asset-\(role.rawValue)", source: "verified asset"),
                    "runtime": wireEvidence("runtime-\(role.rawValue)", source: "owner receipt")
                ]
            }
            return row
        }
    }

    private func statusResponse(_ command: FakeComponentCommandBridge.SentCommand,
                                rows: [[String: Any]], generation: Int? = nil,
                                bodyRequestID: String? = nil,
                                responseRequestID: String? = nil,
                                responseCommand: String? = nil) -> ScarecrowRecordingDocumentResponse {
        let requestGeneration = recordingWireInteger(command.payload["generation"])!
        return .init(requestID: responseRequestID ?? command.requestID,
            command: responseCommand ?? command.name, ok: true, state: "idle",
            payload: ["request_id": bodyRequestID ?? command.requestID,
                      "generation": generation ?? requestGeneration, "rows": rows])
    }

    private func emptySelectionResponse(_ command: FakeComponentCommandBridge.SentCommand)
        -> ScarecrowRecordingDocumentResponse {
        .init(requestID: command.requestID, command: command.name, ok: true, state: "idle",
            payload: ["request_id": command.requestID,
                "generation": recordingWireInteger(command.payload["generation"])!,
                "selection": ["revision": 0, "asset": NSNull(), "receipt": NSNull(), "invalidated": false],
                "load_verified": false, "applies_to": "next_summary_admission"])
    }

    private func selectionResponse(_ command: FakeComponentCommandBridge.SentCommand,
                                   asset: ScarecrowGGUFAsset, verified: Bool)
        -> ScarecrowRecordingDocumentResponse {
        let receipt: Any = verified
            ? ["owner_id": "fixture-owner", "asset_sha256": asset.sha256,
               "runtime": "fixture-runtime", "synthetic": true] as [String: Any]
            : NSNull()
        return .init(requestID: command.requestID, command: command.name, ok: true, state: "idle",
            payload: ["request_id": command.requestID,
                "generation": recordingWireInteger(command.payload["generation"])!,
                "selection": ["revision": 1,
                    "asset": ["path": asset.path, "sha256": asset.sha256,
                        "size": asset.sizeBytes,
                        "metadata": ["architecture": asset.architecture, "tensor_count": 0]],
                    "receipt": receipt, "invalidated": false],
                "load_verified": verified, "applies_to": "next_summary_admission"])
    }

    @MainActor
    func testProductionRefreshCoalescesFourRolesIntoOneBoundedStatusCommand() async {
        let bridge = FakeComponentCommandBridge()
        let client = ScarecrowBridgeComponentObservationClient(bridge: bridge, clock: { self.now })
        var results: [ScarecrowComponentRole: Result<ScarecrowComponentObservation, Error>] = [:]
        for role in ScarecrowComponentRole.allCases {
            _ = client.observe(role) { results[role] = $0 }
        }

        guard await waitForCommands(bridge, count: 1) else { return }
        XCTAssertEqual(bridge.sent.count, 1)
        XCTAssertEqual(bridge.sent[0].name, "component_status")
        XCTAssertEqual(bridge.sent[0].timeout, 1)
        XCTAssertEqual(bridge.sent[0].payload["deadline"] as? Double, 1)
        let generation = recordingWireInteger(bridge.sent[0].payload["generation"])
        XCTAssertNotNil(generation)
        bridge.complete(0, with: statusResponse(bridge.sent[0], rows: wireRows()))
        await settle()

        XCTAssertEqual(results.count, ScarecrowComponentRole.allCases.count)
        for role in ScarecrowComponentRole.allCases {
            guard case .success(let value) = results[role] else {
                XCTFail("Missing observation for \(role)")
                continue
            }
            XCTAssertEqual(value.role, role)
            XCTAssertEqual(value.state, .unknown)
        }
    }

    @MainActor
    func testProductionRowsRetainConfiguredAssetAndRuntimeEvidenceSeparately() async {
        let bridge = FakeComponentCommandBridge()
        let client = ScarecrowBridgeComponentObservationClient(bridge: bridge, clock: { self.now })
        let model = ScarecrowModelsViewModel(client: client,
            configured: [.transcription: .init(modelID: "injected-old")],
            clock: { self.now }, draftStorage: nil)
        model.refresh()
        guard await waitForCommands(bridge, count: 1) else { return }
        XCTAssertEqual(bridge.sent.count, 1)
        bridge.complete(0, with: statusResponse(bridge.sent[0],
            rows: wireRows(configuredPrefix: "configured", withEvidence: true)))
        await settle()

        XCTAssertEqual(model.rows.count, ScarecrowComponentRole.allCases.count)
        for row in model.rows {
            XCTAssertEqual(row.configured?.modelID, "configured-\(row.role.rawValue)")
            XCTAssertEqual(row.observation?.asset?.identity.modelID, "asset-\(row.role.rawValue)")
            XCTAssertEqual(row.loadedIdentity?.modelID, "runtime-\(row.role.rawValue)")
        }
        XCTAssertFalse(model.isRefreshing)
    }

    @MainActor
    func testMalformedAndStaleProductionRepliesFailEveryWaitingRole() async {
        let bridge = FakeComponentCommandBridge()
        let client = ScarecrowBridgeComponentObservationClient(bridge: bridge, clock: { self.now })
        var failures = 0
        func requestAll() {
            for role in ScarecrowComponentRole.allCases {
                _ = client.observe(role) { result in
                    if case .failure = result { failures += 1 }
                }
            }
        }

        requestAll()
        guard await waitForCommands(bridge, count: 1) else { return }
        let first = bridge.sent[0]
        bridge.complete(0, with: statusResponse(first, rows: wireRows(),
            generation: recordingWireInteger(first.payload["generation"])! - 1))
        await settle()
        XCTAssertEqual(failures, 4)

        requestAll()
        guard await waitForCommands(bridge, count: 2) else { return }
        let second = bridge.sent[1]
        bridge.complete(1, with: statusResponse(second, rows: Array(wireRows().dropLast())))
        await settle()
        XCTAssertEqual(failures, 8)
    }

    @MainActor
    func testCancelingOneRoleAllowsReentrantWaiterAndLateReplyCompletesOnce() async {
        let bridge = FakeComponentCommandBridge()
        let client = ScarecrowBridgeComponentObservationClient(bridge: bridge, clock: { self.now })
        var callbacks: [ScarecrowComponentRole: Int] = [:]
        var failures = 0
        var successfulRoles = Set<ScarecrowComponentRole>()
        var reentrantResult: Result<ScarecrowComponentObservation, Error>?
        var didReenter = false
        var cancellations: [ScarecrowComponentRole: ScarecrowComponentServing.Cancel] = [:]
        for role in ScarecrowComponentRole.allCases {
            cancellations[role] = client.observe(role) { result in
                callbacks[role, default: 0] += 1
                if case .failure = result { failures += 1 }
                if case .success = result { successfulRoles.insert(role) }
                if role == .transcription, case .failure = result, !didReenter {
                    didReenter = true
                    _ = client.observe(role) { reentrant in
                        callbacks[role, default: 0] += 1
                        if case .success = reentrant { successfulRoles.insert(role) }
                        reentrantResult = reentrant
                    }
                }
            }
        }
        guard await waitForCommands(bridge, count: 1) else { return }
        XCTAssertEqual(bridge.sent.count, 1)

        cancellations[.transcription]?()
        XCTAssertEqual(callbacks[.transcription], 1)
        XCTAssertEqual(bridge.sent.count, 1)
        bridge.complete(0, with: statusResponse(bridge.sent[0], rows: wireRows()))
        await settle()

        XCTAssertEqual(failures, 1)
        XCTAssertEqual(callbacks[.transcription], 2)
        XCTAssertEqual(successfulRoles, Set(ScarecrowComponentRole.allCases))
        XCTAssertTrue(ScarecrowComponentRole.allCases.filter { $0 != .transcription }
            .allSatisfy { callbacks[$0] == 1 })
        guard case .success(let reentrantObservation) = reentrantResult else {
            XCTFail("Reentrant waiter did not receive the pending response")
            return
        }
        XCTAssertEqual(reentrantObservation.role, .transcription)
    }

    @MainActor
    func testComponentStatusFrameUsesComponentAwaiterRouting() async throws {
        let transport = ScarecrowBridgeComponentTransportState()
        transport.negotiated(["component_settings_v1"])
        XCTAssertFalse(ScarecrowBridgeFrameParser.documentCommands.contains("component_status"))
        var outboundFrame: Data?
        let sent = expectation(description: "component status frame is written")
        let pending = Task { @MainActor in
            try await transport.send(name: "component_status",
                payload: ["generation": 7, "deadline": 1], requestID: "status-request", timeout: 1) {
                    outboundFrame = $0
                    sent.fulfill()
                }
        }
        await fulfillment(of: [sent], timeout: 1)
        let frame: [String: Any] = [
            "protocol": ScarecrowBridgeFrameParser.protocolName,
            "version": ScarecrowBridgeFrameParser.version,
            "type": "response", "request_id": "status-request", "command": "component_status",
            "ok": true, "state": "idle", "payload": ["request_id": "status-request"]
        ]
        let data = try JSONSerialization.data(withJSONObject: frame)
        let response = try XCTUnwrap(ScarecrowBridgeFrameParser.parseDocumentResponse(data))
        XCTAssertTrue(ScarecrowBridgeComponentTransportState.commands.contains(response.command))
        XCTAssertEqual(response.command, "component_status")
        XCTAssertNotNil(outboundFrame)
        XCTAssertTrue(transport.awaiter.resolve(response))
        let resolved = try await pending.value
        XCTAssertEqual(resolved.requestID, "status-request")
    }

    @MainActor
    func testReconnectStartsOneFreshProductionReadinessRefresh() async {
        let bridge = FakeComponentCommandBridge()
        let component = ScarecrowBridgeComponentObservationClient(bridge: bridge, clock: { self.now })
        let selection = ScarecrowBridgeGGUFSelectionClient(bridge: bridge)
        let model = ScarecrowModelsViewModel(client: component, selectionClient: selection,
            clock: { self.now }, draftStorage: nil)
        bridge.publish(.connected)
        guard await waitForCommands(bridge, count: 1) else { return }
        func complete(_ index: Int) {
            let command = bridge.sent[index]
            if command.name == "component_status" {
                bridge.complete(index, with: statusResponse(command, rows: wireRows()))
            } else {
                bridge.complete(index, with: emptySelectionResponse(command))
            }
        }
        complete(0)
        guard await waitForCommands(bridge, count: 2) else { return }
        complete(1)
        await settle()
        XCTAssertEqual(bridge.sent.filter { $0.name == "component_status" }.count, 1)
        XCTAssertEqual(bridge.sent.filter { $0.name == "component_settings" }.count, 1)
        XCTAssertFalse(model.isRefreshing)
        XCTAssertTrue(model.rows.allSatisfy { $0.state == .unknown })
    }

    @MainActor
    func testCommandGenerationInterleavesReadinessAndGGUFSelection() async {
        let bridge = FakeComponentCommandBridge()
        let component = ScarecrowBridgeComponentObservationClient(bridge: bridge, clock: { self.now })
        let selection = ScarecrowBridgeGGUFSelectionClient(bridge: bridge)
        _ = selection.snapshot { _ in }
        guard await waitForCommands(bridge, count: 1) else { return }
        XCTAssertEqual(bridge.sent.count, 1)
        XCTAssertEqual(bridge.sent[0].name, "component_settings")

        var readinessCancellations: [ScarecrowComponentServing.Cancel] = []
        for role in ScarecrowComponentRole.allCases {
            readinessCancellations.append(component.observe(role) { _ in })
        }
        guard await waitForPendingCount(bridge, count: 2) else { return }
        XCTAssertEqual(bridge.sent.count, 1, "Readiness must wait for the in-flight settings command")
        bridge.complete(0, with: emptySelectionResponse(bridge.sent[0]))
        guard await waitForCommands(bridge, count: 2) else { return }
        XCTAssertEqual(bridge.sent.count, 2)
        XCTAssertEqual(bridge.sent[1].name, "component_status")
        let firstGeneration = recordingWireInteger(bridge.sent[0].payload["generation"])
        let secondGeneration = recordingWireInteger(bridge.sent[1].payload["generation"])
        XCTAssertNotNil(firstGeneration)
        XCTAssertNotNil(secondGeneration)
        XCTAssertLessThan(firstGeneration!, secondGeneration!)

        readinessCancellations.forEach { $0() }
        bridge.fail(1, with: CancellationError())
        await settle()
    }

    @MainActor
    func testReadinessDeadlineStartsAfterQueuedGGUFVerificationAndReconnectRefreshCoalesces() async {
        let bridge = FakeComponentCommandBridge()
        let component = ScarecrowBridgeComponentObservationClient(bridge: bridge, clock: { self.now })
        let selection = ScarecrowBridgeGGUFSelectionClient(bridge: bridge, deadline: 29)
        var scheduledDeadlines: [TimeInterval] = []
        var scheduledActions: [UUID: @MainActor () -> Void] = [:]
        let schedule: ScarecrowModelsViewModel.Schedule = { delay, action in
            let id = UUID()
            scheduledDeadlines.append(delay)
            scheduledActions[id] = action
            return { _ = scheduledActions.removeValue(forKey: id) }
        }
        let model = ScarecrowModelsViewModel(client: component, selectionClient: selection,
            deadline: 1, selectionDeadline: 29, clock: { self.now }, schedule: schedule,
            draftStorage: nil)
        let asset = ScarecrowGGUFAsset(path: "/fixture/model.gguf", sha256: String(repeating: "a", count: 64),
            sizeBytes: 1, architecture: "fixture", name: nil, quantization: nil, license: nil)

        model.reloadSelection()
        guard await waitForCommands(bridge, count: 1) else { return }
        XCTAssertEqual(bridge.sent[0].name, "component_settings")
        bridge.complete(0, with: selectionResponse(bridge.sent[0], asset: asset, verified: false))
        await settle()
        XCTAssertEqual(model.selectedGGUF?.asset, asset)

        model.verifyGGUF()
        guard await waitForCommands(bridge, count: 2) else { return }
        XCTAssertEqual(bridge.sent[1].name, "component_select")
        XCTAssertEqual(bridge.sent[1].payload["verify"] as? Bool, true)

        bridge.publish(.connected)
        guard await waitForPendingCount(bridge, count: 3) else { return }
        XCTAssertEqual(bridge.sent.count, 2, "Reconnect selection and readiness must wait behind verification")
        XCTAssertEqual(scheduledDeadlines.filter { $0 == 1 }, [], "Queued readiness has no running-response deadline yet")

        for _ in 0..<8 { model.refresh() }
        guard await waitForPendingCount(bridge, count: 3) else { return }
        XCTAssertEqual(ScarecrowComponentCommandGate.pendingCount(through: bridge), 3,
            "Repeated refreshes must reuse one queued status batch")
        XCTAssertEqual(bridge.sent.count, 2)

        bridge.complete(1, with: selectionResponse(bridge.sent[1], asset: asset, verified: true))
        guard await waitForCommands(bridge, count: 3) else { return }
        XCTAssertEqual(bridge.sent[2].name, "component_settings")
        bridge.complete(2, with: selectionResponse(bridge.sent[2], asset: asset, verified: false))
        guard await waitForCommands(bridge, count: 4) else { return }
        XCTAssertEqual(bridge.sent[3].name, "component_status")
        XCTAssertEqual(scheduledDeadlines.filter { $0 == 1 }.count, ScarecrowComponentRole.allCases.count)
        XCTAssertEqual(scheduledActions.count, ScarecrowComponentRole.allCases.count)

        bridge.complete(3, with: statusResponse(bridge.sent[3], rows: wireRows()))
        await settle()
        XCTAssertFalse(model.isRefreshing)
        XCTAssertTrue(model.rows.allSatisfy { $0.state == .unknown })
        XCTAssertEqual(ScarecrowComponentCommandGate.pendingCount(through: bridge), 0)
    }

    @MainActor
    func testQueuedCancellationSkipsWriteAndQueueCapacityFailsClosed() async throws {
        let bridge = FakeComponentCommandBridge()
        let active = Task { @MainActor in
            try await ScarecrowComponentCommandGate.send(through: bridge, name: "component_settings",
                payload: [:], requestID: "active-settings", timeout: 1, while: { true })
        }
        guard await waitForCommands(bridge, count: 1) else { return }
        var shouldSendQueued = true
        let waiting = (0..<3).map { index in
            Task { @MainActor in
                _ = try await ScarecrowComponentCommandGate.send(through: bridge, name: "component_status",
                    payload: [:], requestID: "queued-\(index)", timeout: 1,
                    while: { shouldSendQueued })
            }
        }
        guard await waitForPendingCount(bridge, count: 4) else { return }
        XCTAssertEqual(ScarecrowComponentCommandGate.pendingCount(through: bridge), 4)
        let overflow = Task { @MainActor in
            do {
                _ = try await ScarecrowComponentCommandGate.send(through: bridge, name: "component_status",
                    payload: [:], requestID: "overflow", timeout: 1, while: { true })
                return false
            } catch ScarecrowBridgeClientError.commandFailed(_, let code) {
                return code == "component_busy"
            } catch {
                return false
            }
        }
        let overflowRejected = await overflow.value
        XCTAssertTrue(overflowRejected)
        XCTAssertEqual(bridge.sent.count, 1)

        shouldSendQueued = false
        bridge.complete(0, with: emptySelectionResponse(bridge.sent[0]))
        _ = try await active.value
        for task in waiting {
            do {
                _ = try await task.value
                XCTFail("Canceled queued command should not reach the transport")
            } catch is CancellationError {
                continue
            }
        }
        XCTAssertEqual(bridge.sent.count, 1)
        XCTAssertEqual(ScarecrowComponentCommandGate.pendingCount(through: bridge), 0)
    }
}
