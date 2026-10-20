import Foundation
import ScarecrowShared
import XCTest
@testable import ScarecrowMac

/// Actual client hello/awaiter/parser and actual VM; every transport/child/permission is injected.
@MainActor
final class ScarecrowCaptureColdStartRoutingTests: XCTestCase {
    func testColdHelloProductionShapedGenerationZeroSnapshotsBecomeReady() async throws {
        for (mode, detailed) in [("all", false), ("all", true), ("include", true)] {
            let fixture = Fixture(reply: .valid, mode: mode, detailed: detailed)
            defer { fixture.cleanup() }
            try await fixture.connectAndSettle()
            XCTAssertEqual(fixture.model.connectionState, .connected)
            XCTAssertEqual(fixture.model.captureSnapshot?.preferences?.schemaVersion, 1)
            XCTAssertEqual(fixture.model.captureSnapshot?.preferences?.revision, 0)
            XCTAssertEqual(fixture.model.captureGenerationFloor, 0)
            XCTAssertEqual(fixture.model.desiredRoutingMode.rawValue, mode)
            XCTAssertEqual(fixture.model.selectedCaptureApps(mode: .include), [])
            XCTAssertTrue(fixture.model.canStart)
            XCTAssertFalse(fixture.model.captureRefreshRequired)
            XCTAssertEqual(fixture.snapshotRequests.count, 1)
            XCTAssertTrue(fixture.trace.firstIndex(of: "connected")! < fixture.trace.firstIndex(of: "capabilities")!)
            XCTAssertTrue(fixture.trace.firstIndex(of: "capabilities")! < fixture.trace.firstIndex(of: "write:capture_snapshot")!)
            XCTAssertFalse(fixture.transport.commands.contains { ["start", "capture_preferences_update"].contains($0["command"] as? String ?? "") })
            fixture.report("immediate-\(mode)-details-\(detailed)")
        }
    }

    func testColdMatchingReplyDuringWillSendIsStagedBeforeSendReturns() async throws {
        let fixture = Fixture(reply: .inline)
        defer { fixture.cleanup() }
        try await fixture.connectAndSettle()
        XCTAssertTrue(fixture.sawCaptureRequestBeforeWrite)
        XCTAssertTrue(fixture.sawStagedReplyDuringWrite)
        XCTAssertTrue(fixture.model.canStart)
        XCTAssertEqual(fixture.snapshotRequests.count, 1)
        XCTAssertEqual(fixture.model.captureSnapshot?.captureGeneration, 0)
        fixture.report("inline-owned-reply")
    }

    func testColdUnownedAndDuplicateIDsCannotPoisonGenerationOrPreferences() async throws {
        let fixture = Fixture(reply: .held, responseTimeout: 1)
        defer { fixture.cleanup() }
        await fixture.model.connect()
        try await fixture.wait { fixture.snapshotRequests.count == 1 }
        let request = try XCTUnwrap(fixture.snapshotRequests.first)
        let wrong = try fixture.response(request, id: "unowned-synthetic", revision: 999, generation: 999)
        try fixture.client.consume(wrong)
        XCTAssertNil(fixture.model.captureSnapshot)
        XCTAssertNil(fixture.model.captureGenerationFloor)
        XCTAssertFalse(fixture.model.canStart)
        let owned = try fixture.response(request)
        try fixture.client.consume(owned)
        try await fixture.wait { fixture.model.automaticMetadataRefreshTask == nil }
        XCTAssertTrue(fixture.model.canStart)
        XCTAssertEqual(fixture.model.captureGenerationFloor, 0)
        try fixture.client.consume(try fixture.response(request, revision: 999, generation: 999))
        XCTAssertEqual(fixture.model.captureGenerationFloor, 0)
        XCTAssertEqual(fixture.model.captureSnapshot?.preferences?.revision, 0)
        fixture.report("unowned-owned-duplicate")
    }

