import AppKit
import SwiftUI
import XCTest
@_spi(Testing) import ScarecrowShared
@testable import ScarecrowMac

@MainActor
private final class ComponentWireBridge: ScarecrowBridgeServing, ScarecrowComponentCommandServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    struct Call {
        let name: String
        let payload: [String: Any]
        let id: String
        let continuation: CheckedContinuation<ScarecrowRecordingDocumentResponse, Error>
    }
    var calls: [Call] = []
    private var callObservers: [(minimumCount: Int, action: @MainActor () -> Void)] = []
    var states: [UUID: @MainActor (ScarecrowBridgeConnectionState) -> Void] = [:]
    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {}
    func subscribeComponentConnectionStates(_ handler: @escaping @MainActor (ScarecrowBridgeConnectionState) -> Void) -> ScarecrowBridgeCancellable {
        let id = UUID(); states[id] = handler
        return ScarecrowBridgeAnyCancellable { [weak self] in
            Task { @MainActor in self?.states.removeValue(forKey: id) }
        }
    }
    func sendComponentCommand(name: String, payload: [String: Any], requestID: String,
                              timeout: TimeInterval) async throws -> ScarecrowRecordingDocumentResponse {
        try await withCheckedThrowingContinuation { continuation in
            calls.append(.init(name: name, payload: payload, id: requestID, continuation: continuation))
            let ready = callObservers.filter { $0.minimumCount <= calls.count }
            callObservers.removeAll { $0.minimumCount <= calls.count }
            ready.forEach { $0.action() }
        }
    }
    func whenCallCount(_ minimumCount: Int, action: @escaping @MainActor () -> Void) {
        if calls.count >= minimumCount { action() }
        else { callObservers.append((minimumCount, action)) }
    }
    func state(_ value: ScarecrowBridgeConnectionState) { for callback in states.values { callback(value) } }
    static func asset(sha: String = String(repeating: "a", count: 64)) -> [String: Any] {
        ["path": "/fixture.gguf", "sha256": sha, "size": 132,
         "metadata": ["architecture": "gemma4", "tensor_count": 1,
                      "name": NSNull(), "license": NSNull(), "quantization": 2]]
    }
    static func receipt(sha: String = String(repeating: "a", count: 64)) -> [String: Any] {
        ["owner_id": "fixture-owner", "asset_sha256": sha, "runtime": "fixture", "synthetic": true]
    }
    func replyInspection(_ index: Int, asset: [String: Any]) {
        let call = calls[index]
        let body: [String: Any] = ["request_id": call.id,
            "generation": call.payload["generation"] as! Int,
            "asset": asset, "load_verified": false]
        call.continuation.resume(returning: .init(requestID: call.id, command: call.name,
            ok: true, state: "idle", payloadData: try! JSONSerialization.data(withJSONObject: body)))
    }
    func reject(_ index: Int, code: String) {
        let call = calls[index]
        let body: [String: Any] = ["request_id": call.id,
            "generation": call.payload["generation"] as! Int]
        call.continuation.resume(returning: .init(requestID: call.id, command: call.name,
            ok: false, state: "idle", payload: body, errorCode: code))
    }
    func reply(_ index: Int, revision: Int = 0, wrongRequest: Bool = false, wrongGeneration: Bool = false,
               asset: [String: Any]? = nil, receipt: [String: Any]? = nil,
               invalidated: Bool = false, loadVerified: Bool = false,
               wrongPayloadRequest: Bool = false, wrongCommand: Bool = false) {
        let call = calls[index]
        let body: [String: Any] = ["request_id": wrongPayloadRequest ? "wrong-payload" : call.id,
            "generation": (call.payload["generation"] as! Int) + (wrongGeneration ? 1 : 0),
            "selection": ["revision": revision, "asset": asset as Any? ?? NSNull(),
                          "receipt": receipt as Any? ?? NSNull(), "invalidated": invalidated],
            "load_verified": loadVerified, "applies_to": "next_summary_admission"]
        call.continuation.resume(returning: .init(requestID: wrongRequest ? "wrong" : call.id,
            command: wrongCommand ? "component_settings" : call.name, ok: true, state: "idle", payloadData: try! JSONSerialization.data(withJSONObject: body)))
    }
}

