import Foundation
import XCTest
import ScarecrowShared
@testable import ScarecrowMac

final class ScarecrowBridgeClientTests: XCTestCase {
    private func degraded(
        _ phase: ScarecrowBridgeStartupPhase,
        _ errorKind: ScarecrowBridgeFailureKind,
        exitStatus: Int32? = nil,
        elapsedMilliseconds: Int
    ) -> ScarecrowBridgeConnectionState {
        .degraded(.init(
            phase: phase,
            errorKind: errorKind,
            exitStatus: exitStatus,
            elapsedMilliseconds: elapsedMilliseconds))
    }

    func testHelloUsesExactVersionedProtocol() throws {
        let object = try XCTUnwrap(
            JSONSerialization.jsonObject(with: ScarecrowBridgeFrameParser.hello()) as? [String: Any])
        XCTAssertEqual(object["protocol"] as? String, "scarecrow.native.bridge")
        XCTAssertEqual(object["type"] as? String, "hello")
        XCTAssertEqual(object["versions"] as? [Int], [1])
    }

    func testHeartbeatUsesVersionedPingShape() throws {
        let object = try XCTUnwrap(
            JSONSerialization.jsonObject(with: ScarecrowBridgeFrameParser.heartbeat(requestID: "hb-1")) as? [String: Any])
        XCTAssertEqual(object["protocol"] as? String, "scarecrow.native.bridge")
        XCTAssertEqual(object["version"] as? Int, 1)
        XCTAssertEqual(object["type"] as? String, "heartbeat")
        XCTAssertEqual(object["request_id"] as? String, "hb-1")
    }