    func testColdMalformedSnapshotIsRejectedRatherThanFalselyReady() async throws {
        let fixture = Fixture(reply: .malformed)
        defer { fixture.cleanup() }
        await fixture.model.connect()
        try await fixture.wait {
            if case .degraded = fixture.model.connectionState { return true }
            return false
        }
        XCTAssertNil(fixture.model.captureSnapshot)
        XCTAssertFalse(fixture.model.canStart)
        XCTAssertEqual(fixture.snapshotRequests.count, 1)
        fixture.report("malformed-schema")
    }

    func testColdFreshReadWithOlderRevisionCannotRepaintAdoptedGenerationZero() async throws {
        let fixture = Fixture(reply: .valid, revision: 7)
        defer { fixture.cleanup() }
        try await fixture.connectAndSettle()
        fixture.replyMode = .held
        fixture.model.requestCaptureSnapshot()
        try await fixture.wait { fixture.snapshotRequests.count == 2 }
        fixture.transport.deliver(try fixture.response(try XCTUnwrap(fixture.snapshotRequests.last), revision: 6))
        try await fixture.wait { fixture.model.automaticMetadataRefreshTask == nil }
        XCTAssertEqual(fixture.model.captureSnapshot?.preferences?.revision, 7)
        XCTAssertEqual(fixture.model.captureGenerationFloor, 0)
        XCTAssertTrue(fixture.model.captureRefreshRequired)
        XCTAssertFalse(fixture.model.canStart)
        fixture.report("stale-revision")
    }

    func testColdTransientBusyDoesNotStrandReadinessWithoutFreshRequest() async throws {
        let fixture = Fixture(reply: .busyOnce)
        defer { fixture.cleanup() }
        try await fixture.connectAndSettle()
        XCTAssertEqual(fixture.model.connectionState, .connected)
        XCTAssertFalse(fixture.transport.commands.contains { $0["command"] as? String == "start" })
        fixture.report("first-busy")
        XCTAssertEqual(fixture.snapshotRequests.count, 2)
        XCTAssertGreaterThanOrEqual(fixture.snapshotWriteTimes[0].duration(to: fixture.snapshotWriteTimes[1]), .seconds(2))
        XCTAssertEqual(fixture.snapshotDeadlines[0], fixture.snapshotDeadlines[1])
        XCTAssertFalse(fixture.model.isLoadingCapturePreferences)
        XCTAssertTrue(fixture.model.canStart, "A fresh authoritative response should settle cold readiness without requiring owner Refresh")
    }

    func testColdTimedOutReplyRemainsFencedAndFreshRequestSettlesReadiness() async throws {
        let fixture = Fixture(reply: .heldOnce, responseTimeout: 2)
        defer { fixture.cleanup() }
        try await fixture.connectAndSettle()
        let old = try XCTUnwrap(fixture.snapshotRequests.first)
        try fixture.client.consume(try fixture.response(old, revision: 999, generation: 999))
        XCTAssertNotEqual(fixture.model.captureSnapshot?.preferences?.revision, 999)
        XCTAssertNotEqual(fixture.model.captureGenerationFloor, 999)
        fixture.report("timeout-then-late-owned-id")
        XCTAssertEqual(fixture.snapshotRequests.count, 2)
        XCTAssertFalse(fixture.model.isLoadingCapturePreferences)
        XCTAssertTrue(fixture.model.canStart, "Fresh readback should settle readiness while the expired reply remains rejected")
    }

    func testColdRepeatedTypedFailuresExhaustAfterExactlyTwoReads() async throws {
        for mode in [ReplyMode.busyAlways, .held] {
            let fixture = Fixture(reply: mode, responseTimeout: 0.03)
            defer { fixture.cleanup() }
            try await fixture.connectAndSettle()
            XCTAssertEqual(fixture.snapshotRequests.count, 2)
            XCTAssertFalse(fixture.model.isLoadingCapturePreferences)
            XCTAssertFalse(fixture.model.canStart)
            XCTAssertTrue(fixture.model.captureRefreshRequired)
            XCTAssertFalse(fixture.model.pendingCaptureRead)
            XCTAssertEqual(fixture.model.captureBootstrap?.attempts, 2)
            XCTAssertFalse(fixture.model.captureBootstrap?.retryAvailable ?? true)
            XCTAssertEqual(fixture.snapshotDeadlines[0], fixture.snapshotDeadlines[1])
            XCTAssertFalse(fixture.transport.commands.contains { ["start", "capture_preferences_update"].contains($0["command"] as? String ?? "") })
        }
    }

