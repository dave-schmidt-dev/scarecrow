import AppKit
import SwiftUI
import XCTest
import ScarecrowShared
@testable import ScarecrowMac

/// Holds `send` open on demand so a test owns the ordering between an
/// in-flight Process control and the events that end its run.
@MainActor
private final class ProcessingControlBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    private(set) var commands: [String] = []
    var holdsSends = false
    private var continuations: [CheckedContinuation<Void, Error>] = []
    private var sequence = 0

    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {
        commands.append(command)
        guard holdsSends else { return }
        try await withCheckedThrowingContinuation { continuation in
            continuations.append(continuation)
        }
    }
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String,
                      accepted: Bool, note: String?) async throws {}

    /// The Process controls only; the model's best-effort metadata reads may
    /// interleave with them and are not what these tests pin.
    var processControls: [String] { commands.filter { $0.hasSuffix("_processing") } }

    /// One runtime event, framed as the bridge sends it and decoded by the client's parser.
    func emit(_ name: String, state: String, _ payload: [String: Any]) throws {
        sequence += 1
        let data = try ProcessingControlWire.frame(name, state: state, payload, sequence: sequence)
        onEvent?(try XCTUnwrap(
            ScarecrowBridgeFrameParser.parse(data), "\(name) must decode as an event"))
    }

    /// One rejected command reply the way the bridge frames it: a response
    /// object with the command, the typed code and the recorder's text.
    func emitReply(_ command: String, state: String, errorCode: String, text: String) throws {
        sequence += 1
        let data = try JSONSerialization.data(withJSONObject: [
            "protocol": ScarecrowBridgeFrameParser.protocolName,
            "version": ScarecrowBridgeFrameParser.version,
            "type": "response", "sequence": sequence, "state": state,
            "command": command, "request_id": UUID().uuidString, "ok": false,
            "error_code": errorCode, "error": text, "payload": [String: Any]()] as [String: Any])
        onEvent?(try XCTUnwrap(
            ScarecrowBridgeFrameParser.parse(data), "\(command) must decode as a rejection"))
    }

    func resumeSend(at index: Int = 0, failingWith error: Error? = nil) {
        guard continuations.indices.contains(index) else { return }
        let continuation = continuations.remove(at: index)
        if let error { continuation.resume(throwing: error) } else { continuation.resume() }
    }

    func waitForProcessControls(_ count: Int) async {
        let deadline = Date().addingTimeInterval(2)
        while processControls.count < count, Date() < deadline {
            await Task.yield()
            try? await Task.sleep(for: .milliseconds(2))
        }
    }
}

@MainActor
private enum ProcessingControlWire {
    static func frame(_ name: String, state: String, _ payload: [String: Any],
                      sequence: Int) throws -> Data {
        try JSONSerialization.data(withJSONObject: [
            "protocol": ScarecrowBridgeFrameParser.protocolName,
            "version": ScarecrowBridgeFrameParser.version,
            "type": "event", "sequence": sequence, "event": name, "state": state,
            "timestamp": 1_791_000_000.0 + Double(sequence), "payload": payload] as [String: Any])
    }

    static func session(_ folder: String = "2026-10-13_09-00-00") -> [String: Any] {
        ["session_id": "/synthetic/recordings/\(folder)"]
    }

    static let finished: [String: Any] = [
        "success": true, "error": NSNull(), "summary_skipped": false,
        "processing_skipped": false, "discarded": false,
    ]
}