final class ScarecrowGGUFSelectionTransportTests: XCTestCase {
    @MainActor private func drain() async { for _ in 0..<20 { await Task.yield() } }

    @MainActor
    private func waitForCalls(_ bridge: ComponentWireBridge, count: Int) async -> Bool {
        guard bridge.calls.count < count else { return true }
        let sent = expectation(description: "component command count reaches \(count)")
        bridge.whenCallCount(count) { sent.fulfill() }
        await fulfillment(of: [sent], timeout: 1)
        let reached = bridge.calls.count >= count
        if !reached { XCTFail("Component command count did not reach \(count)") }
        return reached
    }

    @MainActor
    private func waitForPending(_ bridge: ComponentWireBridge, count: Int) async -> Bool {
        let deadline = Date().addingTimeInterval(1)
        while ScarecrowComponentCommandGate.pendingCount(through: bridge) != count,
              Date() < deadline {
            try? await Task.sleep(for: .milliseconds(5))
        }
        let reached = ScarecrowComponentCommandGate.pendingCount(through: bridge) == count
        if !reached { XCTFail("Gate pending count did not reach \(count)") }
        return reached
    }

    @MainActor
    private func waitForSelection(_ model: ScarecrowModelsViewModel, revision: Int) async -> Bool {
        let deadline = Date().addingTimeInterval(1)
        while model.selectedGGUF?.revision != revision, Date() < deadline {
            try? await Task.sleep(for: .milliseconds(5))
        }
        let reached = model.selectedGGUF?.revision == revision
        if !reached { XCTFail("Selection revision did not become \(revision)") }
        return reached
    }

    @MainActor
    private final class MountPermission: ScarecrowMacMicrophonePermissionProviding {
        var recordingPermission: ScarecrowMacMicrophonePermissionState = .allowed
        func requestRecordingPermission() async -> Bool {
            XCTFail("Hermetic mount requested OS permission")
            return false
        }
    }

    @MainActor
    private struct MountFixture {
        let view: ScarecrowMacContentView
        let preferences: UserDefaults
        let suiteName: String
        let directory: URL
        let nearby: ScarecrowMacNearbyViewModel

        func cleanup() {
            nearby.setForegroundEligible(false)
            view.model.bridge.disconnect()
            ScarecrowTestSuite.remove(preferences, suite: suiteName)
            try? FileManager.default.removeItem(at: directory)
        }
    }

    @MainActor
    private func hermeticSettingsMount(bridge: ComponentWireBridge) throws -> MountFixture {
        let suiteName = "ScarecrowGGUFMount.\(UUID().uuidString)"
        let preferences = try XCTUnwrap(UserDefaults(suiteName: suiteName))
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent("scarecrow-gguf-mount-\(UUID().uuidString)")
        do {
            try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        } catch {
            ScarecrowTestSuite.remove(preferences, suite: suiteName)
            throw error
        }
        let recorder = ScarecrowLocalRecorderViewModel(bridge: bridge, microphonePermission: MountPermission())
        preferences.set(ScarecrowSettingsSection.models.rawValue,
                        forKey: ScarecrowSettingsSection.storageKey)
        let keychain = ScarecrowNearbyKeychain(service: suiteName, defaults: preferences, useVolatileStore: true)
        let nearby = ScarecrowMacNearbyViewModel(keychain: keychain, recordingsDirectory: directory)
        XCTAssertEqual(nearby.state, .notPaired)
        // Retain the production Models bridge client while isolating unrelated owners.
        let view = ScarecrowMacContentView(model: recorder, recordingsDirectory: directory,
            componentClient: ScarecrowComponentClient { role, completion in
                completion(.success(.init(role: role, state: .unknown, observedAt: Date(),
                                         source: "No runtime observation source injected")))
                return {}
            }, selectionClient: ScarecrowBridgeGGUFSelectionClient(bridge: recorder.bridge),
            componentDraftStorage: preferences, nearbyModel: nearby, initialDestination: .settings)
        return MountFixture(view: view, preferences: preferences, suiteName: suiteName,
                            directory: directory, nearby: nearby)
    }