    func testColdTerminalFailureReachesDiskBeforeExplicitFlush() async throws {
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        let sink = try ScarecrowFileLogSink(directory: directory)
        ScarecrowLog.shared.replaceSinks([sink])
        defer {
            ScarecrowLog.shared.replaceSinks([])
            try? FileManager.default.removeItem(at: directory)
        }
        let fixture = Fixture(reply: .busyAlways)
        defer { fixture.cleanup() }
        try await fixture.connectAndSettle()
        XCTAssertEqual(fixture.snapshotRequests.count, 2)
        XCTAssertFalse(fixture.model.canStart)
        // Read while the sink is alive, without flushing buffered INFO records.
        let contents = try String(contentsOf: sink.fileURL, encoding: .utf8)
        XCTAssertTrue(contents.contains("capture_bootstrap phase=terminal attempt=2 reason=exhausted"))
        XCTAssertFalse(contents.contains("operation is active"))
        XCTAssertFalse(contents.contains("synthetic-cold"))
    }

    func testColdRecoveryIsLoadingAndOwnsNoCommandDuringBackoff() async throws {
        let fixture = Fixture(reply: .busyOnce)
        defer { fixture.cleanup() }
        await fixture.model.connect()
        try await fixture.waitForBackoff()
        XCTAssertTrue(fixture.model.isLoadingCapturePreferences)
        XCTAssertTrue(fixture.model.captureRoutingStartNotice?.contains("Checking") == true)
        XCTAssertNil(fixture.model.captureRequest)
        XCTAssertFalse(fixture.model.automaticMetadataCommandInFlight)
        XCTAssertFalse(fixture.model.canStart)
        let deadline = try XCTUnwrap(fixture.model.captureBootstrap?.deadline)
        XCTAssertGreaterThan(deadline, fixture.snapshotWriteTimes[0].advanced(by: .seconds(7)))
        XCTAssertLessThanOrEqual(deadline, fixture.snapshotWriteTimes[0].advanced(by: .seconds(8)))
        try await fixture.wait { fixture.model.automaticMetadataRefreshTask == nil }
        XCTAssertTrue(fixture.model.canStart)
        XCTAssertFalse(fixture.model.isLoadingCapturePreferences)
        XCTAssertEqual(fixture.snapshotRequests.count, 2)
        XCTAssertEqual(fixture.model.captureBootstrap?.deadline, deadline)
    }

    func testColdRecoveryAbortChecksDisconnectEpochCancellationLeaseAndDeadline() async throws {
        for abort in ["disconnect", "epoch", "cancel", "lease", "deadline"] {
            let fixture = Fixture(reply: .busyOnce)
            defer { fixture.cleanup() }
            await fixture.model.connect()
            try await fixture.waitForBackoff()
            switch abort {
            case "disconnect": fixture.client.disconnect()
            case "epoch": fixture.model.resetCaptureControls()
            case "cancel": fixture.model.automaticMetadataRefreshTask?.cancel()
            case "lease": fixture.model.startLifecycleLeaseActive = true
            default:
                fixture.model.captureBootstrap = .init(epoch: fixture.model.captureEpoch, deadline: ContinuousClock.now)
            }
            try await fixture.wait { fixture.model.automaticMetadataRefreshTask == nil }
            XCTAssertEqual(fixture.snapshotRequests.count, 1, abort)
            XCTAssertFalse(fixture.model.isLoadingCapturePreferences, abort)
            XCTAssertFalse(fixture.model.canStart, abort)
            XCTAssertFalse(fixture.transport.commands.contains { $0["command"] as? String == "start" }, abort)
        }
    }

    func testColdPermanentFailureMissingOrRevisionlessReadbackDoesNotRetry() async throws {
        for mode in [ReplyMode.permanentFailure, .missingPreferences, .revisionless] {
            let fixture = Fixture(reply: mode)
            defer { fixture.cleanup() }
            try await fixture.connectAndSettle()
            XCTAssertEqual(fixture.snapshotRequests.count, 1)
            XCTAssertFalse(fixture.model.isLoadingCapturePreferences)
            XCTAssertFalse(fixture.model.canStart)
            XCTAssertFalse(fixture.model.pendingCaptureRead)
        }
    }