/// The Process controls against the run's end: a Skip or Discard that the
/// recorder rejects after the pipeline finished must not paint its raw wire
/// command on the capture card, hide a genuine failure, or disturb the next run.
@MainActor
final class ScarecrowProcessingControlRaceTests: XCTestCase {
    func testATerminalInvalidStateRaceNeverPaintsTheRawCommand() async throws {
        let (bridge, model) = makeModel()
        try bridge.emit("state", state: "processing", ProcessingControlWire.session())
        bridge.holdsSends = true
        model.skipProcessing()
        await bridge.waitForProcessControls(1)
        XCTAssertEqual(model.pendingProcessingControl, "skip")

        // The pipeline finishes and the run latches terminal while Skip is
        // still on the wire.
        try bridge.emit("pipeline_finished", state: "processing", ProcessingControlWire.finished)
        try bridge.emit("state", state: "stopped", ["session_id": ""])
        bridge.resumeSend(failingWith: ScarecrowBridgeClientError.commandFailed(
            "cannot skip_processing while runtime is stopped", code: "invalid_state"))
        await settle()

        XCTAssertEqual(bridge.processControls, ["skip_processing"])
        XCTAssertNil(model.pendingProcessingControl)
        XCTAssertNil(model.errorMessage, "The ended run must not paint the raw rejection")
    }

    func testALiveInvalidStateRefusalNamesTheActionNotTheCommand() async throws {
        let (bridge, model) = makeModel()
        try bridge.emit("state", state: "processing", ProcessingControlWire.session())
        bridge.holdsSends = true
        model.skipProcessing()
        await bridge.waitForProcessControls(1)

        bridge.resumeSend(failingWith: ScarecrowBridgeClientError.commandFailed(
            "cannot skip_processing while runtime is stopped", code: "invalid_state"))
        await settle()

        XCTAssertNil(model.pendingProcessingControl)
        XCTAssertEqual(
            model.errorMessage,
            "This step can’t be skipped right now. Try again after the current step finishes.")
        XCTAssertFalse(model.errorMessage?.contains("skip_processing") ?? true)
    }

    /// The rejection can also arrive as the bridge's own `command_error`
    /// reply. A stale one is dropped; a live one becomes action copy.
    func testARejectedReplyEventNeverPaintsTheRawCommand() async throws {
        let (bridge, model) = makeModel()
        try bridge.emit("state", state: "processing", ProcessingControlWire.session())
        try bridge.emit("pipeline_finished", state: "processing", ProcessingControlWire.finished)
        try bridge.emit("state", state: "stopped", ["session_id": ""])

        try bridge.emitReply("skip_processing", state: "stopped",
                             errorCode: "invalid_state",
                             text: "cannot skip_processing while runtime is stopped")
        XCTAssertNil(model.errorMessage, "The ended run must not paint the raw rejection")

        try bridge.emit("state", state: "processing", ProcessingControlWire.session("2026-10-13_10-00-00"))
        try bridge.emitReply("discard_processing", state: "processing",
                             errorCode: "invalid_state",
                             text: "cannot discard_processing in this phase")
        XCTAssertEqual(
            model.errorMessage,
            "This recording can’t be discarded right now. Try again after the current step finishes.")
    }

    func testAGenuineControlFailureIsRetained() async throws {
        let (bridge, model) = makeModel()
        try bridge.emit("state", state: "processing", ProcessingControlWire.session())
        bridge.holdsSends = true
        model.skipProcessing()
        await bridge.waitForProcessControls(1)

        bridge.resumeSend(failingWith: ScarecrowBridgeClientError.commandFailed(
            "Recorder refused the skip.", code: "step_locked"))
        await settle()

        XCTAssertNil(model.pendingProcessingControl)
        XCTAssertEqual(model.errorMessage, "Recorder refused the skip.")
    }

