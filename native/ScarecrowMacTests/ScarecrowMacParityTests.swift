import Foundation
import XCTest
import ScarecrowMac

@MainActor
final class ScarecrowMacParityTests: XCTestCase {
    func testNegotiatedControlsInventoryMuteGainFlushAndSwitchRoundTrip() async throws {
        let bridge = ParityBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        bridge.emitConnection(.connected)
        bridge.emit(.init(
            name: "capabilities", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            capabilities: ["commands", "audio_controls", "input_devices", "processing_recovery", "decisions"]))
        bridge.emit(.init(
            name: "input_devices", state: .recording, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            inputDevices: [.init(id: 4, name: "Studio Mic")]))

        model.switchInput(to: 4)
        model.setMuted(source: "mic", muted: true)
        model.setMuted(source: "sys", muted: true)
        model.setGain(source: "mic", preset: "high")
        model.flush()
        try await Task.sleep(for: .milliseconds(40))

        XCTAssertTrue(model.supportsAudioControls)
        XCTAssertEqual(model.inputDevices, [.init(id: 4, name: "Studio Mic")])
        XCTAssertEqual(model.selectedInputID, 4)
        XCTAssertTrue(model.micMuted)
        XCTAssertTrue(model.systemMuted)
        XCTAssertEqual(model.micGain, "high")
        XCTAssertTrue(bridge.commands.contains { $0.0 == "switch_input" && $0.1["device_id"] == "4" })
        XCTAssertTrue(bridge.commands.contains { $0.0 == "flush" })
    }

    func testUnsupportedCapabilitiesAndProcessingProgressAreTruthful() {
        let bridge = ParityBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        bridge.emitConnection(.connected)
        bridge.emit(.init(name: "capabilities", state: nil, text: nil, source: nil, micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil, capabilities: ["commands"]))
        XCTAssertFalse(model.supportsAudioControls)
        XCTAssertFalse(model.supportsInputSelection)
        XCTAssertNotNil(model.unsupportedCapabilityMessage)
        bridge.emit(.init(name: "status", state: .processing, text: "Generating PDF report…", source: nil, micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
        XCTAssertEqual(model.processingProgress, "Generating PDF report…")
        bridge.emit(.init(name: "warning", state: .processing, text: "Post-processing incomplete", source: nil, micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
        bridge.emit(.init(name: "pipeline_finished", state: .processing, text: nil, source: nil, micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil, success: false))
        XCTAssertNil(model.processingProgress)
        XCTAssertEqual(model.errorMessage, "Post-processing incomplete")
        bridge.emit(.init(name: "status", state: .processing, text: "Retrying summary…", source: nil, micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
        XCTAssertEqual(model.processingProgress, "Retrying summary…")
        XCTAssertNil(model.errorMessage)
    }

    func testDurableDecisionFailureRetainsPendingRequestForRetry() async throws {
        let bridge = ParityBridge()
        bridge.error = ScarecrowBridgeClientError.commandFailed("save failed")
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        let request = ScarecrowBridgeDecisionRequest(id: "summary-1", kind: "summary", prompt: "Accept?", options: ["accept"], summary: "A real summary.")
        bridge.emit(.init(name: "decision_request", state: .processing, text: nil, source: nil, micLevel: nil, systemLevel: nil, elapsed: nil, decision: request))
        model.resolveDecision(accepted: true)
        try await Task.sleep(for: .milliseconds(30))
        XCTAssertEqual(model.pendingDecision, request)
        XCTAssertNotNil(model.errorMessage)
    }

    func testFailedAudioControlsRollBackOptimisticStateAndPreserveRuntimeStatus() async throws {
        let bridge = ParityBridge()
        bridge.error = ScarecrowBridgeClientError.commandFailed("rejected")
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        bridge.emitConnection(.connected)
        model.switchInput(to: 9)
        model.setMuted(source: "mic", muted: true)
        model.setGain(source: "mic", preset: "high")
        try await Task.sleep(for: .milliseconds(40))
        XCTAssertNil(model.selectedInputID)
        XCTAssertFalse(model.micMuted)
        XCTAssertEqual(model.micGain, "normal")
        XCTAssertEqual(model.status, "Local recorder ready")

        bridge.emit(.init(name: "status", state: .recording, text: "Recording", source: nil, micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
        bridge.emit(.init(name: "command_error", state: .recording, text: "mute rejected", source: nil, micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
        XCTAssertEqual(model.status, "Recording")
        XCTAssertEqual(model.errorMessage, "mute rejected")
    }

    func testCatalogAcceptsCanonicalArtifactsAndRejectsOutsideLibrary() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        let session = root.appendingPathComponent("2026-08-30_14-00-00")
        try FileManager.default.createDirectory(at: session, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        for name in ["audio.wav", "transcript.jsonl", "summary.md", "summary.html", "summary.pdf"] {
            try Data("x".utf8).write(to: session.appendingPathComponent(name))
        }
        let catalog = ScarecrowMacRecordingCatalog(recordingsDirectory: root)
        let row = try XCTUnwrap(catalog.load().first)
        XCTAssertEqual(Set(row.artifacts.map(\.kind)), Set(ScarecrowMacRecordingRow.Artifact.Kind.allCases))

        let outside = root.deletingLastPathComponent().appendingPathComponent("outside")
        try FileManager.default.createDirectory(at: outside, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: outside) }
        try Data("x".utf8).write(to: outside.appendingPathComponent("summary.md"))
        XCTAssertTrue(catalog.canonicalArtifacts(in: outside).isEmpty)

        let externalSummary = outside.appendingPathComponent("external-summary.md")
        try Data("private".utf8).write(to: externalSummary)
        let linkedSummary = session.appendingPathComponent("summary.md")
        try FileManager.default.removeItem(at: linkedSummary)
        try FileManager.default.createSymbolicLink(at: linkedSummary, withDestinationURL: externalSummary)
        XCTAssertFalse(catalog.canonicalArtifacts(in: session).contains(where: {
            $0.kind == ScarecrowMacRecordingRow.Artifact.Kind.summary
        }))
    }

    func testInterruptedAndAwaitingDecisionSessionsExposeRecovery() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: root) }
        for (name, phase) in [("2026-08-30_14-00-00", "summarize"), ("2026-08-30_14-01-00", "awaiting-decision")] {
            let session = root.appendingPathComponent(name)
            try FileManager.default.createDirectory(at: session, withIntermediateDirectories: true)
            try Data("audio".utf8).write(to: session.appendingPathComponent("audio.wav"))
            try Data("{}\n".utf8).write(to: session.appendingPathComponent("transcript.jsonl"))
            try Data("{\"phase\":\"\(phase)\"}".utf8).write(to: session.appendingPathComponent(".active"))
        }
        let rows = try ScarecrowMacRecordingCatalog(recordingsDirectory: root).load()
        XCTAssertEqual(Set(rows.map(\.processingState)), [.interrupted, .awaitingDecision])
        XCTAssertTrue(rows.allSatisfy { $0.enabledActions.contains(.recover) && $0.enabledActions.contains(.reprocess) })
    }
}

@MainActor
private final class ParityBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var commands: [(String, [String: String])] = []
    var error: Error?

    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {
        commands.append((command, payload))
        if let error { throw error }
    }
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {
        if let error { throw error }
    }
    func emit(_ event: ScarecrowBridgeEvent) { onEvent?(event) }
    func emitConnection(_ state: ScarecrowBridgeConnectionState) { onConnectionState?(state) }
}