    func testColdBackoffPreservesExplicitRoutingDraftThroughItsFreshCAS() async throws {
        let fixture = Fixture(reply: .busyOnce)
        defer { fixture.cleanup() }
        await fixture.model.connect()
        try await fixture.waitForBackoff()
        fixture.model.selectRoutingMode(.include)
        XCTAssertEqual(fixture.model.captureIntent.routingMode, .include)
        XCTAssertEqual(fixture.model.queuedCaptureEdit?.routingMode, .include)
        try await fixture.wait { fixture.model.automaticMetadataRefreshTask == nil }
        XCTAssertEqual(fixture.snapshotRequests.count, 2)
        XCTAssertEqual(fixture.model.desiredRoutingMode, .include)
        XCTAssertEqual(fixture.model.selectedCaptureApps(mode: .include), [])
        XCTAssertNil(fixture.model.queuedCaptureEdit)
        XCTAssertEqual(fixture.transport.commands.filter { $0["command"] as? String == "capture_preferences_update" }.count, 1)
        XCTAssertFalse(fixture.transport.commands.contains { $0["command"] as? String == "start" })
    }

    /// Verbatim reply from a real idle Python bridge worker (2026-10-17) to the
    /// app's own capture_snapshot frame. Synthetic fixtures above never covered
    /// what the production owner actually emits (extra diagnostics, unavailable
    /// inventory, unsupported routing); this one must stay startable.
    static let realIdleBridgeReply = #"{"command":"capture_snapshot","ok":true,"payload":{"active_device_id":null,"capture_generation":0,"gain":{"mic":{"applied":1.0,"desired":1.0,"error":null,"state":"applied"},"sys":{"applied":1.0,"desired":1.0,"error":null,"state":"applied"}},"inventory":{"apps":[],"availability":"unavailable","diagnostics":[],"error":"app inventory provider unavailable","generation":0,"identity_matching":"exact_bundle_id; shared helpers are separate identities","revision":0},"mute":{"mic":{"applied":false,"desired":false,"error":null,"state":"pending"},"sys":{"applied":false,"desired":false,"error":null,"state":"pending"}},"paused":false,"preferences":{"exclude_bundle_ids":[],"include_bundle_ids":[],"mic_gain":"normal","revision":2,"routing_mode":"include","schema_version":1,"sys_gain":"normal"},"recording":false,"routing":{"applied":null,"binding":{"state":"unavailable"},"desired":{"exclude_bundle_ids":[],"include_bundle_ids":[],"routing_mode":"include"},"error":"routing capability receipts unavailable","receipt":null,"state":"unsupported","timing":{"availability":"unavailable","unknown_reason":"source clock receipts unavailable"}},"routing_details_version":1},"protocol":"scarecrow.native.bridge","request_id":"r1","state":"idle","type":"response","version":1}"#