    func testSupersededSkipSuccessDoesNotClearNewerDiscardFailure() async throws {
        let (bridge, model) = makeModel()
        try bridge.emit("state", state: "processing", ProcessingControlWire.session())
        bridge.holdsSends = true
        model.skipProcessing()
        await bridge.waitForProcessControls(1)
        model.requestProcessingControl("discard")
        await bridge.waitForProcessControls(2)

        XCTAssertEqual(bridge.processControls, ["skip_processing", "discard_processing"])
        XCTAssertEqual(model.pendingProcessingControl, "discard")

        bridge.resumeSend(at: 1, failingWith: ScarecrowBridgeClientError.commandFailed(
            "Recorder refused the discard.", code: "step_locked"))
        await settle()
        XCTAssertNil(model.pendingProcessingControl)
        XCTAssertEqual(model.errorMessage, "Recorder refused the discard.")

        try bridge.emitReply("skip_processing", state: "processing",
                             errorCode: "invalid_state",
                             text: "cannot skip_processing after the discard request")
        XCTAssertEqual(model.errorMessage, "Recorder refused the discard.",
                       "A superseded refusal event must not replace the newer failure")

        bridge.resumeSend(at: 0)
        await settle()
        XCTAssertEqual(model.errorMessage, "Recorder refused the discard.",
                       "An older same-run success must not clear the newer failure")
    }

    func testARequestAfterTheRunIsTerminalSendsNoCommand() async throws {
        let (bridge, model) = makeModel()
        try bridge.emit("state", state: "processing", ProcessingControlWire.session())
        try bridge.emit("pipeline_finished", state: "processing", ProcessingControlWire.finished)
        try bridge.emit("state", state: "stopped", ["session_id": ""])

        model.skipProcessing()
        await settle()

        XCTAssertEqual(bridge.processControls, [], "A terminal run must not send a Process control")
        XCTAssertNil(model.pendingProcessingControl)
        XCTAssertNil(model.errorMessage)
    }

    func testARequestOvertakenByTheRunEndSendsNoCommand() async throws {
        let (bridge, model) = makeModel()
        try bridge.emit("state", state: "processing", ProcessingControlWire.session())
        // The request is admitted, then the run ends before its send task runs.
        model.skipProcessing()
        try bridge.emit("pipeline_finished", state: "processing", ProcessingControlWire.finished)
        try bridge.emit("state", state: "stopped", ["session_id": ""])
        await settle()

        XCTAssertEqual(bridge.processControls, [], "An overtaken request must not reach the runtime")
        XCTAssertNil(model.pendingProcessingControl)
        XCTAssertNil(model.errorMessage)
    }

    func testACompletionFromAnOlderRunCannotDisturbTheNextRun() async throws {
        let (bridge, model) = makeModel()
        try bridge.emit("state", state: "processing", ProcessingControlWire.session())
        bridge.holdsSends = true
        model.skipProcessing()
        await bridge.waitForProcessControls(1)

        // The old run ends and a new one starts while the old send is suspended.
        try bridge.emit("pipeline_finished", state: "processing", ProcessingControlWire.finished)
        try bridge.emit("state", state: "stopped", ["session_id": ""])
        try bridge.emit("state", state: "recording", ProcessingControlWire.session("2026-10-13_10-00-00"))
        try bridge.emit("state", state: "processing", ProcessingControlWire.session("2026-10-13_10-00-00"))
        bridge.holdsSends = false
        model.skipProcessing()
        await bridge.waitForProcessControls(2)
        XCTAssertEqual(model.pendingProcessingControl, "skip")

        bridge.resumeSend(failingWith: ScarecrowBridgeClientError.commandFailed(
            "cannot skip_processing while runtime is stopped", code: "invalid_state"))
        await settle()

        XCTAssertEqual(bridge.processControls, ["skip_processing", "skip_processing"])
        XCTAssertEqual(model.pendingProcessingControl, "skip",
                       "The current run's request must survive the old completion")
        XCTAssertNil(model.errorMessage)
    }

    // MARK: Helpers

    private func makeModel() -> (bridge: ProcessingControlBridge, model: ScarecrowLocalRecorderViewModel) {
        let bridge = ProcessingControlBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge, microphonePermission: CaptureFakePermission())
        model.connectionState = .connected
        addTeardownBlock { @MainActor in model.disconnect() }
        return (bridge, model)
    }

    private func settle() async {
        for _ in 0..<60 {
            await Task.yield()
            try? await Task.sleep(for: .milliseconds(2))
        }
    }
}