    @MainActor
    func testWrongRequestAndGenerationCannotPublish() async {
        for wrongRequest in [true, false] {
            let bridge = ComponentWireBridge()
            let client = ScarecrowBridgeGGUFSelectionClient(bridge: bridge)
            var result: Result<ScarecrowGGUFSelection, Error>?
            _ = client.snapshot { result = $0 }
            await drain()
            XCTAssertEqual(bridge.calls.count, 1)
            bridge.reply(0, wrongRequest: wrongRequest, wrongGeneration: !wrongRequest)
            await drain()
            guard case .failure? = result else { return XCTFail("uncorrelated reply accepted") }
        }
    }

    @MainActor
    func testCancelFencesLateResponseAndReleasesSlot() async {
        let bridge = ComponentWireBridge()
        let client = ScarecrowBridgeGGUFSelectionClient(bridge: bridge)
        var cancelled = 0
        var oldCallbacks = 0
        var latest: ScarecrowGGUFSelection?
        let lateOldReply = expectation(description: "canceled request ignores its late response")
        lateOldReply.isInverted = true
        let cancel = client.snapshot { result in
            oldCallbacks += 1
            if case .failure = result { cancelled += 1 }
            if case .success = result { lateOldReply.fulfill() }
        }
        guard await waitForCalls(bridge, count: 1) else { return }
        let firstGeneration = bridge.calls[0].payload["generation"] as! Int
        cancel()
        XCTAssertEqual(cancelled, 1)
        XCTAssertEqual(oldCallbacks, 1)

        let latestReply = expectation(description: "replacement request publishes")
        _ = client.snapshot {
            latest = try? $0.get()
            latestReply.fulfill()
        }
        guard await waitForPending(bridge, count: 2) else { return }
        XCTAssertEqual(bridge.calls.count, 1, "Replacement stays queued until the active response arrives")

        bridge.reply(0, revision: 1)
        guard await waitForCalls(bridge, count: 2) else { return }
        XCTAssertGreaterThan(bridge.calls[1].payload["generation"] as! Int, firstGeneration)
        await fulfillment(of: [lateOldReply], timeout: 0.05)
        XCTAssertEqual(oldCallbacks, 1, "The old reply cannot publish after cancellation")

        bridge.reply(1, revision: 2)
        await fulfillment(of: [latestReply], timeout: 1)
        XCTAssertEqual(cancelled, 1)
        XCTAssertEqual(latest?.revision, 2)
    }

    @MainActor
    func testReconnectReloadsAndOldGenerationDoesNotOverwrite() async {
        let bridge = ComponentWireBridge()
        let client = ScarecrowBridgeGGUFSelectionClient(bridge: bridge)
        let observation = ScarecrowComponentClient { _, _ in {} }
        let model = ScarecrowModelsViewModel(client: observation, selectionClient: client)
        model.reloadSelection()
        guard await waitForCalls(bridge, count: 1) else { return }
        let firstGeneration = bridge.calls[0].payload["generation"] as! Int

        bridge.state(.connected)
        guard await waitForPending(bridge, count: 2) else { return }
        XCTAssertEqual(bridge.calls.count, 1, "Reconnect reload waits for the active backend response")
        bridge.reply(0, revision: 1)
        guard await waitForCalls(bridge, count: 2) else { return }
        XCTAssertGreaterThan(bridge.calls[1].payload["generation"] as! Int, firstGeneration)

        bridge.reply(1, revision: 3)
        guard await waitForSelection(model, revision: 3) else { return }
        XCTAssertEqual(model.selectedGGUF?.revision, 3)
        XCTAssertFalse(model.selectionBusy)
    }

    @MainActor
    func testHermeticSettingsMountUsesRecorderBridgeWithoutReplacingOwners() async throws {
        let bridge = ComponentWireBridge()
        let fixture = try hermeticSettingsMount(bridge: bridge)
        defer { fixture.cleanup() }
        let view = fixture.view
        XCTAssertNotNil(bridge.onEvent)
        XCTAssertNotNil(bridge.onConnectionState)
        let models = view.componentsModel
        XCTAssertTrue(models.canSelectGGUF)
        models.reloadSelection(); await drain()
        XCTAssertEqual(bridge.calls.count, 1)
        bridge.reply(0); await drain()
        XCTAssertEqual(models.selectedGGUF?.revision, 0)
        XCTAssertNil(models.selectedGGUF?.receipt)
    }

