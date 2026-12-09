import Foundation
import XCTest
import ScarecrowShared
@testable import ScarecrowMac

extension ScarecrowBridgeClientTests {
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
    func testReconfigureDuringSuspendedStartLeavesNewChildAliveAndRequestUnfailed() async throws {
        let rig = HeldBridgeRig()
        let client = rig.makeClient(retirementTimeout: 0.05)
        await client.connect()
        await rig.waitUntil { rig.hung.isReading }

        await client.reconfigure(recordingsDirectory: URL(fileURLWithPath: "/private/test/recordings"))
        await rig.waitUntil { client.connectionState == .connected }
        XCTAssertEqual(client.connectionState, .connected)
        let pending = Task { @MainActor in try await client.send(command: "stop") }
        await rig.waitUntil { rig.live.commandRequestID != nil }

        rig.hung.release()
        await rig.waitUntil { rig.hung.isClosed }
        try? await Task.sleep(for: .milliseconds(50))

        let requestID = try XCTUnwrap(rig.live.commandRequestID)
        rig.live.push(Data(#"{"protocol":"scarecrow.native.bridge","version":1,"type":"response","request_id":"\#(requestID)","ok":true,"state":"stopped","payload":{}}"#.utf8))
        try await pending.value

        XCTAssertEqual(rig.launchCount, 2)
        XCTAssertGreaterThanOrEqual(rig.children[0].terminateCount, 1, "retired child is reaped")
        XCTAssertFalse(rig.children[0].isRunning)
        XCTAssertEqual(rig.children[1].terminateCount, 0, "the stale supervisor must not reap its replacement")
        XCTAssertTrue(rig.children[1].isRunning)
        XCTAssertFalse(rig.live.isClosed)
        XCTAssertEqual(client.connectionState, .connected)
        client.disconnect()
    }

    @MainActor
    func testHungRetiringSupervisorDoesNotBlockConnectBeyondBound() async {
        XCTAssertEqual(ScarecrowBridgeClient.defaultRetirementTimeout, 3)
        let rig = HeldBridgeRig()
        let client = rig.makeClient(retirementTimeout: 0.2)
        await client.connect()
        await rig.waitUntil { rig.hung.isReading }

        let began = Date()
        await client.reconfigure(recordingsDirectory: URL(fileURLWithPath: "/private/test/recordings"))
        await rig.waitUntil { client.connectionState == .connected }

        XCTAssertEqual(client.connectionState, .connected, "a hung predecessor must not block the restart")
        XCTAssertLessThan(Date().timeIntervalSince(began), 2)
        XCTAssertEqual(rig.launchCount, 2)
        rig.hung.release()
        client.disconnect()
    }
}

/// Transport whose reads suspend until a frame is pushed, released or closed,
/// so a test can hold a supervisor at an exact suspension point.
@MainActor
final class BridgeHeldTransport: ScarecrowBridgeTransport {
    private var frames: [Data]
    private var waiter: CheckedContinuation<Data?, Never>?
    private(set) var isClosed = false
    private(set) var commandRequestID: String?

    init(frames: [Data] = []) { self.frames = frames }

    var isReading: Bool { waiter != nil }

    func write(_ data: Data) throws {
        guard !isClosed else { throw ScarecrowBridgeClientError.invalidFrame }
        if let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
           object["type"] as? String == "command" {
            commandRequestID = object["request_id"] as? String
        }
    }

    func push(_ data: Data) {
        if let waiter {
            self.waiter = nil
            waiter.resume(returning: data)
        } else {
            frames.append(data)
        }
    }

    /// Ends a suspended read as an expired deadline.
    func release() {
        waiter?.resume(returning: nil)
        waiter = nil
    }

    func readFrame(timeout: TimeInterval) async throws -> Data? {
        guard !isClosed else { throw ScarecrowBridgeClientError.invalidFrame }
        if !frames.isEmpty { return frames.removeFirst() }
        return await withCheckedContinuation { waiter = $0 }
    }

    func close() {
        isClosed = true
        release()
    }
}

@MainActor
final class HeldBridgeRig {
    let clock = BridgeTestClock()
    let children = [BridgeTestChild(), BridgeTestChild()]
    let hung = BridgeHeldTransport()
    let live = BridgeHeldTransport(frames: [BridgeLifecycleRig.ack])
    private(set) var launchCount = 0
    private var nextTransport = 0

    func makeClient(retirementTimeout: TimeInterval) -> ScarecrowBridgeClient {
        let transports = [hung, live]
        return ScarecrowBridgeClient(
            socketPath: "/private/test/bridge.sock",
            bridgeCommand: ["/repository/native_bridge_launch.sh"],
            environment: [:],
            maximumRestarts: 0,
            heartbeatInterval: 100,
            heartbeatTimeout: 1_000,
            socketConnectTimeout: 5,
            acknowledgementTimeout: 5,
            responseTimeout: 5,
            retirementTimeout: retirementTimeout,
            ownerToken: BridgeLifecycleRig.ownerToken,
            dependencies: .init(
                isExecutable: { _ in true },
                endpointExists: { _ in true },
                launch: { _, _, _, _ in
                    self.launchCount += 1
                    return self.children[self.launchCount - 1]
                },
                connect: { _ in
                    guard self.nextTransport < transports.count else { return nil }
                    defer { self.nextTransport += 1 }
                    return transports[self.nextTransport]
                },
                sleep: { interval in self.clock.advance(interval) },
                now: { self.clock.value }))
    }

    func waitUntil(timeout: TimeInterval = 3, _ condition: () -> Bool) async {
        let deadline = Date().addingTimeInterval(timeout)
        while !condition(), Date() < deadline {
            try? await Task.sleep(for: .milliseconds(5))
        }
    }
}
