import Foundation
import XCTest
@testable import ScarecrowMac

/// CR-15: one feature's malformed frame degrades that feature, never the connection,
/// and runtime state is fenced by the recorder's single event counter.
@MainActor
final class ScarecrowBridgeFeatureDecodeTests: XCTestCase {
    private func frame(_ object: [String: Any]) throws -> Data {
        try JSONSerialization.data(withJSONObject: object)
    }

    private func stateEvent(_ state: ScarecrowBridgeRuntimeState, sequence: Int?,
                            name: String = "state") -> ScarecrowBridgeEvent {
        .init(name: name, state: state, text: nil, source: nil, micLevel: nil,
              systemLevel: nil, elapsed: nil, decision: nil, sequence: sequence)
    }

    private func response(_ state: ScarecrowBridgeRuntimeState, stateSequence: Int?) -> ScarecrowBridgeEvent {
        .init(name: "command_response", state: state, text: nil, source: nil, micLevel: nil,
              systemLevel: nil, elapsed: nil, decision: nil, stateSequence: stateSequence)
    }

    private func makeModel() -> (ScarecrowLocalRecorderViewModel, FakeBridge) {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge, microphonePermission: FakeMicrophonePermission(granted: true))
        bridge.emitConnection(.connected)
        return (model, bridge)
    }

    func testAMalformedLiveSummaryFrameDoesNotDisconnect() throws {
        let client = BridgeLifecycleRig().makeClient()
        var events: [ScarecrowBridgeEvent] = []
        client.onEvent = { events.append($0) }
        let malformed = try frame(["type": "event", "event": "live_summary", "sequence": 4,
                                   "state": "recording", "payload": ["session_id": ""]])
        XCTAssertNoThrow(try client.consume(malformed))
        let event = try XCTUnwrap(events.single)
        XCTAssertEqual(event.name, "feature_decode_failed")
        XCTAssertEqual(event.failedFeature, .liveSummary)
        XCTAssertNil(event.liveSummary)
    }

    func testEveryFeatureFrameFailureNamesItsFeature() throws {
        for (name, feature) in [("recording_live", ScarecrowBridgeFeature.liveUpdate),
                                ("live_speakers", .liveSpeakers),
                                ("transcript_format", .transcriptFormat)] {
            let event = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(
                try frame(["type": "event", "event": name, "payload": [String: Any]()])))
            XCTAssertEqual(event.name, "feature_decode_failed", name)
            XCTAssertEqual(event.failedFeature, feature, name)
        }
    }

    func testFramingErrorsAndErrorFramesStayFatal() throws {
        XCTAssertThrowsError(try ScarecrowBridgeFrameParser.parse(Data("[1]".utf8)))
        XCTAssertThrowsError(try ScarecrowBridgeFrameParser.parse(Data("not json".utf8)))
        XCTAssertThrowsError(try ScarecrowBridgeFrameParser.parse(
            try frame(["type": "error", "error": "boom"])))
        XCTAssertThrowsError(try ScarecrowBridgeFrameParser.parse(Data(repeating: 0x20, count: 256 * 1024 + 1)))
    }

    func testMalformedEnrichmentIsDropped() throws {
        let clock = BridgeTestClock()
        let transport = ScarecrowBridgeEnrichmentTransport(now: { clock.value })
        var events: [ScarecrowEnrichmentTransportEvent] = []
        let subscription = transport.subscribe { events.append($0) }
        transport.connection(.connected, capabilities: [ScarecrowEnrichmentClient.capability])
        let baseline = events.count
        let malformed = try frame(["type": "event", "event": "enrichment", "sequence": 1,
                                   "payload": ["recording_id": "r", "status": "bogus"]])
        XCTAssertTrue(try transport.consume(malformed))
        for event in events.dropFirst(baseline) {
            if case .update = event { XCTFail("a malformed update must not reach the models") }
        }
        // The first failure asks the models to reload; a repeat inside the interval does not.
        let afterFirst = events.count
        XCTAssertEqual(afterFirst, baseline + 1)
        XCTAssertTrue(try transport.consume(malformed))
        XCTAssertEqual(events.count, afterFirst)
        clock.advance(ScarecrowFeatureResyncGate.minimumInterval + 1)
        XCTAssertTrue(try transport.consume(malformed))
        XCTAssertEqual(events.count, afterFirst + 1)
        withExtendedLifetime(subscription) {}
    }

    func testFeatureFailureShowsNoticeAndBoundsSnapshotRequests() {
        let (model, _) = makeModel()
        let start = Date(timeIntervalSince1970: 1_000)
        model.handleFeatureDecodeFailure(.liveSummary, now: start)
        XCTAssertEqual(model.liveNotice, ScarecrowBridgeFeature.liveSummary.degradedNotice)
        var gate = ScarecrowFeatureResyncGate()
        XCTAssertTrue(gate.admit(.liveSummary, at: start))
        XCTAssertFalse(gate.admit(.liveSummary, at: start.addingTimeInterval(1)))
        XCTAssertTrue(gate.admit(.liveSpeakers, at: start.addingTimeInterval(1)), "bounded per feature")
        XCTAssertTrue(gate.admit(.liveSummary, at: start.addingTimeInterval(ScarecrowFeatureResyncGate.minimumInterval)))
    }

    func testALateMeterDoesNotRevertPaused() throws {
        let (model, bridge) = makeModel()
        bridge.emit(stateEvent(.recording, sequence: 8))
        bridge.emit(stateEvent(.paused, sequence: 10))
        XCTAssertEqual(model.runtimeState, .paused)
        bridge.emit(stateEvent(.recording, sequence: 9, name: "meter"))
        bridge.emit(stateEvent(.recording, sequence: 11, name: "meter"))
        bridge.emit(stateEvent(.recording, sequence: nil, name: "meter"))
        XCTAssertEqual(model.runtimeState, .paused)
        let parsed = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(try frame(
            ["type": "event", "event": "meter", "sequence": 12, "state": "recording",
             "payload": ["mic": 0.1, "system": 0.2]])))
        bridge.emit(parsed)
        XCTAssertEqual(model.runtimeState, .paused)
    }

    func testAnOlderEventStateIsIgnoredAndAnEqualOneIs() {
        let (model, bridge) = makeModel()
        bridge.emit(stateEvent(.recording, sequence: 5))
        bridge.emit(stateEvent(.paused, sequence: 5))
        XCTAssertEqual(model.runtimeState, .recording, "an event applies only above the last applied")
        bridge.emit(stateEvent(.paused, sequence: 6))
        XCTAssertEqual(model.runtimeState, .paused)
    }

    func testAStaleResponseStateIsIgnored() {
        let (model, bridge) = makeModel()
        bridge.emit(stateEvent(.paused, sequence: 10))
        bridge.emit(response(.recording, stateSequence: 7))
        XCTAssertEqual(model.runtimeState, .paused)
        // A response read at the same counter value as the last applied state still applies.
        bridge.emit(response(.paused, stateSequence: 10))
        XCTAssertEqual(model.runtimeState, .paused)
        bridge.emit(response(.processing, stateSequence: 12))
        XCTAssertEqual(model.runtimeState, .processing)
    }

    func testTheFenceResetsOnReconnect() {
        let (model, bridge) = makeModel()
        bridge.emit(stateEvent(.paused, sequence: 500))
        bridge.emit(stateEvent(.recording, sequence: 1))
        XCTAssertEqual(model.runtimeState, .paused, "below the fence before the reconnect")
        bridge.emit(.init(name: "capabilities", state: nil, text: nil, source: nil, micLevel: nil,
                          systemLevel: nil, elapsed: nil, decision: nil, capabilities: ["input_devices"]))
        bridge.emit(stateEvent(.recording, sequence: 1))
        XCTAssertEqual(model.runtimeState, .recording, "a new bridge numbers its events from the start")
    }

    func testFramesWithoutSequenceApplyUnfenced() {
        let (model, bridge) = makeModel()
        bridge.emit(stateEvent(.recording, sequence: nil))
        bridge.emit(stateEvent(.paused, sequence: nil))
        XCTAssertEqual(model.runtimeState, .paused)
    }

    func testLegacyReprocessKeepsPreStartDraftsButASeenSessionResetsThem() {
        let (model, bridge) = makeModel()
        model.sessionName = "Quarterly review"
        bridge.emit(stateEvent(.processing, sequence: 1))
        bridge.emit(stateEvent(.idle, sequence: 2))
        XCTAssertEqual(model.sessionName, "Quarterly review", "a reprocess pair is not a session this client saw")
        bridge.emit(stateEvent(.recording, sequence: 3))
        bridge.emit(stateEvent(.processing, sequence: 4))
        bridge.emit(stateEvent(.idle, sequence: 5))
        XCTAssertEqual(model.sessionName, "", "a watched recording session resets its drafts")
        model.sessionName = "Next"
        bridge.emit(stateEvent(.processing, sequence: 6))
        bridge.emit(stateEvent(.idle, sequence: 7))
        XCTAssertEqual(model.sessionName, "Next")
    }

    func testSequenceParsesFromEventsAndResponses() throws {
        let event = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(try frame(
            ["type": "event", "event": "state", "sequence": 41, "state": "paused", "payload": [String: Any]()])))
        XCTAssertEqual(event.sequence, 41)
        XCTAssertNil(event.stateSequence)
        let reply = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(try frame(
            ["type": "response", "request_id": "A1B2", "ok": true, "state": "paused",
             "state_sequence": 41, "command": "status", "payload": [String: Any]()])))
        XCTAssertEqual(reply.stateSequence, 41)
        XCTAssertNil(reply.sequence)
    }
}
