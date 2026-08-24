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
}