    func testPongRequestIDIsExtractedWithoutBecomingAnEvent() throws {
        let requestID = try ScarecrowBridgeFrameParser.pongRequestID(
            from: Data(#"{"type":"pong","request_id":"hb-1"}"#.utf8))
        XCTAssertEqual(requestID, "hb-1")
        XCTAssertNil(try ScarecrowBridgeFrameParser.pongRequestID(
            from: Data(#"{"type":"event","event":"status"}"#.utf8)))
    }

    func testHelloAcknowledgementRequiresExactProtocolAndVersion() {
        XCTAssertTrue(ScarecrowBridgeFrameParser.validatesHelloAcknowledgement(
            Data(#"{"protocol":"scarecrow.native.bridge","version":1,"type":"hello_ack"}"#.utf8)))
        XCTAssertFalse(ScarecrowBridgeFrameParser.validatesHelloAcknowledgement(
            Data(#"{"protocol":"other","version":1,"type":"hello_ack"}"#.utf8)))
        XCTAssertFalse(ScarecrowBridgeFrameParser.validatesHelloAcknowledgement(
            Data(#"{"protocol":"scarecrow.native.bridge","version":2,"type":"hello_ack"}"#.utf8)))
        XCTAssertFalse(ScarecrowBridgeFrameParser.validatesHelloAcknowledgement(Data("not-json".utf8)))
    }

    func testParsesMeterTranscriptAndTypedDecisionEvents() throws {
        let meter = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(#"{"type":"event","event":"meter","state":"recording","payload":{"mic":0.25,"system":0.75,"elapsed":12}}"#.utf8)))
        XCTAssertEqual(meter.state, .recording)
        XCTAssertEqual(meter.micLevel, 0.25)
        XCTAssertEqual(meter.systemLevel, 0.75)
        XCTAssertEqual(meter.elapsed, 12)

        let transcript = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(#"{"type":"event","event":"transcript","state":"recording","payload":{"text":"hello","source":"sys","final":false}}"#.utf8)))
        XCTAssertEqual(transcript.text, "hello")
        XCTAssertEqual(transcript.source, "sys")

        let decision = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(#"{"type":"event","event":"decision_request","state":"processing","payload":{"request_id":"r1","kind":"summary","prompt":"Keep it?","options":["yes","no"],"context":{"summary":"A real summary."}}}"#.utf8)))
        XCTAssertEqual(decision.decision, .init(id: "r1", kind: "summary", prompt: "Keep it?", options: ["yes", "no"], summary: "A real summary."))
        let taskDecision = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(#"{"type":"event","event":"decision_request","state":"processing","payload":{"request_id":"r2","kind":"task","prompt":"Review action items","options":["accept","replace"],"context":{"tasks":["Send recap","Follow up"]}}}"#.utf8)))
        // An older runtime's plain strings still decode, as rows without an owner.
        XCTAssertEqual(taskDecision.decision?.tasks, [.init(text: "Send recap"), .init(text: "Follow up")])
    }

    func testParsesProcessingControlCompletionOutcomes() throws {
        let skipped = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(
            #"{"type":"event","event":"pipeline_finished","state":"stopped","payload":{"success":true,"processing_skipped":true,"discarded":false}}"#.utf8)))
        XCTAssertEqual(skipped.processingSkipped, true)
        XCTAssertEqual(skipped.discarded, false)

        let discarded = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(
            #"{"type":"event","event":"pipeline_finished","state":"discarded","payload":{"success":true,"processing_skipped":false,"discarded":true}}"#.utf8)))
        XCTAssertEqual(discarded.state, .discarded)
        XCTAssertEqual(discarded.processingSkipped, false)
        XCTAssertEqual(discarded.discarded, true)
    }

    func testCommandAndDecisionFramesMatchPythonBridgeShape() throws {
        let command = try XCTUnwrap(JSONSerialization.jsonObject(with: ScarecrowBridgeFrameParser.command("start", payload: ["session_name": "standup"], requestID: "c1")) as? [String: Any])
        XCTAssertEqual(command["command"] as? String, "start")
        XCTAssertEqual((command["payload"] as? [String: String])?["session_name"], "standup")

        let request = ScarecrowBridgeDecisionRequest(id: "d1", kind: "task", prompt: "Assign?", options: [])
        let decision = try XCTUnwrap(JSONSerialization.jsonObject(with: ScarecrowBridgeFrameParser.decision(request, value: "Dave", accepted: true)) as? [String: Any])
        XCTAssertEqual(decision["type"] as? String, "decision")
        XCTAssertEqual(decision["request_id"] as? String, "d1")
        XCTAssertEqual(decision["kind"] as? String, "task")
        XCTAssertEqual(decision["accepted"] as? Bool, true)
    }

    func testStartFrameDecodesMicSpeakerDefaultsAsAnOrderedJSONArray() throws {
        let command = try XCTUnwrap(JSONSerialization.jsonObject(with: ScarecrowBridgeFrameParser.command(
            "start", payload: ["mic_speaker_defaults": #"["Ada Quill","Bo Reyes"]"#], requestID: "start-defaults")) as? [String: Any])
        let payload = try XCTUnwrap(command["payload"] as? [String: Any])
        XCTAssertEqual(payload["mic_speaker_defaults"] as? [String], ["Ada Quill", "Bo Reyes"])
    }

    func testStartFrameRejectsMalformedOrWrongTypeMicSpeakerDefaults() {
        for encoded in ["not-json", #"{"name":"Ada"}"#, #""Ada""#] {
            XCTAssertThrowsError(try ScarecrowBridgeFrameParser.command(
                "start", payload: ["mic_speaker_defaults": encoded], requestID: "invalid-start-defaults"))
        }
    }

    func testDecisionFrameCarriesOptionalFeedbackNote() throws {
        let request = ScarecrowBridgeDecisionRequest(id: "d2", kind: "summary", prompt: "Review", options: [])
        let decision = try XCTUnwrap(JSONSerialization.jsonObject(with: ScarecrowBridgeFrameParser.decision(
            request, value: "edit", accepted: true, note: "Make the conclusion shorter.")) as? [String: Any])
        XCTAssertEqual(decision["note"] as? String, "Make the conclusion shorter.")
        let withoutNote = try XCTUnwrap(JSONSerialization.jsonObject(with: ScarecrowBridgeFrameParser.decision(
            request, value: "accept", accepted: true)) as? [String: Any])
        XCTAssertNil(withoutNote["note"])
    }

    func testAudioControlFramesUseRuntimeNativeBooleanAndIntegerTypes() throws {
        let mute = try XCTUnwrap(JSONSerialization.jsonObject(with: ScarecrowBridgeFrameParser.command(
            "mute", payload: ["source": "mic", "muted": "true"], requestID: "m1")) as? [String: Any])
        XCTAssertEqual((mute["payload"] as? [String: Any])?["muted"] as? Bool, true)
        let input = try XCTUnwrap(JSONSerialization.jsonObject(with: ScarecrowBridgeFrameParser.command(
            "switch_input", payload: ["device_id": "7"], requestID: "i1")) as? [String: Any])
        XCTAssertEqual((input["payload"] as? [String: Any])?["device_id"] as? Int, 7)
    }

    func testNegotiatedCapabilitiesAndInputInventoryResponsesParse() throws {
        let ack = Data(#"{"protocol":"scarecrow.native.bridge","version":1,"type":"hello_ack","capabilities":["commands","events"]}"#.utf8)
        XCTAssertEqual(ScarecrowBridgeFrameParser.capabilities(fromHelloAcknowledgement: ack), ["commands", "events"])
        let event = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(#"{"type":"response","ok":true,"state":"recording","payload":{"devices":[{"id":2,"name":"USB Mic"}],"active_device_id":2}}"#.utf8)))
        XCTAssertEqual(event.name, "input_devices")
        XCTAssertEqual(event.inputDevices, [.init(id: 2, name: "USB Mic")])
        XCTAssertEqual(event.activeInputID, 2)
    }

    func testEmptyInputInventoryResponseClearsStaleDevices() throws {
        let event = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(
            #"{"type":"response","ok":true,"state":"recording","payload":{"devices":[]}}"#.utf8)))
        XCTAssertEqual(event.name, "input_devices")
        XCTAssertEqual(event.inputDevices, [])
    }

    func testUnixSocketAddressLengthIncludesDarwinHeaderAndNullTerminatedPath() throws {
        let pathByteCount = Array("/tmp/scarecrow.sock".utf8CString).count
        let length = ScarecrowBridgeSocketAddress.length(pathByteCount: pathByteCount)
        XCTAssertEqual(Int(try XCTUnwrap(length)), ScarecrowBridgeSocketAddress.headerLength + pathByteCount)
        XCTAssertLessThanOrEqual(Int(try XCTUnwrap(length)), MemoryLayout<sockaddr_un>.size)
        XCTAssertNotNil(ScarecrowBridgeSocketAddress.length(
            pathByteCount: ScarecrowBridgeSocketAddress.pathCapacity))
        XCTAssertNil(ScarecrowBridgeSocketAddress.length(
            pathByteCount: ScarecrowBridgeSocketAddress.pathCapacity + 1))
    }

    func testUnsupportedCommandResponseRemainsPresentableWithoutDisconnectError() throws {
        let event = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(#"{"type":"response","request_id":"c1","ok":false,"state":"recording","error_code":"unavailable","error":"not supported","payload":{}}"#.utf8)))
        XCTAssertEqual(event.name, "command_error")
        XCTAssertEqual(event.errorCode, "unavailable")
        XCTAssertEqual(event.text, "not supported")
        XCTAssertEqual(event.requestID, "c1")
    }

    @MainActor
    func testLifecycleCommandsUseBoundedResponseTimeoutsWithoutWeakeningOrdinaryCommands() {
        XCTAssertGreaterThan(ScarecrowBridgeClient.startResponseTimeout, 32)
        XCTAssertEqual(
            ScarecrowBridgeClient.responseTimeout(for: "start", defaultTimeout: 2),
            ScarecrowBridgeClient.startResponseTimeout)
        XCTAssertEqual(ScarecrowBridgeClient.responseTimeout(for: "pause", defaultTimeout: 2), 10)
        XCTAssertEqual(ScarecrowBridgeClient.responseTimeout(for: "pause", defaultTimeout: 15), 15)
        XCTAssertEqual(ScarecrowBridgeClient.responseTimeout(for: "stop", defaultTimeout: 2), 120)
        XCTAssertEqual(ScarecrowBridgeClient.responseTimeout(for: "stop_without_summary", defaultTimeout: 2), 120)
        XCTAssertEqual(ScarecrowBridgeClient.responseTimeout(for: "start", defaultTimeout: 45), 45)
        XCTAssertEqual(ScarecrowBridgeClient.responseTimeout(for: "stop", defaultTimeout: 180), 180)
    }

    @MainActor
    func testDefaultSocketConnectTimeoutAllowsDelayedAppParentBind() async {
        let rig = BridgeLifecycleRig()
        let bindDelay: TimeInterval = 2.1
        rig.bindAfter = bindDelay
        rig.transports = [BridgeTestTransport(clock: rig.clock, frames: [BridgeLifecycleRig.ack])]
        let client = rig.makeClient(socketConnectTimeout: ScarecrowBridgeClient.defaultSocketConnectTimeout)

        let states = await terminalStates(from: client)
        let elapsed = rig.clock.value.timeIntervalSince1970 - 1_000

        XCTAssertTrue(states.contains(.connected), "a bind just beyond the old two-second budget must connect")
        XCTAssertGreaterThanOrEqual(elapsed, bindDelay)
        XCTAssertLessThan(elapsed, ScarecrowBridgeClient.defaultSocketConnectTimeout)
        XCTAssertFalse(states.contains {
            if case .degraded(let diagnostic) = $0 {
                return diagnostic.errorKind == .socketReadinessTimeout
            }
            return false
        })
    }

    @MainActor
    func testDefaultSocketConnectTimeoutStillFailsWhenChildNeverBinds() async {
        let rig = BridgeLifecycleRig()
        let client = rig.makeClient(socketConnectTimeout: ScarecrowBridgeClient.defaultSocketConnectTimeout)

        let states = await terminalStates(from: client)
        let elapsed = rig.clock.value.timeIntervalSince1970 - 1_000

        XCTAssertEqual(states.last, degraded(
            .socketReadiness, .socketReadinessTimeout, elapsedMilliseconds: 5000))
        XCTAssertEqual(elapsed, ScarecrowBridgeClient.defaultSocketConnectTimeout, accuracy: 0.001)
        XCTAssertFalse(states.contains(.connected))
    }

    @MainActor
    func testResponseAwaiterCompletesOnlyAfterMatchingPersistedAcknowledgement() async throws {
        let awaiter = ScarecrowBridgeResponseAwaiter()
        let wait = Task { try await awaiter.wait(requestID: "decision-1", timeout: 1) {} }
        await Task.yield()
        XCTAssertFalse(awaiter.resolve(.init(requestID: "other", succeeded: true, message: nil, errorCode: nil)))
        XCTAssertTrue(awaiter.resolve(.init(requestID: "decision-1", succeeded: true, message: nil, errorCode: nil)))
        try await wait.value
    }

    @MainActor
    func testResponseAwaiterThrowsServerRejection() async {
        let awaiter = ScarecrowBridgeResponseAwaiter()
        let wait = Task { try await awaiter.wait(requestID: "decision-2", timeout: 1) {} }
        await Task.yield()
        XCTAssertTrue(awaiter.resolve(.init(
            requestID: "decision-2", succeeded: false, message: "not persisted", errorCode: "write_failed")))
        do {
            try await wait.value
            XCTFail("server rejection must throw")
        } catch {
            XCTAssertEqual(error as? ScarecrowBridgeClientError, .commandFailed("not persisted", code: "write_failed"))
        }
    }

    @MainActor
    func testResponseAwaiterThrowsAfterFiniteTimeout() async {
        let awaiter = ScarecrowBridgeResponseAwaiter()
        do {
            try await awaiter.wait(requestID: "decision-3", timeout: 0.01) {}
            XCTFail("missing response must time out")
        } catch {
            XCTAssertEqual(error as? ScarecrowBridgeClientError, .responseTimeout)
        }
    }

    @MainActor
    func testResponseAwaiterThrowsWhenDisconnectFailsPendingRequest() async {
        let awaiter = ScarecrowBridgeResponseAwaiter()
        let wait = Task { try await awaiter.wait(requestID: "decision-4", timeout: 1) {} }
        await Task.yield()
        awaiter.failAll(ScarecrowBridgeClientError.unavailable("disconnected"))
        do {
            try await wait.value
            XCTFail("disconnect must fail pending response")
        } catch {
            XCTAssertEqual(error as? ScarecrowBridgeClientError, .unavailable("disconnected"))
        }
    }

    @MainActor
    func testResponseAwaiterRejectsDuplicateRequestIDWithoutReplacingFirstWait() async throws {
        let awaiter = ScarecrowBridgeResponseAwaiter()
        let first = Task { try await awaiter.wait(requestID: "decision-duplicate", timeout: 1) {} }
        await Task.yield()
        do {
            try await awaiter.wait(requestID: "decision-duplicate", timeout: 1) {}
            XCTFail("duplicate request ID must be rejected")
        } catch {
            XCTAssertEqual(error as? ScarecrowBridgeClientError, .commandFailed(
                "A response for this request is already pending."))
        }
        XCTAssertTrue(awaiter.resolve(.init(
            requestID: "decision-duplicate", succeeded: true, message: nil, errorCode: nil)))
        try await first.value
    }

    func testLauncherAndSocketResolutionAreDeterministicAndNeverSystemPython() {
        XCTAssertEqual(
            ScarecrowBridgeConfiguration.launcherCommand(environment: [:], infoLauncher: "/opt/scarecrow/native_bridge_launch.sh"),
            ["/opt/scarecrow/native_bridge_launch.sh"])
        XCTAssertEqual(
            ScarecrowBridgeConfiguration.launcherCommand(
                environment: ["SCARECROW_NATIVE_BRIDGE_LAUNCHER": "/Applications/Scarecrow/bridge"],
                infoLauncher: "/ignored/stamped-launcher"),
            ["/Applications/Scarecrow/bridge"])
        XCTAssertEqual(ScarecrowBridgeConfiguration.launcherCommand(environment: [:], infoLauncher: nil), [])
        XCTAssertEqual(
            ScarecrowBridgeConfiguration.socketPath(environment: [:], applicationSupport: URL(fileURLWithPath: "/support")),
            "/support/Scarecrow/Runtime/native-bridge.sock")
    }

    func testBridgeEnvironmentInjectsRecordingFolderWithoutDiscardingLauncherValues() {
        let environment = ScarecrowBridgeConfiguration.environment(
            byInjectingRecordingsDirectory: URL(fileURLWithPath: "/tmp/recordings/../new-library"),
            into: ["PATH": "/usr/bin", "SCARECROW_BRIDGE_SOCKET": "/tmp/bridge.sock"])
        XCTAssertEqual(environment["SCARECROW_DEFAULT_RECORDINGS_DIR"], "/tmp/new-library")
        XCTAssertEqual(environment["PATH"], "/usr/bin")
        XCTAssertEqual(environment["SCARECROW_BRIDGE_SOCKET"], "/tmp/bridge.sock")
    }


    @MainActor
    func testLauncherUnavailableIsTypedAndDoesNotLaunch() async {
        let rig = BridgeLifecycleRig()
        rig.executable = false
        let client = rig.makeClient()

        let states = await terminalStates(from: client)

        XCTAssertEqual(states, [.connecting, degraded(.launcherValidation, .launcherUnavailable, elapsedMilliseconds: 0)])
        XCTAssertEqual(rig.launchCount, 0)
    }

    @MainActor
    func testChildExitBeforeBindIncludesOnlyAllowlistedExitEvidence() async {
        let rig = BridgeLifecycleRig()
        rig.children = [BridgeTestChild(running: false, exitStatus: 17)]
        let client = rig.makeClient()

        let states = await terminalStates(from: client)

        XCTAssertEqual(states.last, degraded(.socketReadiness, .childExitedBeforeBind, exitStatus: 17, elapsedMilliseconds: 0))
        XCTAssertFalse(states.contains(.connected))
    }

    @MainActor
    func testStaleSocketIsRefusedRatherThanTreatedAsReady() async {
        let rig = BridgeLifecycleRig()
        rig.endpointExists = true
        let client = rig.makeClient()

        let states = await terminalStates(from: client)

        XCTAssertEqual(states.last, degraded(.socketReadiness, .socketRefused, elapsedMilliseconds: 50))
        XCTAssertFalse(states.contains(.connected))
        XCTAssertEqual(rig.children.single?.terminateCount, 1)
    }

    @MainActor
    func testMissingSocketUsesDistinctFiniteReadinessTimeout() async {
        let rig = BridgeLifecycleRig()
        let client = rig.makeClient()

        let states = await terminalStates(from: client)

        XCTAssertEqual(states.last, degraded(.socketReadiness, .socketReadinessTimeout, elapsedMilliseconds: 50))
        XCTAssertFalse(states.contains(.connected))
    }

    @MainActor
    func testConnectedButSilentPeerUsesAcknowledgementDeadlineNotSocketDeadline() async {
        let rig = BridgeLifecycleRig()
        rig.transports = [BridgeTestTransport(clock: rig.clock)]
        let client = rig.makeClient()

        let states = await terminalStates(from: client)

        XCTAssertEqual(states.last, degraded(.acknowledgement, .acknowledgementTimeout, elapsedMilliseconds: 70))
        XCTAssertFalse(states.contains(.connected))
        XCTAssertEqual(rig.transports.single?.writeCount, 1, "hello is written before acknowledgement wait")
    }

    @MainActor
    func testInvalidAcknowledgementNeverPublishesConnected() async {
        let rig = BridgeLifecycleRig()
        rig.transports = [BridgeTestTransport(clock: rig.clock, frames: [Data(#"{"type":"hello_ack","version":99}"#.utf8)])]
        let client = rig.makeClient()

        let states = await terminalStates(from: client)

        XCTAssertEqual(states.last, degraded(.acknowledgement, .acknowledgementInvalid, elapsedMilliseconds: 0))
        XCTAssertFalse(states.contains(.connected))
    }

    @MainActor
    func testStaleEndpointOwnershipAcknowledgementIsRejectedBeforeConnected() async {
        let rig = BridgeLifecycleRig()
        rig.transports = [
            BridgeTestTransport(clock: rig.clock, frames: [Data(#"{"protocol":"scarecrow.native.bridge","version":1,"type":"hello_ack","owner_token":"stale-owner"}"#.utf8)]),
            BridgeTestTransport(clock: rig.clock, frames: [BridgeLifecycleRig.ack]),
        ]
        let client = rig.makeClient()

        let states = await terminalStates(from: client)

        XCTAssertEqual(states.prefix(2), [.connecting, .connected])
        XCTAssertEqual(rig.transports[0].writeCount, 1)
        XCTAssertTrue(rig.transports[0].isClosed)
        XCTAssertEqual(states.last, degraded(.heartbeat, .heartbeatTimeout, elapsedMilliseconds: 71))
    }

    @MainActor
    func testPeerDisconnectBeforeAcknowledgementIsMissingAck() async {
        let rig = BridgeLifecycleRig()
        rig.transports = [BridgeTestTransport(clock: rig.clock, failRead: true)]
        let client = rig.makeClient()

        let states = await terminalStates(from: client)

        XCTAssertEqual(states.last, degraded(.acknowledgement, .acknowledgementMissing, elapsedMilliseconds: 0))
        XCTAssertFalse(states.contains(.connected))
    }

    @MainActor
    func testValidAcknowledgementPrecedesConnectedThenHeartbeatTimeout() async {
        let rig = BridgeLifecycleRig()
        rig.transports = [BridgeTestTransport(clock: rig.clock, frames: [BridgeLifecycleRig.ack])]
        let client = rig.makeClient()

        let states = await terminalStates(from: client)

        XCTAssertEqual(states.prefix(2), [.connecting, .connected])
        XCTAssertEqual(states.last, degraded(.heartbeat, .heartbeatTimeout, elapsedMilliseconds: 61))
        XCTAssertEqual(rig.transports.single?.writeCount, 4, "hello and three cadence heartbeats are written")
    }

    @MainActor
    func testContinuousEventsCannotPostponeScheduledHeartbeatAndMatchingPongKeepsConnectionAlive() async {
        let rig = BridgeLifecycleRig()
        let events = (0..<10).map { index in
            Data(#"{"type":"event","event":"status","state":"recording","payload":{"text":"event \#(index)"}}"#.utf8)
        }
        let transport = BridgeTestTransport(
            clock: rig.clock,
            frames: [BridgeLifecycleRig.ack] + events,
            frameReadInterval: 0.005,
            automaticHeartbeatResponses: 1)
        rig.transports = [transport]
        let client = rig.makeClient()

        let states = await terminalStates(from: client)

        XCTAssertGreaterThan(transport.eventFramesRemainingAtFirstHeartbeat ?? 0, 0)
        XCTAssertGreaterThanOrEqual(
            transport.writeCount, 4,
            "heartbeats continue on cadence while events and the first pong keep liveness current")
        guard case .degraded(let diagnostic) = states.last else {
            return XCTFail("connection should eventually fail after the unacknowledged second heartbeat")
        }
        XCTAssertEqual(diagnostic.phase, .heartbeat)
        XCTAssertEqual(diagnostic.errorKind, .heartbeatTimeout)
    }

    @MainActor
    func testPongDelayedBeyondCadenceDoesNotInterruptHealthyBridge() async {
        XCTAssertEqual(ScarecrowBridgeClient.defaultHeartbeatTimeout, 30)
        let rig = BridgeLifecycleRig()
        let transport = BridgeTestTransport(
            clock: rig.clock,
            frames: [BridgeLifecycleRig.ack],
            automaticHeartbeatResponses: 1,
            heartbeatResponseDelay: 0.035)
        rig.transports = [transport]
        let client = rig.makeClient()

        let states = await terminalStates(from: client)

        guard case .degraded(let diagnostic) = states.last else {
            return XCTFail("connection must eventually fail after the later unacknowledged heartbeat")
        }
        XCTAssertNotEqual(
            diagnostic.elapsedMilliseconds, 40,
            "a pong delayed beyond one send interval is still within the liveness budget")
        XCTAssertGreaterThanOrEqual(
            transport.writeCount, 3,
            "the delayed first pong must keep the bridge alive for a later heartbeat")
        XCTAssertEqual(
            transport.readCount, 9,
            "each finite cadence/liveness deadline should produce one read, without expired-deadline spin")
    }

    @MainActor
    func testTranscriptEventsResetLivenessWhilePongsAreOutstanding() async {
        let rig = BridgeLifecycleRig()
        let events = (0..<4).map { index in
            Data(#"{"type":"event","event":"transcript","state":"recording","payload":{"text":"speech \#(index)"}}"#.utf8)
        }
        let transport = BridgeTestTransport(
            clock: rig.clock,
            frames: [BridgeLifecycleRig.ack] + events,
            frameReadInterval: 0.04)
        rig.transports = [transport]
        let client = rig.makeClient()
        var transcriptCount = 0
        client.onEvent = { event in
            if event.name == "transcript" { transcriptCount += 1 }
        }

        let states = await terminalStates(from: client)

        XCTAssertEqual(transcriptCount, events.count, "valid transcript traffic must refresh liveness")
        XCTAssertGreaterThanOrEqual(
            transport.writeCount, 4,
            "heartbeats continue while transcript frames are delivered")
        XCTAssertTrue(states.contains(.connected))
        guard case .degraded(let diagnostic) = states.last else {
            return XCTFail("finite silence after the transcript stream must eventually time out")
        }
        XCTAssertEqual(diagnostic.phase, .heartbeat)
        XCTAssertEqual(diagnostic.errorKind, .heartbeatTimeout)
    }

    @MainActor
    func testRestartExhaustionReapsEveryChildAndStartsExactReplacementCount() async {
        let rig = BridgeLifecycleRig()
        rig.children = [
            BridgeTestChild(running: false, exitStatus: 17),
            BridgeTestChild(running: false, exitStatus: 23),
        ]
        let client = rig.makeClient(maximumRestarts: 1)

        let states = await terminalStates(from: client)

        XCTAssertEqual(rig.launchCount, 2)
        XCTAssertEqual(rig.children.map(\.terminateCount), [1, 1])
        XCTAssertTrue(rig.children.allSatisfy { !$0.isRunning })
        XCTAssertFalse(states.contains(.connected))
        XCTAssertTrue(states.contains(.restarting(attempt: 1, maximum: 1)))
        XCTAssertEqual(states.last, degraded(.restartExhausted, .childExitedBeforeBind, exitStatus: 23, elapsedMilliseconds: 0))
    }

    @MainActor
    func testRestartExhaustionPreservesLauncherCauseWithoutPublishingConnected() async {
        let rig = BridgeLifecycleRig()
        rig.executable = false
        let client = rig.makeClient(maximumRestarts: 1)

        let states = await terminalStates(from: client)

        XCTAssertEqual(rig.launchCount, 0)
        XCTAssertFalse(states.contains(.connected))
        XCTAssertEqual(states.last, degraded(.restartExhausted, .launcherUnavailable, elapsedMilliseconds: 0))
    }

    @MainActor
    func testRestartExhaustionPreservesAcknowledgementCauseWithoutPublishingConnected() async {
        let rig = BridgeLifecycleRig()
        rig.children = [BridgeTestChild(), BridgeTestChild()]
        rig.transports = [
            BridgeTestTransport(clock: rig.clock, frames: [Data(#"{"type":"hello_ack","version":99}"#.utf8)]),
            BridgeTestTransport(clock: rig.clock, frames: [Data(#"{"type":"hello_ack","version":99}"#.utf8)]),
        ]
        let client = rig.makeClient(maximumRestarts: 1)

        let states = await terminalStates(from: client)

        XCTAssertEqual(rig.launchCount, 2)
        XCTAssertFalse(states.contains(.connected))
        XCTAssertEqual(states.last, degraded(.restartExhausted, .acknowledgementInvalid, elapsedMilliseconds: 0))
    }

    @MainActor
    func testRestartExhaustionPreservesHeartbeatCauseAfterValidAcknowledgement() async {
        let rig = BridgeLifecycleRig()
        rig.children = [BridgeTestChild(), BridgeTestChild()]
        rig.transports = [
            BridgeTestTransport(clock: rig.clock, frames: [BridgeLifecycleRig.ack]),
            BridgeTestTransport(clock: rig.clock, frames: [BridgeLifecycleRig.ack]),
        ]
        let client = rig.makeClient(maximumRestarts: 1)

        let states = await terminalStates(from: client)

        XCTAssertEqual(rig.launchCount, 2)
        XCTAssertEqual(states.filter { $0 == .connected }.count, 2)
        XCTAssertEqual(states.last, degraded(.restartExhausted, .heartbeatTimeout, elapsedMilliseconds: 61))
    }

    @MainActor
    func testRetryReapsFailureStartsOneReplacementAndDisconnectLeavesNoOwnedResource() async {
        let rig = BridgeLifecycleRig()
        rig.children = [BridgeTestChild(), BridgeTestChild()]
        rig.transports = [
            BridgeTestTransport(clock: rig.clock, frames: [Data(#"{"type":"hello_ack","version":99}"#.utf8)]),
            BridgeTestTransport(clock: rig.clock, frames: [BridgeLifecycleRig.ack]),
        ]
        let client = rig.makeClient()
        _ = await terminalStates(from: client)
        let connected = expectation(description: "replacement connected")
        client.onConnectionState = { state in
            if state == .connected {
                client.disconnect()
                connected.fulfill()
            }
        }

        client.disconnect()
        await client.connect()
        await fulfillment(of: [connected], timeout: 1)

        XCTAssertEqual(rig.launchCount, 2)
        XCTAssertEqual(rig.children.map(\.terminateCount), [1, 1])
        XCTAssertTrue(rig.children.allSatisfy { !$0.isRunning })
        XCTAssertTrue(rig.transports.allSatisfy(\.isClosed))
    }

    @MainActor
    func testDiagnosticPresentationIsStrictlyAllowlisted() {
        let diagnostic = ScarecrowBridgeDiagnostic(
            phase: .childLaunch,
            errorKind: .childLaunchFailed,
            exitStatus: 9,
            elapsedMilliseconds: 12)
        let presentation = diagnostic.presentation

        XCTAssertEqual(presentation, "phase=child-launch error=child-launch-failed exit=9 elapsed_ms=12")
        XCTAssertFalse(presentation.contains("TOKEN"))
        XCTAssertFalse(presentation.contains("stderr"))
        XCTAssertFalse(presentation.contains("/Users/"))
    }

    func testStopWithoutSummarySendsExactCommand() throws {
        let command = try XCTUnwrap(JSONSerialization.jsonObject(with: ScarecrowBridgeFrameParser.command("stop_without_summary", payload: [:], requestID: "sws-1")) as? [String: Any])
        XCTAssertEqual(command["command"] as? String, "stop_without_summary")
        XCTAssertEqual(command["request_id"] as? String, "sws-1")
    }

    func testPipelineFinishedParsesSummarySkipped() throws {
        let event = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(
            #"{"type":"event","event":"pipeline_finished","state":"stopped","payload":{"success":true,"summary_skipped":true}}"#.utf8)))
        XCTAssertEqual(event.name, "pipeline_finished")
        XCTAssertEqual(event.success, true)
        XCTAssertEqual(event.summarySkipped, true)

        let regularFinished = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(
            #"{"type":"event","event":"pipeline_finished","state":"stopped","payload":{"success":true}}"#.utf8)))
        XCTAssertNil(regularFinished.summarySkipped)
    }

    func testMeterEventParsesWordCount() throws {
        let event = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(
            #"{"type":"event","event":"meter","state":"recording","payload":{"mic":0.5,"system":0.25,"elapsed":12.0,"word_count":42}}"#.utf8)))
        XCTAssertEqual(event.name, "meter")
        XCTAssertEqual(event.wordCount, 42)
        XCTAssertEqual(event.elapsed, 12.0)
    }

    func testSpeakerRecallResponsePopulatesRecalledHintAndPriorSession() throws {
        let event = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(
            #"{"type":"response","ok":true,"state":"recording","payload":{"hint":"sys:\"Dr. Smith\",Jane","prior_session":"2026-01-08_10-00-00_itn260-week3"}}"#.utf8)))
        XCTAssertEqual(event.name, "speaker_recall")
        XCTAssertEqual(event.recallHint, "sys:\"Dr. Smith\",Jane")
        XCTAssertEqual(event.recallPriorSession, "2026-01-08_10-00-00_itn260-week3")
        XCTAssertEqual(event.success, true)
    }

    func testSpeakerRecallNullFieldsYieldsNoPriorState() throws {
        let event = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(
            #"{"type":"response","ok":true,"state":"recording","payload":{"hint":null,"prior_session":null}}"#.utf8)))
        XCTAssertEqual(event.name, "speaker_recall")
        XCTAssertNil(event.recallHint)
        XCTAssertNil(event.recallPriorSession)
        XCTAssertEqual(event.success, true)
    }

    func testAnnotationSnapshotResponseParsesProjectionRevisionAndSession() throws {
        let event = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(
            #"{"type":"response","ok":true,"state":"recording","payload":{"session_id":"/r/2026-01-08_10-00-00_call","revision":4,"annotations":[{"annotation_id":"A1","command":"note","tag":"NOTE","text":"one","elapsed":12,"source":"mac"},{"annotation_id":"A2","command":"speaker","tag":"SPEAKERS","text":"mic:Dave","elapsed":30,"source":"mac"}]}}"#.utf8)))
        XCTAssertEqual(event.name, "annotation_snapshot")
        XCTAssertEqual(event.annotationRevision, 4)
        XCTAssertEqual(event.annotationSessionID, "/r/2026-01-08_10-00-00_call")
        XCTAssertEqual(event.annotations?.count, 2)
        XCTAssertEqual(event.annotations?.first, .init(
            id: "A1", command: "note", text: "one", elapsed: 12, source: "mac"))
        XCTAssertEqual(event.annotations?.last?.command, "speaker")
    }

    func testEmptyAnnotationSnapshotIsDistinctFromNoSnapshot() throws {
        // An empty projection means "everything was deleted", which must not
        // read the same as a reply that carries no projection at all.
        let empty = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(
            #"{"type":"response","ok":true,"state":"recording","payload":{"session_id":"s","revision":9,"annotations":[]}}"#.utf8)))
        XCTAssertEqual(empty.name, "annotation_snapshot")
        XCTAssertEqual(empty.annotations, [])

        let other = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(
            #"{"type":"response","ok":true,"state":"recording","payload":{}}"#.utf8)))
        XCTAssertEqual(other.name, "command_response")
        XCTAssertNil(other.annotations)
    }

    func testAnnotationSnapshotSkipsRowsWithoutAnAddressableIdentity() throws {
        let event = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(
            #"{"type":"response","ok":true,"payload":{"session_id":"s","revision":1,"annotations":[{"text":"legacy"},{"annotation_id":"A1","command":"note","text":"kept"}]}}"#.utf8)))
        XCTAssertEqual(event.annotations?.map(\.id), ["A1"])
    }

    func testResponseCommandNamesTheReplyInsteadOfItsPayloadShape() throws {
        // A refused command carries no payload, so shape sniffing can only
        // call it an anonymous error. The annotation pane then never learns
        // that its own request failed and stays waiting forever.
        let refused = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(
            #"{"type":"response","command":"annotations","ok":false,"state":"idle","error_code":"invalid-state","error":"nope","request_id":"r1","payload":{}}"#.utf8)))
        XCTAssertEqual(refused.name, "annotation_snapshot")
        XCTAssertEqual(refused.responseCommand, "annotations")
        XCTAssertEqual(refused.success, false)
        XCTAssertEqual(refused.errorCode, "invalid-state")

        // A different command failing the same way stays distinguishable.
        let unrelated = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(
            #"{"type":"response","command":"pause","ok":false,"state":"idle","error_code":"invalid-state","request_id":"r2","payload":{}}"#.utf8)))
        XCTAssertEqual(unrelated.name, "command_error")
        XCTAssertEqual(unrelated.responseCommand, "pause")

        // And a success is named by its command, not by what it happens to carry.
        let recall = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(
            #"{"type":"response","command":"speaker_recall","ok":true,"state":"recording","payload":{"hint":null,"prior_session":null}}"#.utf8)))
        XCTAssertEqual(recall.name, "speaker_recall")
        XCTAssertEqual(recall.responseCommand, "speaker_recall")
    }

    func testResponseWithoutACommandStillFallsBackToPayloadShape() throws {
        // An older recorder sends no command field. Correlation degrades to
        // the previous guess rather than losing the reply entirely.
        let legacy = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(
            #"{"type":"response","ok":true,"state":"recording","payload":{"session_id":"s","revision":2,"annotations":[]}}"#.utf8)))
        XCTAssertEqual(legacy.name, "annotation_snapshot")
        XCTAssertNil(legacy.responseCommand)
    }

    func testEventCarriesTheRecorderWallClockAndSessionAnchor() throws {
        let event = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(
            #"{"type":"event","event":"state","state":"recording","timestamp":1767225600.5,"payload":{"session_id":"/r/live","started_at":1767225000.25,"elapsed":600}}"#.utf8)))
        XCTAssertEqual(event.timestamp?.timeIntervalSince1970 ?? 0, 1767225600.5, accuracy: 0.001)
        XCTAssertEqual(event.sessionStartedAt?.timeIntervalSince1970 ?? 0, 1767225000.25, accuracy: 0.001)

        // An older recorder sends neither, and the client must be able to see that.
        let legacy = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(
            #"{"type":"event","event":"state","state":"recording","payload":{"elapsed":600}}"#.utf8)))
        XCTAssertNil(legacy.timestamp)
        XCTAssertNil(legacy.sessionStartedAt)

        // A zero anchor means "nothing is recording", not "the epoch".
        let idle = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(
            #"{"type":"event","event":"state","state":"idle","payload":{"started_at":0}}"#.utf8)))
        XCTAssertNil(idle.sessionStartedAt)
    }

    func testTimedOutSpeakerRecallIsDistinctFromAnEmptyOne() throws {
        let timedOut = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(
            #"{"type":"response","command":"speaker_recall","ok":true,"state":"recording","payload":{"hint":null,"prior_session":null,"timed_out":true}}"#.utf8)))
        XCTAssertEqual(timedOut.recallTimedOut, true)

        let empty = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(
            #"{"type":"response","command":"speaker_recall","ok":true,"state":"recording","payload":{"hint":null,"prior_session":null}}"#.utf8)))
        XCTAssertNil(empty.recallTimedOut)
    }

    func testStatusTelemetryIsAbsentRatherThanZeroWhenUnmeasured() throws {
        let measured = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(
            #"{"type":"response","command":"status","ok":true,"state":"recording","payload":{"started_at":1767225000,"telemetry":{"segment":2,"elapsed":90,"dropped_audio_seconds":1.5,"busy_skips":3}}}"#.utf8)))
        XCTAssertEqual(measured.telemetry?["segment"], 2)
        XCTAssertEqual(measured.telemetry?["dropped_audio_seconds"], 1.5)
        XCTAssertEqual(measured.telemetry?["busy_skips"], 3)

        let unmeasured = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(
            #"{"type":"response","command":"status","ok":true,"state":"recording","payload":{"started_at":1767225000}}"#.utf8)))
        XCTAssertNil(unmeasured.telemetry)
        XCTAssertEqual(unmeasured.sessionStartedAt?.timeIntervalSince1970 ?? 0, 1767225000, accuracy: 0.001)
    }

    @MainActor
    func testSpeakerRecallWaitsForTheBoundedBackendScan() {
        // The recorder dispatches inline on its socket reader thread and
        // bounds the scan itself; a 2s client deadline would abandon a reply
        // that is still coming, and then report a timeout that never happened.
        let recall = ScarecrowBridgeClient.responseTimeout(for: "speaker_recall", defaultTimeout: 2)
        XCTAssertGreaterThanOrEqual(recall, 5)
        XCTAssertEqual(ScarecrowBridgeClient.responseTimeout(for: "pause", defaultTimeout: 2), 10)
    }

    func testSpeakerDecisionRequestWithSuggestionAndPrefillParses() throws {
        let event = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(
            #"{"type":"event","event":"decision_request","state":"processing","payload":{"request_id":"d1","kind":"speaker","prompt":"Name speaker","options":[],"context":{"suggestion":{"name":"Mike","confidence":"looks like","score":0.9412},"prefill":"Justin"}}}"#.utf8)))
        XCTAssertEqual(event.decision?.id, "d1")
        XCTAssertEqual(event.decision?.kind, "speaker")
        XCTAssertEqual(event.decision?.prefill, "Justin")
        XCTAssertEqual(event.decision?.suggestion, .init(name: "Mike", confidence: "looks like", score: 0.9412))
        XCTAssertEqual(event.decision?.suggestion?.displayLabel, "Looks like Mike (0.94)")

        let possiblyEvent = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(
            #"{"type":"event","event":"decision_request","state":"processing","payload":{"request_id":"d2","kind":"speaker","prompt":"Name speaker","options":[],"context":{"suggestion":{"name":"Sarah","confidence":"possibly","score":0.72},"prefill":null}}}"#.utf8)))
        XCTAssertEqual(possiblyEvent.decision?.suggestion?.displayLabel, "Possibly Sarah (0.72)")
        XCTAssertNil(possiblyEvent.decision?.prefill)
    }

    @MainActor
    func testTranscriptFrameReceiptEmitsContentFreeTimingDiagnostics() throws {
        let sink = ScarecrowMemoryLogSink()
        ScarecrowLog.shared.replaceSinks([sink])
        defer { ScarecrowLog.shared.replaceSinks([]) }

        let rig = BridgeLifecycleRig()
        let client = rig.makeClient()

        // 1. Frame with timestamp in the past (120ms ago)
        let pastTimestamp = rig.clock.value.addingTimeInterval(-0.120).timeIntervalSince1970
        let frameWithTimestamp = Data(
            #"{"type":"event","event":"transcript","timestamp":\#(pastTimestamp),"state":"recording","payload":{"text":"secret speech content","source":"mic"}}"#.utf8
        )
        var received = false
        var receiptLoggedBeforeCallback = false
        var callbackLoggedBeforeCallback = false
        client.onEvent = { event in
            if event.name == "transcript" {
                received = true
                let recordsDuringCallback = sink.records
                receiptLoggedBeforeCallback = recordsDuringCallback.contains {
                    $0.category == ScarecrowLogCategory.bridge && $0.message.contains("stage=receipt")
                }
                callbackLoggedBeforeCallback = recordsDuringCallback.contains {
                    $0.category == ScarecrowLogCategory.bridge && $0.message.contains("stage=callback")
                }
            }
        }

        try client.consume(frameWithTimestamp)
        XCTAssertTrue(received)
        XCTAssertTrue(receiptLoggedBeforeCallback, "Receipt logging must precede callback entry")
        XCTAssertFalse(callbackLoggedBeforeCallback, "Callback duration logging must not occur before callback entry")

        let records = sink.drain()
        let receiptRecord = try XCTUnwrap(records.first { $0.category == ScarecrowLogCategory.bridge && $0.message.contains("stage=receipt") })
        XCTAssertTrue(receiptRecord.message.contains("stage=receipt"))
        XCTAssertTrue(receiptRecord.message.contains("age_ms=120"), "Must assert age_ms=120 for 120ms-old frame")
        XCTAssertFalse(receiptRecord.message.contains("duration_ms="))
        XCTAssertFalse(receiptRecord.message.contains("invoke_ms="))
        XCTAssertFalse(receiptRecord.message.contains("secret speech content"), "Must not log transcript text")
        XCTAssertFalse(receiptRecord.message.contains("payload"), "Must not log payload")

        let callbackRecord = try XCTUnwrap(records.first { $0.category == ScarecrowLogCategory.bridge && $0.message.contains("stage=callback") })
        XCTAssertTrue(callbackRecord.message.contains("stage=callback"))
        XCTAssertTrue(callbackRecord.message.contains("duration_ms="))
        XCTAssertFalse(callbackRecord.message.contains("secret speech content"), "Must not log transcript text")
        XCTAssertFalse(callbackRecord.message.contains("payload"), "Must not log payload")

        // 2. Frame with future timestamp (clamped safely to 0)
        let futureTimestamp = rig.clock.value.addingTimeInterval(5.0).timeIntervalSince1970
        let frameFuture = Data(
            #"{"type":"event","event":"transcript","timestamp":\#(futureTimestamp),"state":"recording","payload":{"text":"future","source":"sys"}}"#.utf8
        )
        try client.consume(frameFuture)
        let futureRecords = sink.drain()
        let futureReceipt = try XCTUnwrap(futureRecords.first { $0.category == ScarecrowLogCategory.bridge && $0.message.contains("stage=receipt") })
        XCTAssertTrue(futureReceipt.message.contains("age_ms=0"), "Future timestamp must clamp to 0")
        let futureCallback = try XCTUnwrap(futureRecords.first { $0.category == ScarecrowLogCategory.bridge && $0.message.contains("stage=callback") })
        XCTAssertTrue(futureCallback.message.contains("duration_ms="))

        // 3. Frame without timestamp (handled safely as -1)
        let frameNoTimestamp = Data(
            #"{"type":"event","event":"transcript","state":"recording","payload":{"text":"no timestamp","source":"mic"}}"#.utf8
        )
        try client.consume(frameNoTimestamp)
        let noTsRecords = sink.drain()
        let noTsReceipt = try XCTUnwrap(noTsRecords.first { $0.category == ScarecrowLogCategory.bridge && $0.message.contains("stage=receipt") })
        XCTAssertTrue(noTsReceipt.message.contains("age_ms=-1"), "Absent timestamp must be handled safely as -1")
        let noTsCallback = try XCTUnwrap(noTsRecords.first { $0.category == ScarecrowLogCategory.bridge && $0.message.contains("stage=callback") })
        XCTAssertTrue(noTsCallback.message.contains("duration_ms="))

        // 4. Meter event must not emit transcript receipt or callback diagnostic
        let meterFrame = Data(
            #"{"type":"event","event":"meter","timestamp":\#(pastTimestamp),"state":"recording","payload":{"mic":0.5,"system":0.1}}"#.utf8
        )
        try client.consume(meterFrame)
        let meterRecords = sink.drain()
        XCTAssertFalse(meterRecords.contains { $0.message.contains("stage=receipt") }, "Must avoid per-meter logging")
        XCTAssertFalse(meterRecords.contains { $0.message.contains("stage=callback") }, "Must avoid per-meter logging")
        XCTAssertFalse(meterRecords.contains { $0.message.contains("transcript_delivery") }, "Must avoid per-meter logging")
    }

    @MainActor
    private func terminalStates(from client: ScarecrowBridgeClient) async -> [ScarecrowBridgeConnectionState] {
        let terminal = expectation(description: "terminal bridge state")
        var states: [ScarecrowBridgeConnectionState] = []
        client.onConnectionState = { state in
            states.append(state)
            if case .degraded = state { terminal.fulfill() }
        }
        await client.connect()
        await fulfillment(of: [terminal], timeout: 1)
        return states
    }
}

@MainActor
final class BridgeTestClock {
    private(set) var value = Date(timeIntervalSince1970: 1_000)
    func advance(_ interval: TimeInterval) { value = value.addingTimeInterval(interval) }
}

@MainActor
final class BridgeTestChild: ScarecrowBridgeOwnedChild {
    var isRunning: Bool
    private var storedExitStatus: Int32?
    private(set) var terminateCount = 0
    private(set) var forceKillCount = 0

    init(running: Bool = true, exitStatus: Int32? = nil) {
        self.isRunning = running
        self.storedExitStatus = exitStatus
    }

    var exitStatus: Int32? { isRunning ? nil : (storedExitStatus ?? 0) }
    func terminate() {
        terminateCount += 1
        isRunning = false
        storedExitStatus = storedExitStatus ?? 0
    }
    func forceKill() {
        forceKillCount += 1
        isRunning = false
        storedExitStatus = storedExitStatus ?? 9
    }
}

@MainActor
final class BridgeTestTransport: ScarecrowBridgeTransport {
    private let clock: BridgeTestClock
    private var frames: [Data]
    private let failRead: Bool
    private let frameReadInterval: TimeInterval
    private var automaticHeartbeatResponses: Int
    private let automaticCommandResponses: Bool
    private let heartbeatResponseDelay: TimeInterval
    private var timedFrames: [(availableAt: Date, data: Data)] = []
    var yieldReads = false
    private(set) var writes: [Data] = []
    private(set) var readCount = 0
    private(set) var isClosed = false
    private(set) var eventFramesRemainingAtFirstHeartbeat: Int?

    init(
        clock: BridgeTestClock,
        frames: [Data] = [],
        failRead: Bool = false,
        frameReadInterval: TimeInterval = 0,
        automaticHeartbeatResponses: Int = 0,
        automaticCommandResponses: Bool = false,
        heartbeatResponseDelay: TimeInterval = 0
    ) {
        self.clock = clock
        self.frames = frames
        self.failRead = failRead
        self.frameReadInterval = frameReadInterval
        self.automaticHeartbeatResponses = automaticHeartbeatResponses
        self.automaticCommandResponses = automaticCommandResponses
        self.heartbeatResponseDelay = heartbeatResponseDelay
    }

    var writeCount: Int { writes.count }
    func write(_ data: Data) throws {
        guard !isClosed else { throw ScarecrowBridgeClientError.invalidFrame }
        writes.append(data)
        if automaticCommandResponses,
           let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
           object["type"] as? String == "command",
           let requestID = object["request_id"] as? String {
            let response = try JSONSerialization.data(withJSONObject: [
                "type": "response",
                "request_id": requestID,
                "ok": true,
                "state": "stopped",
                "payload": [:] as [String: Any],
            ])
            frames.append(response)
        }
        guard automaticHeartbeatResponses > 0,
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              object["type"] as? String == "heartbeat",
              let requestID = object["request_id"] as? String else { return }
        automaticHeartbeatResponses -= 1
        if eventFramesRemainingAtFirstHeartbeat == nil {
            eventFramesRemainingAtFirstHeartbeat = frames.reduce(into: 0) { count, frame in
                if let item = try? JSONSerialization.jsonObject(with: frame) as? [String: Any],
                   item["type"] as? String == "event" {
                    count += 1
                }
            }
        }
        let pong = try JSONSerialization.data(withJSONObject: [
            "type": "pong",
            "request_id": requestID,
        ])
        if heartbeatResponseDelay > 0 {
            timedFrames.append((
                availableAt: clock.value.addingTimeInterval(heartbeatResponseDelay),
                data: pong))
        } else {
            frames.insert(pong, at: 0)
        }
    }
    func readFrame(timeout: TimeInterval) async throws -> Data? {
        if yieldReads { await Task.yield() }
        readCount += 1
        guard !isClosed else { throw ScarecrowBridgeClientError.invalidFrame }
        if failRead { throw ScarecrowBridgeClientError.invalidFrame }
        if !frames.isEmpty {
            clock.advance(frameReadInterval)
            return frames.removeFirst()
        }
        if let next = timedFrames.enumerated().min(by: {
            $0.element.availableAt < $1.element.availableAt
        }) {
            let delay = next.element.availableAt.timeIntervalSince(clock.value)
            if delay <= timeout {
                clock.advance(max(0, delay))
                timedFrames.remove(at: next.offset)
                return next.element.data
            }
        }
        clock.advance(timeout)
        return nil
    }
    func close() { isClosed = true }
}

@MainActor
final class BridgeLifecycleRig {
    static let ownerToken = "bridge-test-owner"
    static let ack = Data(#"{"protocol":"scarecrow.native.bridge","version":1,"type":"hello_ack","owner_token":"bridge-test-owner"}"#.utf8)

    let clock = BridgeTestClock()
    var executable = true
    var endpointExists = false
    var bindAfter: TimeInterval?
    var children: [BridgeTestChild] = [BridgeTestChild()]
    var transports: [BridgeTestTransport] = []
    private(set) var launchCount = 0
    private var nextChild = 0
    private var nextTransport = 0

    func makeClient(
        maximumRestarts: Int = 0,
        socketConnectTimeout: TimeInterval = 0.05,
        heartbeatTimeout: TimeInterval = 0.06
    ) -> ScarecrowBridgeClient {
        let startedAt = clock.value
        let delayedBindReady = { [self] in
            bindAfter.map { clock.value.timeIntervalSince(startedAt) >= $0 } == true
        }
        let readyToConnect = { [self] in
            bindAfter == nil || delayedBindReady()
        }
        return ScarecrowBridgeClient(
            socketPath: "/private/test/bridge.sock",
            bridgeCommand: ["/repository/native_bridge_launch.sh"],
            environment: ["SECRET_TOKEN": "must-not-escape"],
            maximumRestarts: maximumRestarts,
            heartbeatInterval: 0.02,
            heartbeatTimeout: heartbeatTimeout,
            socketConnectTimeout: socketConnectTimeout,
            acknowledgementTimeout: 0.07,
            ownerToken: Self.ownerToken,
            dependencies: .init(
                isExecutable: { _ in self.executable },
                endpointExists: { _ in self.endpointExists || delayedBindReady() },
                launch: { _, _, _, _ in
                    self.launchCount += 1
                    let child = self.children[self.nextChild]
                    self.nextChild += 1
                    return child
                },
                connect: { _ in
                    guard readyToConnect(), self.nextTransport < self.transports.count else { return nil }
                    defer { self.nextTransport += 1 }
                    return self.transports[self.nextTransport]
                },
                sleep: { interval in self.clock.advance(interval) },
                now: { self.clock.value }))
    }
}

private extension Array {
    var single: Element? { count == 1 ? first : nil }
}