    func testRealIdleBridgeReplyParsesAndUnblocksStart() async throws {
        let event = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(Self.realIdleBridgeReply.utf8)))
        let snapshot = try XCTUnwrap(event.captureSnapshot, "Production idle reply must pass ScarecrowCaptureWire.validate")
        XCTAssertEqual(event.success, true)
        XCTAssertEqual(snapshot.preferences?.schemaVersion, 1)
        XCTAssertEqual(snapshot.preferences?.revision, 2)
        XCTAssertEqual(snapshot.routing?.state, "unsupported")
        let fixture = Fixture(reply: .valid, mode: "include", detailed: true)
        defer { fixture.cleanup() }
        try await fixture.connectAndSettle()
        XCTAssertTrue(fixture.model.supportsCapturePreferences)
        fixture.model.captureSnapshot = snapshot
        XCTAssertTrue(fixture.model.canEditCapturePreferences)
        XCTAssertNil(fixture.model.captureRoutingStartNotice)
        XCTAssertTrue(fixture.model.canStart)
    }

    /// REAL-ROUTE M5: the tap carries parent plus helper ids, but the wire publishes the pick.
    func testHelperGroupedActiveReplyPublishesTheTopLevelPickAndRejectsAnUncollapsedReadback() throws {
        let parent = RoutingPickerPayload.parent, helper = RoutingPickerPayload.helper
        let applied = try RoutingPickerPayload.snapshot(state: "active")
        XCTAssertEqual(applied.routing?.applied?.includeBundleIDs, [parent])
        XCTAssertEqual(applied.routing?.applied?.includeBundleIDs, applied.preferences?.includeBundleIDs)
        XCTAssertEqual(applied.inventory?.apps?.first?.helperBundleIDs, [helper])
        XCTAssertEqual(applied.inventory?.apps?.first?.name, "Slack")
        // A readback that still lists the helper is not the saved selection: refuse the frame.
        XCTAssertThrowsError(try RoutingPickerPayload.snapshot(state: "active", applied: [parent, helper]))
        XCTAssertNotNil(try RoutingPickerPayload.snapshot(mode: "exclude", state: "active"))
        var tooMany = RoutingPickerPayload.slackRow
        tooMany["helper_bundle_ids"] = (0...256).map { "com.example.helper\($0)" }
        XCTAssertThrowsError(try RoutingPickerPayload.snapshot(state: "pending", apps: [tooMany]))
        tooMany["helper_bundle_ids"] = [String(repeating: "h", count: 256)]
        XCTAssertThrowsError(try RoutingPickerPayload.snapshot(state: "pending", apps: [tooMany]))
        tooMany["helper_bundle_ids"] = [helper]
        tooMany["name"] = String(repeating: "n", count: 256)
        XCTAssertThrowsError(try RoutingPickerPayload.snapshot(state: "pending", apps: [tooMany]))
        // An older recorder's rows (no name, no helpers) still decode and read as before.
        let legacy = try RoutingPickerPayload.snapshot(state: "pending", apps: [["bundle_id": "com.old", "running": true, "selectable": true]])
        XCTAssertNil(legacy.inventory?.apps?.first?.helperBundleIDs)
        XCTAssertEqual(legacy.inventory?.apps?.first?.displayName, "com.old")
    }

    private enum ReplyMode { case valid, inline, held, heldOnce, busyOnce, busyAlways, permanentFailure, malformed, missingPreferences, revisionless }

    @MainActor
    private final class Fixture {
        let transport = ColdTransport()
        let child = ColdChild()
        let client: ScarecrowBridgeClient
        let model: ScarecrowLocalRecorderViewModel
        var replyMode: ReplyMode
        var mode: String
        let detailed: Bool
        let initialRevision: Int
        var trace: [String] = []
        var snapshotWriteTimes: [ContinuousClock.Instant] = []
        var snapshotDeadlines: [ContinuousClock.Instant?] = []
        var sawCaptureRequestBeforeWrite = false
        var sawStagedReplyDuringWrite = false
        var snapshotRequests: [[String: Any]] { transport.commands.filter { $0["command"] as? String == "capture_snapshot" } }

        init(reply: ReplyMode, mode: String = "all", detailed: Bool = true, revision: Int = 0, responseTimeout: TimeInterval = 0.5) {
            replyMode = reply
            self.mode = mode
            self.detailed = detailed
            initialRevision = revision
            transport.advertisesRoutingDetails = detailed
            let injectedTransport = transport
            let injectedChild = child
            let dependencies = ScarecrowBridgeLifecycleDependencies(
                isExecutable: { _ in true }, endpointExists: { _ in true },
                launch: { _, _, _, _ in injectedChild }, connect: { _ in injectedTransport },
                sleep: { _ in await Task.yield() })
            client = ScarecrowBridgeClient(socketPath: "/synthetic-cold-unused.sock", bridgeCommand: ["synthetic"],
                environment: [:], maximumRestarts: 0, heartbeatInterval: 3600, responseTimeout: responseTimeout,
                ownerToken: "synthetic-cold", dependencies: dependencies)
            model = ScarecrowLocalRecorderViewModel(bridge: client, microphonePermission: CaptureFakePermission())
            let applyConnection = client.onConnectionState
            client.onConnectionState = { [weak self] state in
                if state == .connected { self?.trace.append("connected") }
                applyConnection?(state)
            }
            let applyEvent = client.onEvent
            client.onEvent = { [weak self] event in
                self?.trace.append(event.name == "capabilities" ? "capabilities" : "event:\(event.responseCommand ?? event.name)")
                applyEvent?(event)
            }
            transport.onCommand = { [weak self] request in self?.sent(request) }
        }

        func connectAndSettle() async throws {
            await model.connect()
            try await wait { !self.snapshotRequests.isEmpty }
            try await wait { self.model.automaticMetadataRefreshTask == nil }
        }

        func sent(_ request: [String: Any]) {
            let command = request["command"] as? String ?? "unknown"
            trace.append("write:\(command)")
            do {
                if command == "input_devices" {
                    transport.deliver(try response(request, payload: ["devices": [], "active_device_id": NSNull()]))
                    return
                }
                if command == "capture_preferences_update" {
                    let changes = (request["payload"] as? [String: Any])?["changes"] as? [String: Any]
                    mode = changes?["routing_mode"] as? String ?? mode
                    transport.deliver(try response(request, revision: initialRevision + 1))
                    return
                }
                guard command == "capture_snapshot" else { return }
                snapshotWriteTimes.append(ContinuousClock.now)
                snapshotDeadlines.append(model.captureBootstrap?.deadline)
                sawCaptureRequestBeforeWrite = model.captureRequest?.command == command && model.captureRequest?.epoch == model.captureEpoch
                switch replyMode {
                case .held: break
                case .heldOnce where snapshotRequests.count == 1: break
                case .busyOnce where snapshotRequests.count == 1:
                    transport.deliver(try response(request, ok: false, payload: [:]))
                case .busyAlways:
                    transport.deliver(try response(request, ok: false, payload: [:]))
                case .permanentFailure:
                    transport.deliver(try response(request, ok: false, payload: [:], errorCode: "invalid_request"))
                case .missingPreferences:
                    transport.deliver(try response(request, payload: ["recording": false, "capture_generation": 0]))
                case .revisionless:
                    transport.deliver(try response(request, payload: ["preferences": ["schema_version": 1, "routing_mode": "all"]]))
                case .malformed:
                    transport.deliver(try response(request, payload: ["preferences": ["schema_version": 2, "revision": 7]]))
                case .inline:
                    try client.consume(response(request))
                    sawStagedReplyDuringWrite = model.captureRequest?.stagedEvent?.requestID == request["request_id"] as? String
                default: transport.deliver(try response(request))
                }
            } catch { XCTFail("Synthetic cold reply failed to encode/consume: \(error)") }
        }

        func response(_ request: [String: Any], id: String? = nil, revision: Int? = nil,
                      generation: Int = 0, ok: Bool = true, payload: [String: Any]? = nil, errorCode: String = "busy") throws -> Data {
            var frame: [String: Any] = [
                "protocol": "scarecrow.native.bridge", "version": 1, "type": "response",
                "command": request["command"] as? String ?? "missing", "request_id": id ?? (request["request_id"] as? String ?? "missing"),
                "ok": ok, "state": "idle", "payload": payload ?? productionPayload(revision: revision ?? initialRevision, generation: generation),
            ]
            if !ok {
                frame["error_code"] = errorCode
                frame["error"] = errorCode == "busy" ? "operation is active" : "request rejected"
            }
            return try JSONSerialization.data(withJSONObject: frame)
        }

        /// Matches the observed scratch-Python idle shape; also exercises negotiated details-v1.
        func productionPayload(revision: Int, generation: Int) -> [String: Any] {
            let selection: [String: Any] = ["routing_mode": mode, "include_bundle_ids": [], "exclude_bundle_ids": []]
            let gain: [String: Any] = ["state": "applied", "desired": 1.0, "applied": 1.0, "error": NSNull()]
            let mute: [String: Any] = ["state": "pending", "desired": false, "applied": false, "error": NSNull()]
            var result: [String: Any] = [
                "preferences": selection.merging(["schema_version": 1, "revision": revision, "mic_gain": "normal", "sys_gain": "normal"]) { _, new in new },
                "inventory": ["availability": "unavailable", "revision": 0, "generation": 0, "apps": [], "error": "app inventory provider unavailable", "diagnostics": [],
                              "identity_matching": "exact_bundle_id; shared helpers are separate identities"],
                "recording": false, "paused": false, "capture_generation": generation, "active_device_id": NSNull(),
                "gain": ["mic": gain, "sys": gain], "mute": ["mic": mute, "sys": mute],
                "routing": ["desired": selection, "applied": NSNull(), "state": "unsupported", "error": "routing capability receipts unavailable",
                            "timing": ["availability": "unavailable", "unknown_reason": "source clock receipts unavailable"]],
            ]
            if detailed {
                result["routing_details_version"] = 1
                var routing = result["routing"] as! [String: Any]
                routing["receipt"] = NSNull()
                routing["binding"] = ["state": "unavailable"]
                result["routing"] = routing
            }
            return result
        }

        func waitForBackoff() async throws {
            try await wait { self.model.isLoadingCapturePreferences && self.model.captureBootstrap?.retryAvailable == false
                && self.model.captureRequest == nil && !self.model.automaticMetadataCommandInFlight }
        }

        func report(_ scenario: String) {
            print("COLD_ROUTING_TRACE scenario=\(scenario) sequence=\(trace) snapshot_requests=\(snapshotRequests.count) connected=\(model.connectionState == .connected) schema=\(model.captureSnapshot?.preferences?.schemaVersion as Any) revision=\(model.captureSnapshot?.preferences?.revision as Any) generation=\(model.captureGenerationFloor as Any) refresh_required=\(model.captureRefreshRequired) can_start=\(model.canStart)")
        }

        func cleanup() {
            client.disconnect()
            transport.close()
            model.automaticMetadataRefreshTask?.cancel()
        }

        func wait(_ condition: () -> Bool, file: StaticString = #filePath, line: UInt = #line) async throws {
            let deadline = Date().addingTimeInterval(10)
            while !condition(), Date() < deadline { try await Task.sleep(for: .milliseconds(2)) }
            guard condition() else {
                report("bounded-wait-timeout")
                XCTFail("Cold fixture did not reach expected state within 10s", file: file, line: line)
                throw WaitFailure.timeout
            }
        }
    }

    private enum WaitFailure: Error { case timeout }
}