    @MainActor
    func testNegotiatedComponentCapabilityIsIndependentOfDocumentsAndAwaiterCorrelates() async throws {
        let state = ScarecrowBridgeComponentTransportState()
        state.negotiated(["component_settings_v1"])
        var request: [String: Any]?
        let task = Task { try await state.send(name: "component_settings", payload: ["generation": 1],
            requestID: "selection-1", timeout: 1) { request = try JSONSerialization.jsonObject(with: $0) as? [String: Any] } }
        await drain()
        XCTAssertEqual(request?["command"] as? String, "component_settings")
        XCTAssertFalse(state.awaiter.resolve(.init(requestID: "wrong", command: "component_settings", ok: true, state: "idle")))
        XCTAssertFalse(state.awaiter.resolve(.init(requestID: "selection-1", command: "component_select", ok: true, state: "idle")))
        XCTAssertTrue(state.awaiter.resolve(.init(requestID: "selection-1", command: "component_settings", ok: true, state: "idle")))
        let response = try await task.value
        XCTAssertTrue(response.ok)
        state.negotiated(["recording_documents"])
        do {
            _ = try await state.send(name: "component_settings", payload: [:], requestID: "unsupported", timeout: 1) { _ in XCTFail("unsupported wrote") }
            XCTFail("document capability authorized components")
        } catch {}
    }

    @MainActor
    func testTimeoutDisconnectAndCancellationCleanActualAwaiter() async {
        let state = ScarecrowBridgeComponentTransportState()
        state.negotiated(["component_settings_v1"])
        let timeout = Task { try await state.send(name: "component_inspect", payload: [:], requestID: "timeout", timeout: 0.01) { _ in } }
        do { _ = try await timeout.value; XCTFail("timeout accepted") } catch {}
        XCTAssertFalse(state.awaiter.resolve(.init(requestID: "timeout", command: "component_inspect", ok: true, state: "idle")))
        let disconnect = Task { try await state.send(name: "component_settings", payload: [:], requestID: "disconnect", timeout: 1) { _ in } }
        await drain(); state.reset()
        do { _ = try await disconnect.value; XCTFail("disconnect accepted") } catch {}
        state.negotiated(["component_settings_v1"])
        let cancelled = Task { try await state.send(name: "component_settings", payload: [:], requestID: "cancel", timeout: 1) { _ in } }
        await drain(); cancelled.cancel()
        do { _ = try await cancelled.value; XCTFail("cancel accepted") } catch {}
        XCTAssertFalse(state.awaiter.resolve(.init(requestID: "cancel", command: "component_settings", ok: true, state: "idle")))
    }

    @MainActor
    func testProductionClientNegotiationAndSocketReplyDoNotStealRecorderEvents() async throws {
        let wire = ComponentSocketFixture()
        let child = BridgeTestChild()
        let bridge = ScarecrowBridgeClient(socketPath: "/fixture.sock", bridgeCommand: ["/fixture-launcher"],
            maximumRestarts: 0, ownerToken: "fixture-owner", dependencies: .init(
                isExecutable: { _ in true }, endpointExists: { _ in true },
                launch: { _, _, _, _ in child }, connect: { _ in wire },
                sleep: { seconds in try? await Task.sleep(for: .seconds(seconds)) }))
        var events: [String] = []
        var connected = false
        bridge.onEvent = { events.append($0.name) }
        bridge.onConnectionState = { if case .connected = $0 { connected = true } }
        let service = ScarecrowBridgeGGUFSelectionClient(bridge: bridge)
        await bridge.connect()
        for _ in 0..<100 where !connected { try await Task.sleep(for: .milliseconds(1)) }
        XCTAssertTrue(connected)
        var selection: ScarecrowGGUFSelection?
        _ = service.snapshot { selection = try? $0.get() }
        for _ in 0..<100 where selection == nil { try await Task.sleep(for: .milliseconds(1)) }
        XCTAssertEqual(selection?.revision, 7)
        XCTAssertEqual(wire.commandCount, 1)
        XCTAssertEqual(events, ["capabilities"])
        var cleared: ScarecrowGGUFSelection?
        _ = service.clear(expectedRevision: 7) { cleared = try? $0.get() }
        for _ in 0..<100 where cleared == nil { try await Task.sleep(for: .milliseconds(1)) }
        XCTAssertEqual(cleared?.revision, 8)
        XCTAssertNil(cleared?.asset)
        XCTAssertEqual(wire.commandCount, 2)
        bridge.disconnect()
        await drain()
        XCTAssertFalse(child.isRunning)
    }

