import Combine
import CryptoKit
import Foundation
import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowMacParityTests: XCTestCase {
    private func waitForAnnotationMutation(
        on model: ScarecrowLocalRecorderViewModel
    ) async {
        for _ in 0..<100 {
            if !model.isAnnotationMutationInFlight { return }
            await Task.yield()
        }
    }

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
            inputDevices: [.init(id: 4, name: "Studio Mic")], activeInputID: 4))

        let completed = expectation(description: "five legacy audio commands acknowledged")
        completed.expectedFulfillmentCount = 5
        bridge.onCommandCompleted = { name, _ in
            if ["switch_input", "mute", "gain", "flush"].contains(name) { completed.fulfill() }
        }
        defer { bridge.onCommandCompleted = nil }
        model.switchInput(to: 4)
        model.setMuted(source: "mic", muted: true)
        model.setMuted(source: "sys", muted: true)
        model.setGain(source: "mic", preset: "high")
        model.flush()
        await fulfillment(of: [completed], timeout: 2)

        XCTAssertTrue(model.supportsAudioControls)
        XCTAssertEqual(model.inputDevices, [.init(id: 4, name: "Studio Mic")])
        XCTAssertEqual(model.selectedInputID, 4)
        // Legacy acknowledgments confirm dispatch, not measured applied state.
        XCTAssertFalse(model.micMuted)
        XCTAssertFalse(model.systemMuted)
        XCTAssertEqual(model.micGain, "normal")
        XCTAssertEqual(model.pendingMicMute, true)
        XCTAssertEqual(model.pendingSystemMute, true)
        XCTAssertNil(model.captureSnapshot)
        let audioCommands = bridge.commands.filter { ["switch_input", "mute", "gain", "flush"].contains($0.0) }
        XCTAssertEqual(audioCommands.count, 5)
        XCTAssertEqual(audioCommands.filter { $0.0 == "switch_input" }.map { $0.1 }, [["device_id": "4"]])
        XCTAssertEqual(audioCommands.filter { $0.0 == "mute" && $0.1["source"] == "mic" }.map { $0.1 },
                       [["source": "mic", "muted": "true"]])
        XCTAssertEqual(audioCommands.filter { $0.0 == "mute" && $0.1["source"] == "sys" }.map { $0.1 },
                       [["source": "sys", "muted": "true"]])
        XCTAssertEqual(audioCommands.filter { $0.0 == "gain" }.map { $0.1 }, [["source": "mic", "preset": "high"]])
        XCTAssertEqual(audioCommands.filter { $0.0 == "flush" }.map { $0.1 }, [[:]])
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

    func testQuitPolicyConfirmsOnlyForActiveRecorderStates() {
        for state in [
            ScarecrowBridgeRuntimeState.recording,
            .paused,
            .processing,
        ] {
            XCTAssertTrue(ScarecrowMacQuitPolicy.requiresConfirmation(state: state))
        }

        for state in [
            ScarecrowBridgeRuntimeState.idle,
            .stopped,
            .discarded,
        ] {
            XCTAssertFalse(ScarecrowMacQuitPolicy.requiresConfirmation(state: state))
        }
    }

    func testApplicationTerminationDisconnectsTheRecorderBridge() {
        let bridge = ParityBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        let delegate = ScarecrowMacApplicationDelegate(recorder: model)

        delegate.applicationWillTerminate(Notification(name: .init("test-termination")))

        XCTAssertEqual(bridge.disconnectCount, 1)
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
        let markers = [
            "2026-08-30_14-00-00": Data(#"{"phase":"summarize"}"#.utf8),
            "2026-08-30_14-01-00": Data(#"{"phase":"awaiting-decision"}"#.utf8),
        ]
        for (name, marker) in markers {
            let session = root.appendingPathComponent(name)
            try FileManager.default.createDirectory(at: session, withIntermediateDirectories: true)
            try Data("audio".utf8).write(to: session.appendingPathComponent("audio.wav"))
            try Data("{}\n".utf8).write(to: session.appendingPathComponent("transcript.jsonl"))
            try marker.write(to: session.appendingPathComponent(".active"))
        }
        let rows = try ScarecrowMacRecordingCatalog(recordingsDirectory: root).load()
        XCTAssertEqual(Set(rows.map(\.processingState)), [.interrupted, .awaitingDecision])
        for (name, marker) in markers {
            let row = try XCTUnwrap(rows.first { $0.canonicalDirectoryName == name })
            let digest = SHA256.hash(data: marker).map { String(format: "%02x", $0) }.joined()
            XCTAssertEqual(row.recoveryDisposition, .legacyReprocess(markerDigest: digest))
            XCTAssertEqual(row.enabledActions, [.recover])
        }
        let awaitingDecision = try XCTUnwrap(
            rows.first { $0.processingState == .awaitingDecision })
        XCTAssertEqual(awaitingDecision.processingState.libraryLabel, "Awaiting a decision")
    }

    func testDeadOwnerNoPhaseRecoveryAndLiveOwnerReadOnlyVisibility() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: root) }
        let dead = root.appendingPathComponent("2026-09-21_10-42-29")
        let live = root.appendingPathComponent("2026-09-21_10-43-45")
        for session in [dead, live] {
            try FileManager.default.createDirectory(at: session, withIntermediateDirectories: true)
            try Data("audio".utf8).write(to: session.appendingPathComponent("audio.wav"))
            try Data("{}\n".utf8).write(to: session.appendingPathComponent("transcript.jsonl"))
        }
        try Data(#"{"owner":"local-capture","pid":2000000000}"#.utf8)
            .write(to: dead.appendingPathComponent(".active"))
        try Data("{\"owner\":\"local-capture\",\"pid\":\(ProcessInfo.processInfo.processIdentifier)}".utf8)
            .write(to: live.appendingPathComponent(".active"))

        let rows = try ScarecrowMacRecordingCatalog(recordingsDirectory: root).load()

        XCTAssertEqual(Set(rows.map(\.canonicalDirectoryName)), [dead.lastPathComponent, live.lastPathComponent])
        let interrupted = try XCTUnwrap(rows.first { $0.canonicalDirectoryName == dead.lastPathComponent })
        XCTAssertEqual(interrupted.processingState, .interruptedRecording)
        XCTAssertTrue(interrupted.enabledActions.contains(.recover))
        let active = try XCTUnwrap(rows.first { $0.canonicalDirectoryName == live.lastPathComponent })
        XCTAssertEqual(active.processingState, .active)
        XCTAssertTrue(active.enabledActions.isEmpty)
    }

    func testInterruptedRecordingWithIncompleteAudioStaysVisibleAsManualRecovery() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: root) }
        let session = root.appendingPathComponent("2026-09-21_10-42-29")
        try FileManager.default.createDirectory(at: session, withIntermediateDirectories: true)
        try Data("audio".utf8).write(to: session.appendingPathComponent("audio.wav"))
        try Data().write(to: session.appendingPathComponent("audio.wav.incomplete"))
        try Data("{}\n".utf8).write(to: session.appendingPathComponent("transcript.jsonl"))
        try Data(#"{"owner":"local-capture","pid":2000000000}"#.utf8)
            .write(to: session.appendingPathComponent(".active"))

        let row = try XCTUnwrap(
            ScarecrowMacRecordingCatalog(recordingsDirectory: root).load().first)

        XCTAssertEqual(row.processingState, .interruptedRecordingManual)
        XCTAssertTrue(row.enabledActions.contains(.recover))
    }

    func testQuickStopAndRecallCapabilitiesGating() async throws {
        let bridge = ParityBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        bridge.emitConnection(.connected)
        bridge.emit(.init(
            name: "capabilities", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            capabilities: ["commands", "audio_controls"]))

        XCTAssertFalse(model.supportsQuickStop)
        XCTAssertFalse(model.supportsSpeakerRecall)

        bridge.emit(.init(
            name: "status", state: .recording, text: "Recording", source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
        XCTAssertTrue(model.canStop)

        model.stopWithoutSummary()
        try await Task.sleep(for: .milliseconds(20))
        // The message must name the capability that is actually missing; with
        // audio_controls advertised, the generic audio-controls copy would lie.
        XCTAssertEqual(
            model.errorMessage,
            "This recorder does not advertise quick stop. Update or reconnect the local recorder.")
        XCTAssertFalse(bridge.commands.contains { $0.0 == "stop_without_summary" })

        model.recallSpeakers()
        try await Task.sleep(for: .milliseconds(20))
        XCTAssertFalse(bridge.commands.contains { $0.0 == "speaker_recall" })

        bridge.emit(.init(
            name: "capabilities", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            capabilities: ["commands", "quick_stop", "speaker_recall"]))

        XCTAssertTrue(model.supportsQuickStop)
        XCTAssertTrue(model.supportsSpeakerRecall)

        model.stopWithoutSummary()
        model.recallSpeakers()
        try await Task.sleep(for: .milliseconds(20))
        XCTAssertTrue(bridge.commands.contains { $0.0 == "stop_without_summary" })
        XCTAssertTrue(bridge.commands.contains { $0.0 == "speaker_recall" })
    }

    func testStopWithoutSummaryAndPipelineFinishedSavedWithoutSummary() {
        let bridge = ParityBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        bridge.emitConnection(.connected)
        bridge.emit(.init(
            name: "capabilities", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            capabilities: ["commands", "quick_stop"]))

        bridge.emit(.init(
            name: "pipeline_finished", state: .stopped, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            success: true, summarySkipped: true))

        XCTAssertEqual(model.processingProgress, "Saved without summary")
        XCTAssertEqual(model.status, "Saved without summary")
        XCTAssertNil(model.errorMessage)
    }

    func testMomentFlagsAllowEmptySubmissionWhileOthersRefuse() async throws {
        let bridge = ParityBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        bridge.emitConnection(.connected)
        bridge.emit(.init(
            name: "status", state: .recording, text: "Recording", source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))

        model.taskText = ""
        model.contextText = "   "
        model.noteText = ""
        model.speakerHints = "  "
        model.sessionName = ""

        model.submitTask()
        await waitForAnnotationMutation(on: model)
        model.submitContext()
        await waitForAnnotationMutation(on: model)
        model.submitNote()
        model.submitSpeakerHints()
        model.submitName()

        try await Task.sleep(for: .milliseconds(40))

        let taskCommands = bridge.commands.filter { $0.0 == "task" }
        let contextCommands = bridge.commands.filter { $0.0 == "context" }
        let noteCommands = bridge.commands.filter { $0.0 == "note" }
        let speakerCommands = bridge.commands.filter { $0.0 == "speaker" }
        let nameCommands = bridge.commands.filter { $0.0 == "name" }

        XCTAssertEqual(taskCommands.count, 1)
        XCTAssertEqual(taskCommands.first?.1["text"], "")
        XCTAssertEqual(contextCommands.count, 1)
        XCTAssertEqual(contextCommands.first?.1["text"], "")
        XCTAssertTrue(noteCommands.isEmpty)
        XCTAssertTrue(speakerCommands.isEmpty)
        XCTAssertTrue(nameCommands.isEmpty)

        model.noteText = "Important note"
        model.speakerHints = "Alice, Bob"
        model.sessionName = "Meeting 1"
        model.submitNote()
        await waitForAnnotationMutation(on: model)
        model.submitSpeakerHints()
        await waitForAnnotationMutation(on: model)
        model.submitName()
        await waitForAnnotationMutation(on: model)

        try await Task.sleep(for: .milliseconds(40))

        XCTAssertTrue(bridge.commands.contains { $0.0 == "note" && $0.1["text"] == "Important note" })
        XCTAssertTrue(bridge.commands.contains { $0.0 == "speaker" && $0.1["text"] == "Alice, Bob" })
        XCTAssertTrue(bridge.commands.contains { $0.0 == "name" && $0.1["text"] == "Meeting 1" })
    }

    func testWordCountUpdatesFromMeterEvent() {
        let bridge = ParityBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        XCTAssertEqual(model.wordCount, 0)

        bridge.emit(.init(
            name: "meter", state: .recording, text: nil, source: nil,
            micLevel: 0.4, systemLevel: 0.2, elapsed: 15.0, decision: nil,
            wordCount: 128))
        XCTAssertEqual(model.wordCount, 128)
        XCTAssertEqual(model.elapsed, 15.0)
    }

    func testSpeakerRecallPopulatesDraftAndNotice() {
        let bridge = ParityBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        bridge.emitConnection(.connected)

        bridge.emit(.init(
            name: "speaker_recall", state: .recording, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            recallHint: "sys:\"Prof. Davis\",Alex", recallPriorSession: "2026-01-15_session1"))

        XCTAssertEqual(model.speakerHints, "sys:\"Prof. Davis\",Alex")
        XCTAssertEqual(model.speakerRecallNotice, "Recalled from 2026-01-15_session1")

        bridge.emit(.init(
            name: "speaker_recall", state: .recording, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            recallHint: nil, recallPriorSession: nil))

        XCTAssertEqual(model.speakerRecallNotice, "No prior speakers found")
    }

    func testSpeakerDecisionSuggestionAndPrefillAcceptance() async throws {
        let bridge = ParityBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        let suggestion = ScarecrowBridgeDecisionSuggestion(name: "Alice", confidence: "looks like", score: 0.95)
        let request = ScarecrowBridgeDecisionRequest(
            id: "spk-1",
            kind: "speaker",
            prompt: "Identify speaker 1",
            options: ["Alice", "Bob"],
            suggestion: suggestion,
            prefill: "Alice Smith")

        bridge.emit(.init(
            name: "decision_request", state: .processing, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: request))

        XCTAssertEqual(model.pendingDecision, request)
        XCTAssertEqual(model.decisionText, "Alice", "A confident voice match outranks the participant-order guess")
        XCTAssertEqual(model.pendingDecision?.suggestion?.displayLabel, "Looks like Alice (0.95)")

        model.acceptSpeakerSuggestion()
        try await Task.sleep(for: .milliseconds(30))

        XCTAssertEqual(bridge.decisions.count, 1)
        XCTAssertEqual(bridge.decisions.first?.0.id, "spk-1")
        XCTAssertEqual(bridge.decisions.first?.1, "Alice")
        XCTAssertEqual(bridge.decisions.first?.2, true)
    }

    func testWeakVoiceMatchKeepsTheParticipantPrefill() {
        let bridge = ParityBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        let request = ScarecrowBridgeDecisionRequest(
            id: "spk-2",
            kind: "speaker",
            prompt: "Identify speaker 2",
            options: ["Alice", "Bob"],
            suggestion: .init(name: "Alice", confidence: "possibly", score: 0.6),
            prefill: "Bob")

        bridge.emit(.init(
            name: "decision_request", state: .processing, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: request))

        XCTAssertEqual(model.decisionText, "Bob")
    }

    /// Segment banners are no longer a full-width special case -- every event
    /// line is routed to the system-messages column like any other.
    func testSegmentBannersRouteToTheSystemMessageColumn() {
        let rows = ScarecrowTranscriptBucket.rows(from: [
            .init(lane: .event, text: "segment 2 (60m)", elapsed: 1),
            .init(lane: .microphone, text: "segment 2 is great", elapsed: 2),
        ])
        XCTAssertEqual(rows.count, 1)
        XCTAssertEqual(rows[0].events, ["segment 2 (60m)"])
        XCTAssertEqual(rows[0].microphone, ["segment 2 is great"])
        XCTAssertTrue(rows[0].system.isEmpty)
    }

    /// Meter events during recording must not fire model objectWillChange, but
    /// must update telemetry and publish telemetry objectWillChange.
    func testMeterTicksDoNotInvalidateModelButUpdateTelemetry() {
        let bridge = ParityBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        bridge.emitConnection(.connected)
        bridge.emit(.init(
            name: "status", state: .recording, text: "Recording", source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
        XCTAssertEqual(model.runtimeState, .recording)

        var modelChanges = 0
        let modelCancellable = model.objectWillChange.sink { _ in
            modelChanges += 1
        }
        defer { modelCancellable.cancel() }

        var telemetryChanges = 0
        let telemetryCancellable = model.telemetry.objectWillChange.sink { _ in
            telemetryChanges += 1
        }
        defer { telemetryCancellable.cancel() }

        for i in 1...12 {
            bridge.emit(.init(
                name: "meter", state: .recording, text: nil, source: nil,
                micLevel: Double(i) * 0.05,
                systemLevel: Double(i) * 0.04,
                elapsed: Double(i) * 0.1,
                decision: nil,
                wordCount: i * 5))
        }

        XCTAssertEqual(modelChanges, 0)
        XCTAssertGreaterThanOrEqual(telemetryChanges, 12)
        XCTAssertEqual(model.telemetry.micLevel, 0.6, accuracy: 0.001)
        XCTAssertEqual(model.telemetry.systemLevel, 0.48, accuracy: 0.001)
        XCTAssertEqual(model.telemetry.elapsed, 1.2, accuracy: 0.001)
        XCTAssertEqual(model.telemetry.wordCount, 60)
        XCTAssertEqual(model.micLevel, 0.6, accuracy: 0.001)
        XCTAssertEqual(model.systemLevel, 0.48, accuracy: 0.001)
        XCTAssertEqual(model.elapsed, 1.2, accuracy: 0.001)
        XCTAssertEqual(model.wordCount, 60)

        // Telemetry writes skip equal values: emitting unchanged values causes no telemetry change.
        let lastMic = model.telemetry.micLevel
        let lastSystem = model.telemetry.systemLevel
        let lastElapsed = model.telemetry.elapsed
        let lastWordCount = model.telemetry.wordCount
        let telemetryBeforeEqual = telemetryChanges
        bridge.emit(.init(
            name: "meter", state: .recording, text: nil, source: nil,
            micLevel: lastMic,
            systemLevel: lastSystem,
            elapsed: lastElapsed,
            decision: nil,
            wordCount: lastWordCount))
        XCTAssertEqual(telemetryChanges, telemetryBeforeEqual)
        XCTAssertEqual(modelChanges, 0)

        // A real state change still triggers model emission.
        bridge.emit(.init(
            name: "status", state: .paused, text: "Paused", source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
        XCTAssertGreaterThan(modelChanges, 0)
        XCTAssertEqual(model.runtimeState, .paused)
    }
}

@MainActor
private final class ParityBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var commands: [(String, [String: String])] = []
    var decisions: [(ScarecrowBridgeDecisionRequest, String, Bool, String?)] = []
    var error: Error?
    var onCommandCompleted: ((String, [String: String]) -> Void)?
    private(set) var disconnectCount = 0

    func connect() async {}
    func disconnect() { disconnectCount += 1 }
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {
        commands.append((command, payload))
        if let error { throw error }
        onCommandCompleted?(command, payload)
    }
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {
        decisions.append((request, value, accepted, note))
        if let error { throw error }
    }
    func emit(_ event: ScarecrowBridgeEvent) { onEvent?(event) }
    func emitConnection(_ state: ScarecrowBridgeConnectionState) { onConnectionState?(state) }
}