@MainActor
private final class ColdTransport: ScarecrowBridgeTransport {
    var commands: [[String: Any]] = []
    var onCommand: (([String: Any]) -> Void)?
    var advertisesRoutingDetails = true
    private var sentHello = false
    private var closed = false
    private var heldRead: CheckedContinuation<Data?, Never>?
    private var frames: [Data] = []

    func write(_ data: Data) throws {
        let object = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
        if object["type"] as? String == "command" { commands.append(object); onCommand?(object) }
    }
    func readFrame(timeout: TimeInterval) async throws -> Data? {
        if closed { return nil }
        if !sentHello {
            sentHello = true
            var capabilities = ["commands", "events", "audio_controls", "capture_snapshot", "capture_preferences", "capture_preferences_update", "capture_inventory", "input_devices"]
            if advertisesRoutingDetails { capabilities.append("capture_routing_details_v1") }
            return try JSONSerialization.data(withJSONObject: ["protocol": "scarecrow.native.bridge", "version": 1,
                "type": "hello_ack", "owner_token": "synthetic-cold", "capabilities": capabilities])
        }
        if !frames.isEmpty { return frames.removeFirst() }
        return await withCheckedContinuation { heldRead = $0 }
    }
    func deliver(_ data: Data) {
        if let read = heldRead { heldRead = nil; read.resume(returning: data) }
        else { frames.append(data) }
    }
    func close() {
        closed = true
        let read = heldRead
        heldRead = nil
        read?.resume(returning: nil)
    }
}

@MainActor
private final class ColdChild: ScarecrowBridgeOwnedChild {
    var isRunning = true
    var exitStatus: Int32? { isRunning ? nil : 0 }
    func terminate() { isRunning = false }
    func forceKill() { isRunning = false }
}