    @MainActor
    func testHermeticSettingsMountReloadAndReconnectUseSameBridge() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let bridge = ComponentWireBridge()
        let fixture = try hermeticSettingsMount(bridge: bridge)
        defer { fixture.cleanup() }
        let view = fixture.view
        let host = NSHostingView(rootView: view.defaultAppStorage(fixture.preferences))
        host.frame = NSRect(x: 0, y: 0, width: 720, height: 620)
        host.appearance = NSAppearance(named: .darkAqua)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        defer {
            window.contentView = nil
            window.close()
        }
        host.layoutSubtreeIfNeeded()
        let bitmap = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
        host.cacheDisplay(in: host.bounds, to: bitmap)
        await ScarecrowHostingAccessibility.drain(host)
        let mountedModelControl = await ScarecrowHostingAccessibility.scrollUntilElement(
            "models.gguf.reload", in: host, scrollViewIdentifier: "scarecrow.page.settings")
        let modelControl = try XCTUnwrap(
            mountedModelControl, "Scrolling Settings must materialize the Models reload control")
        XCTAssertEqual(ScarecrowHostingAccessibility.value(modelControl, "accessibilityIdentifier") as? String,
                       "models.gguf.reload")
        await ScarecrowHostingAccessibility.drain(host)
        XCTAssertEqual(bridge.calls.count, 1)
        let initialSettingsCall = try XCTUnwrap(bridge.calls.first, "Settings mount must request component settings")
        XCTAssertEqual(initialSettingsCall.name, "component_settings")
        bridge.reply(0, revision: 4); await ScarecrowHostingAccessibility.drain(host)
        bridge.state(.connected); await ScarecrowHostingAccessibility.drain(host)
        XCTAssertEqual(bridge.calls.count, 2)
        let reconnectSettingsCall = try XCTUnwrap(
            bridge.calls.dropFirst().first, "Reconnect must request a second component settings snapshot")
        XCTAssertEqual(reconnectSettingsCall.name, "component_settings")
        bridge.reply(1, revision: 5); await ScarecrowHostingAccessibility.drain(host)
        let mountedReload = await ScarecrowHostingAccessibility.element("models.gguf.reload", in: host)
        let reload = try XCTUnwrap(mountedReload, "Reload must remain a mounted Models control")
        XCTAssertTrue(ScarecrowHostingAccessibility.performPress(reload) ?? false)
        await ScarecrowHostingAccessibility.drain(host)
        XCTAssertEqual(bridge.calls.count, 3)
        let reloadSettingsCall = try XCTUnwrap(
            bridge.calls.dropFirst(2).first, "Reload must request a third component settings snapshot")
        XCTAssertEqual(reloadSettingsCall.name, "component_settings")
        bridge.reply(2, revision: 5); await ScarecrowHostingAccessibility.drain(host)
        XCTAssertNotNil(bridge.onEvent)
        XCTAssertNotNil(bridge.onConnectionState)
        if let directory = ProcessInfo.processInfo.environment["SCARECROW_MODELS_RENDER_DIR"] {
            host.cacheDisplay(in: host.bounds, to: bitmap)
            try XCTUnwrap(bitmap.representation(using: .png, properties: [:])).write(
                to: URL(fileURLWithPath: directory).appendingPathComponent("models.task12.2.clear.default-settings.720.png"))
        }
    }

    @MainActor
    func testClearCorrelatesRevisionAndRejectsWrongReplies() async {
        for wrong in [true, false] {
            let bridge = ComponentWireBridge()
            let client = ScarecrowBridgeGGUFSelectionClient(bridge: bridge)
            var result: Result<ScarecrowGGUFSelection, Error>?
            _ = client.clear(expectedRevision: 7) { result = $0 }
            await drain()
            XCTAssertEqual(bridge.calls[0].name, "component_clear")
            XCTAssertEqual(bridge.calls[0].payload["expected_revision"] as? Int, 7)
            bridge.reply(0, revision: 8, wrongRequest: wrong)
            await drain()
            if wrong { guard case .failure? = result else { return XCTFail("wrong clear accepted") } }
            else {
                XCTAssertEqual(try? result?.get().revision, 8)
                XCTAssertNil(try? result?.get().asset)
            }
        }
    }

    @MainActor
    func testIdempotentSaveAcceptsEqualRevisionAndPreservesReceiptTruth() async throws {
        for verified in [false, true] {
            let bridge = ComponentWireBridge()
            let client = ScarecrowBridgeGGUFSelectionClient(bridge: bridge)
            let asset = try ScarecrowGGUFSelectionWire.asset(ComponentWireBridge.asset())
            var result: Result<ScarecrowGGUFSelection, Error>?
            _ = client.save(asset: asset, expectedRevision: 1) { result = $0 }
            await drain()
            XCTAssertEqual(bridge.calls.count, 1)
            XCTAssertEqual(bridge.calls[0].payload["expected_revision"] as? Int, 1)
            XCTAssertEqual(bridge.calls[0].payload["verify"] as? Bool, false)
            bridge.reply(0, revision: 1, asset: ComponentWireBridge.asset(),
                         receipt: verified ? ComponentWireBridge.receipt() : nil, loadVerified: verified)
            await drain()
            let saved = try XCTUnwrap(result).get()
            XCTAssertEqual(saved.revision, 1)
            XCTAssertEqual(saved.asset, asset)
            XCTAssertFalse(saved.invalidated)
            XCTAssertEqual(saved.loadVerified, verified)
            XCTAssertEqual(saved.receipt?.synthetic, verified ? true : nil)
        }
    }

    @MainActor
    func testCandidateQualificationRunsBeforeReplacingSavedSelection() async throws {
        let bridge = ComponentWireBridge()
        let client = ScarecrowBridgeGGUFSelectionClient(bridge: bridge)
        let model = ScarecrowModelsViewModel(client: ScarecrowComponentClient { _, _ in {} },
            selectionClient: client, draftStorage: nil)
        model.reloadSelection()
        await drain()
        bridge.reply(0, revision: 3, asset: ComponentWireBridge.asset())
        await drain()
        let previous = try XCTUnwrap(model.selectedGGUF)
        let candidatePath = "/candidate/model.gguf"
        let candidateSHA = String(repeating: "b", count: 64)
        let candidateWire: [String: Any] = [
            "path": candidatePath, "sha256": candidateSHA, "size": 256,
            "metadata": ["architecture": "gemma4", "tensor_count": 2,
                "name": "candidate", "license": NSNull(), "quantization": 2],
        ]
        model.ggufPath = candidatePath
        model.inspectGGUF(path: candidatePath)
        await drain()
        XCTAssertEqual(bridge.calls[1].name, "component_inspect")
        bridge.replyInspection(1, asset: candidateWire)
        await drain()
        XCTAssertEqual(model.inspectedGGUF?.path, candidatePath)
        model.qualifyAndSaveGGUF()
        await drain()

        let qualification = try XCTUnwrap(bridge.calls.last)
        XCTAssertEqual(qualification.name, "component_select")
        XCTAssertEqual(qualification.payload["verify"] as? Bool, true)
        XCTAssertEqual(qualification.payload["expected_revision"] as? Int, 3)
        XCTAssertEqual(qualification.payload["path"] as? String, candidatePath)
        XCTAssertEqual(qualification.payload["expected_sha256"] as? String, candidateSHA)

        bridge.reject(2, code: "invalid_command")
        await drain()
        XCTAssertEqual(model.selectedGGUF, previous)
        XCTAssertEqual(model.ggufPath, candidatePath)
        XCTAssertFalse(model.selectionBusy)
        XCTAssertTrue(model.selectionProgress.contains("no load receipt"))
    }

    @MainActor
    func testIdempotentVerifyRetainsSameReceiptInViewModel() async throws {
        let bridge = ComponentWireBridge()
        let client = ScarecrowBridgeGGUFSelectionClient(bridge: bridge)
        let model = ScarecrowModelsViewModel(client: ScarecrowComponentClient { _, _ in {} },
                                             selectionClient: client, draftStorage: nil)
        model.ggufPath = "/fixture/unsaved-draft.gguf"
        model.reloadSelection(); await drain()
        bridge.reply(0, revision: 1, asset: ComponentWireBridge.asset(),
                     receipt: ComponentWireBridge.receipt(), loadVerified: true)
        await drain()
        let before = try XCTUnwrap(model.selectedGGUF)
        XCTAssertTrue(before.loadVerified)
        model.verifyGGUF(); await drain()
        XCTAssertTrue(model.selectionBusy)
        XCTAssertEqual(bridge.calls.count, 2)
        XCTAssertEqual(bridge.calls[1].name, "component_select")
        XCTAssertEqual(bridge.calls[1].payload["verify"] as? Bool, true)
        bridge.reply(1, revision: 1, asset: ComponentWireBridge.asset(),
                     receipt: ComponentWireBridge.receipt(), loadVerified: true)
        await drain()
        XCTAssertEqual(model.selectedGGUF, before)
        XCTAssertTrue(model.selectedGGUF?.loadVerified == true)
        XCTAssertFalse(model.selectedGGUF?.invalidated == true)
        XCTAssertFalse(model.selectionBusy)
        XCTAssertEqual(model.selectionProgress, "Synthetic owner receipt")
        XCTAssertEqual(model.ggufPath, "/fixture/unsaved-draft.gguf")
    }

    @MainActor
    func testEqualRevisionStillRejectsConflictingOrUncorrelatedReplies() async throws {
        enum Fault: CaseIterable {
            case lowerRevision, changedSHA, invalidated, missingReceipt, mismatchedReceipt
            case wrongRequest, wrongGeneration, wrongPayloadRequest, wrongCommand, falseLoadVerified
        }
        let asset = try ScarecrowGGUFSelectionWire.asset(ComponentWireBridge.asset())
        let receipt = ScarecrowGGUFLoadReceipt(ownerID: "fixture-owner", assetSHA256: asset.sha256,
                                              runtime: "fixture", synthetic: true)
        let selection = ScarecrowGGUFSelection(revision: 1, asset: asset, receipt: receipt, invalidated: false)
        for verify in [false, true] {
            for fault in Fault.allCases where verify || fault != .missingReceipt {
                let bridge = ComponentWireBridge()
                let client = ScarecrowBridgeGGUFSelectionClient(bridge: bridge)
                var result: Result<ScarecrowGGUFSelection, Error>?
                if verify { _ = client.verify(selection: selection, progress: { _ in }) { result = $0 } }
                else { _ = client.save(asset: asset, expectedRevision: 1) { result = $0 } }
                await drain()
                let noReceipt = fault == .missingReceipt || fault == .invalidated
                bridge.reply(0, revision: fault == .lowerRevision ? 0 : 1,
                    wrongRequest: fault == .wrongRequest, wrongGeneration: fault == .wrongGeneration,
                    asset: ComponentWireBridge.asset(sha: fault == .changedSHA ? String(repeating: "b", count: 64) : asset.sha256),
                    receipt: noReceipt ? nil : ComponentWireBridge.receipt(sha: fault == .mismatchedReceipt || fault == .changedSHA ? String(repeating: "b", count: 64) : asset.sha256),
                    invalidated: fault == .invalidated,
                    loadVerified: !noReceipt && fault != .falseLoadVerified,
                    wrongPayloadRequest: fault == .wrongPayloadRequest, wrongCommand: fault == .wrongCommand)
                await drain()
                guard case .failure? = result else { XCTFail("Accepted \(fault), verify=\(verify)"); continue }
            }
        }
    }

    @MainActor
    func testRejectedVerifyPreservesReferenceAndDraftWithoutLoadEvidence() async throws {
        for mismatched in [false, true] {
            let bridge = ComponentWireBridge()
            let client = ScarecrowBridgeGGUFSelectionClient(bridge: bridge)
            let model = ScarecrowModelsViewModel(client: ScarecrowComponentClient { _, _ in {} },
                                                 selectionClient: client, draftStorage: nil)
            model.ggufPath = "/fixture/retained-draft.gguf"
            model.reloadSelection(); await drain()
            bridge.reply(0, revision: 1, asset: ComponentWireBridge.asset(),
                         receipt: ComponentWireBridge.receipt(), loadVerified: true)
            await drain()
            model.verifyGGUF(); await drain()
            bridge.reply(1, revision: 1, asset: ComponentWireBridge.asset(),
                receipt: mismatched ? ComponentWireBridge.receipt(sha: String(repeating: "b", count: 64)) : nil,
                loadVerified: mismatched)
            await drain()
            XCTAssertEqual(model.selectedGGUF?.revision, 1)
            XCTAssertEqual(model.selectedGGUF?.asset?.path, "/fixture.gguf")
            XCTAssertNil(model.selectedGGUF?.receipt)
            XCTAssertTrue(model.selectedGGUF?.invalidated == true)
            XCTAssertFalse(model.selectionBusy)
            XCTAssertEqual(model.ggufPath, "/fixture/retained-draft.gguf")
        }
    }

    func testPythonAssetSchemaAndSyntheticReceiptTruth() throws {
        let asset: [String: Any] = ["path": "/fixture.gguf", "sha256": String(repeating: "a", count: 64), "size": 132,
            "metadata": ["architecture": "gemma4", "tensor_count": 1, "name": NSNull(), "license": NSNull(), "quantization": 2]]
        XCTAssertEqual(try ScarecrowGGUFSelectionWire.asset(asset).quantization, "2")
        var bad = asset; bad["size"] = true
        XCTAssertThrowsError(try ScarecrowGGUFSelectionWire.asset(bad))
        let receipt: [String: Any] = ["owner_id": "fixture", "asset_sha256": String(repeating: "a", count: 64), "runtime": "fixture", "synthetic": true]
        let payload: [String: Any] = ["selection": ["revision": 1, "asset": asset, "receipt": receipt, "invalidated": false],
            "load_verified": true, "applies_to": "next_summary_admission"]
        XCTAssertTrue(try ScarecrowGGUFSelectionWire.selection(payload).receipt?.synthetic == true)
    }
}


