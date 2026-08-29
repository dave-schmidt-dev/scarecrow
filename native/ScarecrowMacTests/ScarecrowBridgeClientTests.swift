import Foundation
import XCTest
import ScarecrowMac

final class ScarecrowBridgeClientTests: XCTestCase {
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

    @MainActor
    func testHeartbeatMonitorAcceptsTimelyMatchingPongAndRejectsStaleOrWrongPongs() {
        let monitor = ScarecrowBridgeHeartbeatMonitor(timeout: 2)
        let sentAt = Date(timeIntervalSince1970: 100)
        monitor.markSent(requestID: "hb-1", at: sentAt)

        XCTAssertTrue(monitor.awaitingResponse)
        XCTAssertFalse(monitor.hasTimedOut(at: Date(timeIntervalSince1970: 101)))
        XCTAssertFalse(monitor.markPong(requestID: "hb-other", at: Date(timeIntervalSince1970: 101)))
        XCTAssertTrue(monitor.markPong(requestID: "hb-1", at: Date(timeIntervalSince1970: 101)))
        XCTAssertFalse(monitor.awaitingResponse)
        XCTAssertFalse(monitor.hasTimedOut(at: Date(timeIntervalSince1970: 500)))
    }

    @MainActor
    func testHeartbeatMonitorTimesOutUnacknowledgedPong() {
        let monitor = ScarecrowBridgeHeartbeatMonitor(timeout: 2)
        monitor.markSent(requestID: "hb-1", at: Date(timeIntervalSince1970: 100))

        XCTAssertFalse(monitor.hasTimedOut(at: Date(timeIntervalSince1970: 101.9)))
        XCTAssertTrue(monitor.hasTimedOut(at: Date(timeIntervalSince1970: 102)))
    }

    @MainActor
    func testHeartbeatSchedulerTimesOutOneOutstandingRequestAfterMultipleIntervals() async {
        let scheduler = ScarecrowBridgeHeartbeatScheduler()
        let failure = XCTestExpectation(description: "heartbeat timeout")
        let monitor = ScarecrowBridgeHeartbeatMonitor(timeout: 0.025)
        var tickCount = 0
        var logicalNow = Date(timeIntervalSince1970: 0)

        scheduler.start(interval: 0.01, tick: {
            tickCount += 1
            logicalNow = logicalNow.addingTimeInterval(0.01)
            let now = logicalNow
            if monitor.hasTimedOut(at: now) {
                throw ScarecrowBridgeClientError.unavailable("heartbeat timeout")
            }
            guard !monitor.awaitingResponse else { return }
            monitor.markSent(requestID: "hb-1", at: now)
        }, onFailure: { _ in
            failure.fulfill()
        })

        await fulfillment(of: [failure], timeout: 1)
        XCTAssertGreaterThanOrEqual(tickCount, 3)
        XCTAssertFalse(scheduler.isRunning)
    }

    @MainActor
    func testHeartbeatSchedulerForwardsFailureToReconnectPath() async throws {
        let scheduler = ScarecrowBridgeHeartbeatScheduler()
        let failure = XCTestExpectation(description: "heartbeat failure")
        var received: Error?
        scheduler.start(interval: 0.01, tick: {
            throw ScarecrowBridgeClientError.unavailable("heartbeat timeout")
        }, onFailure: { error in
            received = error
            failure.fulfill()
        })

        await fulfillment(of: [failure], timeout: 1)
        XCTAssertEqual(received as? ScarecrowBridgeClientError, .unavailable("heartbeat timeout"))
        XCTAssertFalse(scheduler.isRunning)
    }

    @MainActor
    func testHeartbeatSchedulerTicksAndStopsDeterministically() async throws {
        let scheduler = ScarecrowBridgeHeartbeatScheduler()
        var tickCount = 0
        scheduler.start(interval: 0.01) { tickCount += 1 }
        try await Task.sleep(for: .milliseconds(55))
        XCTAssertGreaterThanOrEqual(tickCount, 3)
        scheduler.stop()
        XCTAssertFalse(scheduler.isRunning)
        let stoppedCount = tickCount
        try await Task.sleep(for: .milliseconds(30))
        XCTAssertEqual(tickCount, stoppedCount)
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

        let decision = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(#"{"type":"event","event":"decision_request","state":"processing","payload":{"request_id":"r1","kind":"summary","prompt":"Keep it?","options":["yes","no"]}}"#.utf8)))
        XCTAssertEqual(decision.decision, .init(id: "r1", kind: "summary", prompt: "Keep it?", options: ["yes", "no"]))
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
}