@MainActor
private final class ComponentSocketFixture: ScarecrowBridgeTransport {
    private var frames: [Data] = []
    private var closed = false
    private(set) var commandCount = 0
    func write(_ data: Data) throws {
        let frame = try JSONSerialization.jsonObject(with: data) as! [String: Any]
        if frame["type"] as? String == "hello" {
            frames.append(try JSONSerialization.data(withJSONObject: ["type": "hello_ack",
                "protocol": "scarecrow.native.bridge", "version": 1, "owner_token": "fixture-owner",
                "capabilities": ["component_settings_v1"]]))
        } else if let command = frame["command"] as? String,
                  ["component_settings", "component_clear"].contains(command) {
            commandCount += 1
            let payload = frame["payload"] as! [String: Any]
            let id = frame["request_id"] as! String
            var response: [String: Any] = ["type": "response", "protocol": "scarecrow.native.bridge", "version": 1,
                "request_id": "wrong-request", "command": command, "ok": true, "state": "idle",
                "payload": ["request_id": id, "generation": payload["generation"]!,
                    "selection": ["revision": command == "component_clear" ? 8 : 7, "asset": NSNull(), "receipt": NSNull(), "invalidated": false],
                    "load_verified": false, "applies_to": "next_summary_admission"]]
            frames.append(try JSONSerialization.data(withJSONObject: response))
            response["request_id"] = id
            frames.append(try JSONSerialization.data(withJSONObject: response))
        }
    }
    func readFrame(timeout: TimeInterval) async throws -> Data? {
        try await Task.sleep(for: .milliseconds(1))
        if closed { throw ScarecrowBridgeClientError.unavailable("fixture closed") }
        return frames.isEmpty ? nil : frames.removeFirst()
    }
    func close() { closed = true }
}
