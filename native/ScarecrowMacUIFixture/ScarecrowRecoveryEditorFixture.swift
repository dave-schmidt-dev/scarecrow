import CryptoKit
import Darwin
import Foundation
import ScarecrowShared

enum FixtureScenario: String {
    case metadataRetry = "metadata-retry"
    case voicesRetry = "voices-retry"
    case recoverySuccess = "recovery-success"
    case recoveryRefusal = "recovery-refusal"
    case captureFollow = "capture-follow"

    static func resolve(_ environment: [String: String]) -> FixtureScenario? {
        guard let value = environment["SCARECROW_UI_SCENARIO"], !value.isEmpty else { return nil }
        guard let scenario = FixtureScenario(rawValue: value) else {
            fatalError("Unsupported synthetic fixture scenario")
        }
        return scenario
    }

    var sessionID: String? {
        switch self {
        case .metadataRetry: return "2026-10-08_12-00-01"
        case .recoverySuccess: return "2026-10-08_12-00-03"
        case .recoveryRefusal: return "2026-10-08_12-00-04"
        case .voicesRetry, .captureFollow: return nil
        }
    }

    var visibleSessionIDs: Set<String> {
        var values = Set(sessionID.map { [$0] } ?? [])
        if self == .recoverySuccess { values.insert("2026-10-08_12-00-05") }
        return values
    }
}

enum FixtureScenarioSupport {
    static let initialMetadata = Data("{\"2026-10-08_12-00-01\":{\"details\":\"Original details\",\"displayTitle\":\"Original\"}}".utf8)
    static let syntheticManifest = Data("{\"fixture\":\"synthetic\",\"schema\":\"scarecrow.fixture.manifest.v1\"}\n".utf8)
    static let syntheticAudio = makeWave()
    static let syntheticTranscript = Data("{\"type\":\"transcript\",\"text\":\"synthetic fixture\",\"source\":\"mic\",\"elapsed\":0}\n".utf8)

    static func prepare(_ scenario: FixtureScenario, recordingsDirectory: URL) throws {
        let manager = FileManager.default
        try manager.createDirectory(at: recordingsDirectory, withIntermediateDirectories: false)
        guard let sessionID = scenario.sessionID else { return }
        let session = recordingsDirectory.appendingPathComponent(sessionID, isDirectory: true)
        try manager.createDirectory(at: session, withIntermediateDirectories: false)
        try syntheticAudio.write(to: session.appendingPathComponent("audio.wav"), options: .atomic)
        try syntheticTranscript.write(to: session.appendingPathComponent("transcript.jsonl"), options: .atomic)
        if scenario == .metadataRetry {
            try syntheticManifest.write(to: session.appendingPathComponent("manifest.json"), options: .atomic)
            try initialMetadata.write(to: recordingsDirectory.appendingPathComponent(
                ScarecrowMacRecordingMetadataStore.sidecarName), options: .atomic)
            try manager.setAttributes([.posixPermissions: NSNumber(value: 0o500)],
                ofItemAtPath: recordingsDirectory.path)
        } else {
            let phase = scenario == .recoverySuccess ? "awaiting-decision" : "compress"
            let marker = Data("{\"phase\":\"\(phase)\",\"pid\":2000000000,\"fixture\":\"synthetic\"}\n".utf8)
            try marker.write(to: session.appendingPathComponent(".active"), options: .atomic)
        }
        if scenario == .recoverySuccess {
            let manual = recordingsDirectory.appendingPathComponent("2026-10-08_12-00-05", isDirectory: true)
            try manager.createDirectory(at: manual, withIntermediateDirectories: false)
            try Data("{}".utf8).write(to: manual.appendingPathComponent(".active"), options: .atomic)
            try Data().write(to: manual.appendingPathComponent("audio.wav.partial"), options: .atomic)
        }
    }

    static func manifest(scenario: FixtureScenario?, root: URL) -> [[String: Any]] {
        guard let scenario else { return [] }
        var paths: [String] = []
        if let sessionID = scenario.sessionID {
            let prefix = "recordings/\(sessionID)/"
            paths += [prefix + "audio.wav", prefix + "transcript.jsonl"]
            if scenario == .metadataRetry { paths.append(prefix + "manifest.json") }
            if scenario == .recoverySuccess || scenario == .recoveryRefusal {
                paths += [prefix + ".active", prefix + ".native-pipeline.json"]
            }
        }
        if scenario == .recoverySuccess {
            paths += ["recordings/2026-10-08_12-00-05/.active",
                      "recordings/2026-10-08_12-00-05/audio.wav.partial"]
        }
        if scenario == .metadataRetry || FileManager.default.fileExists(atPath:
            root.appendingPathComponent("recordings/\(ScarecrowMacRecordingMetadataStore.sidecarName)").path) {
            paths.append("recordings/\(ScarecrowMacRecordingMetadataStore.sidecarName)")
        }
        return paths.sorted().compactMap { relative in
            let url = root.appendingPathComponent(relative)
            var info = stat()
            guard lstat(url.path, &info) == 0, (info.st_mode & S_IFMT) == S_IFREG,
                  let bytes = try? Data(contentsOf: url), bytes.count <= sizeLimit(relative) else { return nil }
            return ["path": relative, "size": bytes.count, "sha256": digest(bytes)]
        }
    }

    static func digest(_ data: Data) -> String {
        SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }

    static func regularBytes(_ url: URL, limit: Int) -> Data? {
        var info = stat()
        guard lstat(url.path, &info) == 0, (info.st_mode & S_IFMT) == S_IFREG,
              info.st_size >= 0, info.st_size <= limit else { return nil }
        return try? Data(contentsOf: url, options: .mappedIfSafe)
    }

    static func makeWave() -> Data {
        var bytes = Data("RIFF".utf8)
        bytes.appendLE(UInt32(38))
        bytes.append(Data("WAVEfmt ".utf8))
        bytes.appendLE(UInt32(16)); bytes.appendLE(UInt16(1)); bytes.appendLE(UInt16(1))
        bytes.appendLE(UInt32(16_000)); bytes.appendLE(UInt32(32_000))
        bytes.appendLE(UInt16(2)); bytes.appendLE(UInt16(16))
        bytes.append(Data("data".utf8)); bytes.appendLE(UInt32(2)); bytes.append(contentsOf: [0, 0])
        return bytes
    }

    private static func sizeLimit(_ path: String) -> Int {
        if path.hasSuffix("audio.wav") { return 64 }
        if path.hasSuffix("transcript.jsonl") { return 1_024 }
        if path.hasSuffix("manifest.json") { return 1_024 }
        if path.hasSuffix(".active") { return 4_096 }
        if path.hasSuffix(".native-pipeline.json") { return 1_024 }
        if path.hasSuffix(".partial") { return 1_024 }
        return 4_096
    }
}

private extension Data {
    mutating func appendLE<T: FixedWidthInteger>(_ value: T) {
        var little = value.littleEndian
        Swift.withUnsafeBytes(of: &little) { append(contentsOf: $0) }
    }
}

/// Synthetic transport used only by the owned visible fixture process.
@MainActor
final class FixtureBridge: ScarecrowBridgeServing, ScarecrowComponentCommandServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var listeners: [UUID: @MainActor (ScarecrowBridgeConnectionState) -> Void] = [:]
    let directory: URL
    let recordingsDirectory: URL
    let nonce: String
    let scenario: FixtureScenario?
    let extremes: Bool
    var calls: [String] = []
    var revision = 0
    var asset: [String: Any]?
    private var recoveryAudit: [String: Any]?
    private var voiceName = "Ada"
    private var voiceRevision = 1
    private var voiceRenameAttempts: [[String: Any]] = []
    private var voiceRenameCount = 0
    private var metadataRelease: [String: Any]?
    private var manualMarkerCleanup: [String: Any]?
    private var recoveryValidationRelease: [String: Any]?
    private var recoveryValidationContinuation: CheckedContinuation<Void, Error>?
    private var captureFollowAudit: [String: Any]?
    private var captureFollowSeededRows = false
    private var captureFollowState: ScarecrowBridgeRuntimeState = .idle
    private let routingFixture = CaptureRoutingFixture()

    init(directory: URL, recordingsDirectory: URL, nonce: String,
         scenario: FixtureScenario?, extremes: Bool) {
        self.directory = directory; self.recordingsDirectory = recordingsDirectory
        self.nonce = nonce; self.scenario = scenario; self.extremes = extremes
        if scenario == .captureFollow {
            captureFollowAudit = ["seeded_rows": 0, "appended_rows": 0,
                "seed_batches": 0,
                "append_request_id": NSNull(), "idle_entered": false,
                "idle_request_id": NSNull(), "annotation_snapshot_reads": 0,
                "follow_transitions": [Bool](),
                "screen_frame": NSNull(), "visible_frame": NSNull(), "window_frame": NSNull(),
                "annotation_snapshot_payload_shape": NSNull(),
                "session_id": "capture-follow", "live_speaker_snapshot_reads": 0,
                "live_speaker_snapshot_payload_shape": NSNull(),
                "live_summary_snapshot_reads": 0,
                "live_summary_snapshot_payload_shape": NSNull()]
        }
        if scenario == .recoverySuccess || scenario == .recoveryRefusal {
            let sessionID = scenario!.sessionID!
            let markerURL = recordingsDirectory.appendingPathComponent(sessionID).appendingPathComponent(".active")
            let marker = FixtureScenarioSupport.regularBytes(markerURL, limit: 4_096) ?? Data()
            recoveryAudit = ["session_id": sessionID,
                "selected_marker_sha256": FixtureScenarioSupport.digest(marker), "command_count": 0,
                "confirmed_command_count": 0, "commands": [[String: Any]](),
                "pipeline_finished": false, "success": false,
                "admission_pending": false,
                "marker_reconciliation": ["active_before_sha256": FixtureScenarioSupport.digest(marker),
                    "pipeline_before_sha256": NSNull(), "active_claimed_sha256": NSNull(),
                    "pipeline_created_sha256": NSNull(), "active_after_sha256": FixtureScenarioSupport.digest(marker),
                    "pipeline_after_sha256": NSNull(), "active_after_present": true,
                    "pipeline_after_present": false]]
        }
    }

    func connect() async {
        onConnectionState?(.connected)
        for callback in listeners.values { callback(.connected) }
        if scenario == .captureFollow {
            onEvent?(.init(name: "capabilities", state: .recording, text: nil, source: nil,
                micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
                capabilities: ["capture_snapshot", "capture_preferences_update", "capture_routing_details_v1"]))
        }
        if scenario == .captureFollow, !captureFollowSeededRows {
            captureFollowSeededRows = true
            captureFollowState = .recording
            emitCaptureFollowRows(1...80)
            captureFollowAudit?["seeded_rows"] = 80
            captureFollowAudit?["seed_batches"] = 1
            audit()
        }
        if scenario == .voicesRetry {
            onEvent?(.init(name: "capabilities", state: .idle, text: nil, source: nil,
                micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
                capabilities: [ScarecrowVoiceWire.inferenceCapability]))
        }
        if scenario == .recoverySuccess || scenario == .recoveryRefusal {
            let count = scenario == .recoverySuccess ? 2 : 1
            let noun = count == 1 ? "recording" : "recordings"
            onEvent?(.init(name: "warning", state: .idle,
                text: "\(count) interrupted legacy \(noun) need review.", source: nil,
                micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
                recoveryKind: "legacy", recoveryCount: count))
        }
    }
    func disconnect() { onConnectionState?(.disconnected) }
    func reconfigure(recordingsDirectory: URL) async {
        precondition(recordingsDirectory.standardizedFileURL == self.recordingsDirectory.standardizedFileURL)
    }

    func send(command: String, payload: [String: String]) async throws {
        if scenario == .captureFollow, ["capture_snapshot", "capture_preferences_update"].contains(command) {
            let snapshot = try routingFixture.reply(command: command, payload: payload)
            onEvent?(.init(name: "command_response", state: captureFollowState, text: nil, source: nil,
                micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil, success: true,
                requestID: UUID().uuidString, responseCommand: command, captureSnapshot: snapshot))
            audit()
            return
        }
        if scenario == .captureFollow, command == "annotations" {
            guard payload.isEmpty,
                  let reads = nextCaptureFollowRead("annotation_snapshot_reads") else {
                fatalError("Forbidden Capture follow annotation request shape")
            }
            captureFollowAudit?["annotation_snapshot_reads"] = reads
            captureFollowAudit?["annotation_snapshot_payload_shape"] = "empty"
            onEvent?(.init(name: "annotation_snapshot", state: captureFollowState, text: nil, source: nil,
                micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
                success: true, annotations: [], annotationRevision: 1,
                annotationSessionID: "capture-follow", responseCommand: "annotations"))
            audit()
            return
        }
        guard command == "recover", scenario == .recoverySuccess || scenario == .recoveryRefusal,
              let sessionID = scenario?.sessionID, payload.count == 3,
              payload["session_dir"] == sessionID, payload["action"] == "reprocess_legacy",
              let digest = payload["expected_marker_digest"],
              let marker = FixtureScenarioSupport.regularBytes(
                recordingsDirectory.appendingPathComponent(sessionID).appendingPathComponent(".active"), limit: 4_096),
              FixtureScenarioSupport.digest(marker) == digest else {
            fatalError("Forbidden or mismatched runtime command in fixture: \(command)")
        }
        var commandList = recoveryAudit?["commands"] as? [[String: Any]] ?? []
        commandList.append(["name": command, "payload": payload])
        recoveryAudit?["commands"] = commandList
        recoveryAudit?["command_count"] = commandList.count
        recoveryAudit?["confirmed_command_count"] = commandList.count
        recoveryAudit?["admission_pending"] = true
        audit()
        try await awaitRecoveryValidationRelease(sessionID: sessionID, marker: marker)
        if scenario == .recoveryRefusal {
            recoveryAudit?["admission_pending"] = false
            recoveryAudit?["pipeline_finished"] = false
            recoveryAudit?["success"] = false
            audit()
            throw ScarecrowBridgeClientError.commandFailed(
                "Synthetic legacy reprocessing refusal; original recovery files were retained.")
        }
        try simulateSuccessfulReconciliation(sessionID: sessionID, originalMarker: marker)
    }

    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool,
                      note: String?) async throws {
        fatalError("Forbidden owner decision in fixture")
    }

    func sendDocumentCommand(name: String, payload: [String: Any], requestID: String) async throws
        -> ScarecrowRecordingDocumentResponse {
        if name == "recording_trash_status" {
            guard payload.isEmpty, UUID(uuidString: requestID)?.uuidString == requestID else {
                fatalError("Forbidden synthetic trash status request shape")
            }
            return .init(requestID: requestID, command: name, ok: true, state: "idle",
                payload: ["schema": 1, "intents": [[String: Any]]()])
        }
        if name == ScarecrowVoiceWire.referenceCommand, scenario == .voicesRetry {
            return try voiceResponse(payload: payload, requestID: requestID)
        }
        if scenario == .captureFollow, name == "live_speaker_op" {
            guard UUID(uuidString: requestID)?.uuidString == requestID,
                  payload.count == 1, payload["op"] as? String == "snapshot",
                  let reads = nextCaptureFollowRead("live_speaker_snapshot_reads") else {
                fatalError("Forbidden Capture follow speaker request shape")
            }
            captureFollowAudit?["live_speaker_snapshot_reads"] = reads
            captureFollowAudit?["live_speaker_snapshot_payload_shape"] = "snapshot"
            audit()
            return .init(requestID: requestID, command: name, ok: true, state: captureFollowState.rawValue,
                payload: ["session_id": "capture-follow", "op_id": NSNull(),
                    "speakers": [[String: Any]](), "assignments": [String: String](),
                    "notices": 0, "splits": [String: Any]()])
        }
        if scenario == .captureFollow, name == "live_summary_snapshot" {
            guard UUID(uuidString: requestID)?.uuidString == requestID,
                  payload.count == 1, payload["session_id"] as? String == "capture-follow",
                  let reads = nextCaptureFollowRead("live_summary_snapshot_reads") else {
                fatalError("Forbidden Capture follow summary request shape")
            }
            captureFollowAudit?["live_summary_snapshot_reads"] = reads
            captureFollowAudit?["live_summary_snapshot_payload_shape"] = "session-id-only"
            audit()
            return .init(requestID: requestID, command: name, ok: true, state: captureFollowState.rawValue,
                payload: ["ok": true, "revision": 0])
        }
        if name == "recording_document", let sessionID = payload["session_id"] as? String,
           scenario?.visibleSessionIDs.contains(sessionID) == true {
            throw ScarecrowBridgeClientError.unsupportedDocuments
        }
        fatalError("Forbidden document command in fixture: \(name)")
    }

    func subscribeComponentConnectionStates(
        _ callback: @escaping @MainActor (ScarecrowBridgeConnectionState) -> Void
    ) -> ScarecrowBridgeCancellable {
        let id = UUID(); listeners[id] = callback
        return ScarecrowBridgeAnyCancellable { [weak self] in
            Task { @MainActor in self?.listeners.removeValue(forKey: id) }
        }
    }

    func sendComponentCommand(name: String, payload: [String: Any], requestID: String,
                              timeout: TimeInterval) async throws -> ScarecrowRecordingDocumentResponse {
        guard ["component_settings", "component_inspect", "component_select", "component_clear"].contains(name),
              let generation = payload["generation"], timeout > 0, timeout <= 30 else {
            fatalError("Forbidden component command in fixture")
        }
        calls.append(name)
        defer { audit() }
        var body: [String: Any] = ["request_id": requestID, "generation": generation, "load_verified": false]
        if name == "component_inspect" {
            guard let path = payload["path"] as? String else { throw FixtureError.invalid }
            body["asset"] = makeAsset(path: path)
        } else {
            if name == "component_select" {
                guard payload["expected_revision"] as? Int == revision,
                      let path = payload["path"] as? String else { throw FixtureError.invalid }
                guard payload["verify"] as? Bool == false else { throw FixtureError.ownerUnavailable }
                asset = makeAsset(path: path); revision += 1
            }
            if name == "component_clear" {
                guard payload["expected_revision"] as? Int == revision else { throw FixtureError.invalid }
                if asset != nil { asset = nil; revision += 1 }
            }
            body["selection"] = ["revision": revision, "asset": asset as Any? ?? NSNull(),
                                 "receipt": NSNull(), "invalidated": false]
            body["applies_to"] = "next_summary_admission"
        }
        return .init(requestID: requestID, command: name, ok: true, state: "idle",
                     payloadData: try JSONSerialization.data(withJSONObject: body))
    }

    func processPendingControlRequests() {
        guard scenario == .captureFollow || scenario == .metadataRetry
                || scenario == .recoverySuccess || scenario == .recoveryRefusal,
              let files = try? FileManager.default.contentsOfDirectory(at: directory, includingPropertiesForKeys: nil)
        else { return }
        for file in files where file.lastPathComponent.hasPrefix("fixture-control-")
            && file.lastPathComponent.hasSuffix(".request.json") {
            let requestID = String(file.lastPathComponent.dropFirst("fixture-control-".count)
                .dropLast(".request.json".count))
            guard UUID(uuidString: requestID)?.uuidString == requestID,
                  file.lastPathComponent == "fixture-control-\(requestID).request.json",
                  let data = FixtureScenarioSupport.regularBytes(file, limit: 4_096),
                  let request = try? JSONSerialization.jsonObject(with: data) as? [String: String] else { continue }
            if scenario == .captureFollow,
               let operation = request["operation"],
               request == ["nonce": nonce, "request_id": requestID, "scenario": "capture-follow", "operation": operation],
               routingFixture.transition(operation, requestID: requestID) {
                do { try FileManager.default.removeItem(at: file); audit() }
                catch { fatalError("Cannot consume synthetic routing control") }
            } else if scenario == .metadataRetry,
               request == ["nonce": nonce, "request_id": requestID,
                   "scenario": FixtureScenario.metadataRetry.rawValue,
                   "operation": "release-metadata-blocker"] {
                releaseMetadataBlocker(requestID: requestID, requestFile: file)
            } else if scenario == .captureFollow,
                      captureFollowAudit?["appended_rows"] as? Int == 0,
                      request == ["nonce": nonce, "request_id": requestID,
                          "scenario": FixtureScenario.captureFollow.rawValue,
                          "operation": "append-late-transcript"] {
                appendLateCaptureFollowRows(requestID: requestID, requestFile: file)
            } else if scenario == .captureFollow,
                      captureFollowAudit?["appended_rows"] as? Int == 2,
                      captureFollowAudit?["idle_entered"] as? Bool == false,
                      request == ["nonce": nonce, "request_id": requestID,
                          "scenario": FixtureScenario.captureFollow.rawValue,
                          "operation": "enter-idle"] {
                enterIdleCaptureFollow(requestID: requestID, requestFile: file)
            } else if scenario == .recoverySuccess,
                      request == ["nonce": nonce, "request_id": requestID,
                          "scenario": FixtureScenario.recoverySuccess.rawValue,
                          "operation": "remove-manual-fixture-marker"] {
                removeManualFixtureMarker(requestID: requestID, requestFile: file)
            } else if scenario == .recoverySuccess || scenario == .recoveryRefusal,
                      request == ["nonce": nonce, "request_id": requestID,
                          "scenario": scenario!.rawValue,
                          "operation": "release-recovery-validation"] {
                releaseRecoveryValidation(requestID: requestID, requestFile: file)
            }
        }
    }

    func audit() {
        var body: [String: Any] = ["nonce": nonce, "pid": ProcessInfo.processInfo.processIdentifier,
            "bundle_id": Bundle.main.bundleIdentifier!, "executable": Bundle.main.executableURL!.path,
            "calls": calls, "revision": revision, "asset_path": asset?["path"] ?? NSNull(),
            "forbidden_commands": [], "synthetic": true,
            "records_manifest": FixtureScenarioSupport.manifest(scenario: scenario, root: directory)]
        if let scenario { body["scenario"] = scenario.rawValue }
        if let metadataRelease { body["metadata_retry_release"] = metadataRelease }
        if scenario == .metadataRetry, metadataRelease == nil { body["metadata_retry_release"] = NSNull() }
        if let recoveryAudit { body["recovery"] = recoveryAudit }
        if let recoveryValidationRelease { body["recovery_validation_release"] = recoveryValidationRelease }
        if scenario == .recoverySuccess || scenario == .recoveryRefusal,
           recoveryValidationRelease == nil { body["recovery_validation_release"] = NSNull() }
        if let manualMarkerCleanup { body["manual_marker_cleanup"] = manualMarkerCleanup }
        if scenario == .recoverySuccess, manualMarkerCleanup == nil { body["manual_marker_cleanup"] = NSNull() }
        if scenario == .voicesRetry {
            body["voice_library"] = ["capability_advertised": true, "initial_name": "Ada",
                "rename_attempts": voiceRenameAttempts, "final_name": voiceName]
        }
        if let captureFollowAudit { body["capture_follow"] = captureFollowAudit }
        if scenario == .captureFollow { body["capture_routing"] = routingFixture.audit }
        do { try JSONSerialization.data(withJSONObject: body, options: [.sortedKeys]).write(
            to: directory.appendingPathComponent("audit.json"), options: .atomic) }
        catch { fatalError("Cannot retain fixture audit") }
    }

    func recordCaptureFollowTransition(_ following: Bool) {
        guard scenario == .captureFollow,
              var transitions = captureFollowAudit?["follow_transitions"] as? [Bool],
              transitions.last != following else { return }
        guard transitions.count < 16 else { fatalError("Capture follow trace exceeded its bound") }
        transitions.append(following)
        captureFollowAudit?["follow_transitions"] = transitions
        audit()
    }

    func recordCaptureFollowWindowGeometry(screenFrame: CGRect, visibleFrame: CGRect,
                                           windowFrame: CGRect) {
        guard scenario == .captureFollow else { return }
        captureFollowAudit?["screen_frame"] = captureFollowFrame(screenFrame)
        captureFollowAudit?["visible_frame"] = captureFollowFrame(visibleFrame)
        captureFollowAudit?["window_frame"] = captureFollowFrame(windowFrame)
        audit()
    }

    private func captureFollowFrame(_ frame: CGRect) -> [String: Double] {
        ["x": Double(frame.origin.x), "y": Double(frame.origin.y),
         "width": Double(frame.size.width), "height": Double(frame.size.height)]
    }

    private func nextCaptureFollowRead(_ key: String) -> Int? {
        let current = captureFollowAudit?[key] as? Int ?? 0
        guard (0..<3).contains(current) else { return nil }
        return current + 1
    }

    private func emitCaptureFollowRows(_ rows: ClosedRange<Int>) {
        let isSeed = rows.lowerBound == 1
        let baseCount = isSeed ? 0 : rows.lowerBound - 1
        let basePrefix = "capture-follow-prefix-\(baseCount)"
        let baseProjection = "capture-follow-projection-\(baseCount)"
        let count = rows.upperBound
        let prefix = "capture-follow-prefix-\(count)"
        let projection = "capture-follow-projection-\(count)"
        let recordingID = "capture-follow"

        if isSeed {
            // A real live mirror is resolved only after the session state arrives.
            onEvent?(.init(name: "state", state: .recording, text: nil, source: nil,
                micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
                annotationSessionID: recordingID))
        }

        var delta: [String: Any] = [
            "projection_digest": projection,
            "changed": rows.map { number in
                ["entry_id": "capture-follow-row-\(number)", "entry_type": "transcript",
                 "source": number.isMultiple(of: 2) ? "sys" : "mic", "elapsed": Double(number),
                 "text": String(format: "Synthetic follow row %03d", number), "is_deleted": false] as [String: Any]
            },
            "removed": [String](), "truncated": false]
        if !isSeed { delta["base_projection_digest"] = baseProjection }
        let payload: [String: Any] = [
            "kind": "delta", "recording_id": recordingID, "address": recordingID,
            "seq": isSeed ? 1 : 2, "generation": 0, "count": count,
            "prefix_digest": prefix, "base_count": baseCount, "base_prefix_digest": basePrefix,
            "delta": delta]
        do {
            let update = try ScarecrowLiveUpdate.decode(payload)
            onEvent?(.init(name: "recording_live", state: nil, text: nil, source: nil,
                micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
                annotationSessionID: recordingID, liveUpdate: update))
        } catch {
            fatalError("Invalid synthetic live-mirror fixture update: \(error)")
        }
    }

    private func appendLateCaptureFollowRows(requestID: String, requestFile: URL) {
        emitCaptureFollowUpdate(row: 81, elapsed: 15.5, baseCount: 80)
        emitCaptureFollowUpdate(row: 82, elapsed: 82, baseCount: 81)
        captureFollowAudit?["seeded_rows"] = 80
        captureFollowAudit?["appended_rows"] = 2
        captureFollowAudit?["append_request_id"] = requestID
        do { try FileManager.default.removeItem(at: requestFile); audit() }
        catch { fatalError("Cannot consume Capture follow fixture control") }
    }

    private func emitCaptureFollowUpdate(row: Int, elapsed: Double, baseCount: Int) {
        let delta: [String: Any] = [
            "base_projection_digest": "capture-follow-projection-\(baseCount)",
            "projection_digest": "capture-follow-projection-\(row)",
            "changed": [["entry_id": "capture-follow-row-\(row)", "entry_type": "transcript",
                "source": row.isMultiple(of: 2) ? "sys" : "mic", "elapsed": elapsed,
                "text": String(format: "Synthetic follow row %03d", row), "is_deleted": false]],
            "removed": [String](), "truncated": false]
        let payload: [String: Any] = ["kind": "delta", "recording_id": "capture-follow",
            "address": "capture-follow", "seq": row == 81 ? 2 : 3, "generation": 0,
            "count": row, "prefix_digest": "capture-follow-prefix-\(row)",
            "base_count": baseCount, "base_prefix_digest": "capture-follow-prefix-\(baseCount)",
            "delta": delta]
        do {
            let update = try ScarecrowLiveUpdate.decode(payload)
            onEvent?(.init(name: "recording_live", state: nil, text: nil, source: nil,
                micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
                annotationSessionID: "capture-follow", liveUpdate: update))
        } catch {
            fatalError("Invalid synthetic live-mirror append: \(error)")
        }
    }

    private func enterIdleCaptureFollow(requestID: String, requestFile: URL) {
        captureFollowState = .idle
        captureFollowAudit?["idle_entered"] = true
        captureFollowAudit?["idle_request_id"] = requestID
        onEvent?(.init(name: "state", state: .idle, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
        do { try FileManager.default.removeItem(at: requestFile); audit() }
        catch { fatalError("Cannot consume Capture follow idle control") }
    }

    private func voiceResponse(payload: [String: Any], requestID: String) throws
        -> ScarecrowRecordingDocumentResponse {
        guard let action = payload["action"] as? String, ["library", "rename"].contains(action) else {
            fatalError("Forbidden voice library action in fixture")
        }
        if action == "rename" {
            guard let label = payload["label"] as? String, label == "S1",
                  let name = payload["name"] as? String, name == "Grace Hopper" else {
                fatalError("Unexpected synthetic voice rename payload")
            }
            voiceRenameCount += 1
            if voiceRenameCount == 1 {
                voiceRenameAttempts.append(["label": label, "name": name, "ok": false,
                    "error": "Synthetic voice rename refusal."])
                audit()
                return .init(requestID: requestID, command: ScarecrowVoiceWire.referenceCommand,
                    ok: false, state: "failed", errorCode: "synthetic_refusal",
                    error: "Synthetic voice rename refusal.")
            }
            guard voiceRenameCount == 2 else { fatalError("Unexpected repeated voice rename") }
            voiceName = name; voiceRevision += 1
            voiceRenameAttempts.append(["label": label, "name": name, "ok": true])
            audit()
        }
        let library: [String: Any] = ["schema": "voice_library_v1", "enabled": true,
            "revision": voiceRevision, "remember_on": true, "names": ["S1": voiceName],
            "colors": ["S1": "#4f8cf7"], "references": [String: Any](), "removed": [String: Any]()]
        return .init(requestID: requestID, command: ScarecrowVoiceWire.referenceCommand,
            ok: true, state: "idle", payload: library)
    }

    private func simulateSuccessfulReconciliation(sessionID: String, originalMarker: Data) throws {
        let session = recordingsDirectory.appendingPathComponent(sessionID)
        let activeURL = session.appendingPathComponent(".active")
        let pipelineURL = session.appendingPathComponent(".native-pipeline.json")
        let claimed = Data("{\"owner\":\"local-capture\",\"phase\":\"compress\",\"synthetic\":true}\n".utf8)
        let checkpoint = Data("{\"version\":1,\"completed\":[],\"fixture\":true}\n".utf8)
        try claimed.write(to: activeURL, options: .atomic)
        try checkpoint.write(to: pipelineURL, options: .atomic)
        recoveryAudit?["marker_reconciliation"] = [
            "active_before_sha256": FixtureScenarioSupport.digest(originalMarker),
            "pipeline_before_sha256": NSNull(),
            "active_claimed_sha256": FixtureScenarioSupport.digest(claimed),
            "pipeline_created_sha256": FixtureScenarioSupport.digest(checkpoint),
            "active_after_sha256": NSNull(), "pipeline_after_sha256": NSNull(),
            "active_after_present": false, "pipeline_after_present": false]
        try FileManager.default.removeItem(at: activeURL)
        try FileManager.default.removeItem(at: pipelineURL)
        recoveryAudit?["pipeline_finished"] = true
        recoveryAudit?["success"] = true
        audit()
        onEvent?(.init(name: "pipeline_finished", state: .stopped, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil, success: true))
    }

    private func awaitRecoveryValidationRelease(sessionID: String, marker: Data) async throws {
        guard recoveryValidationContinuation == nil,
              recoveryAudit?["admission_pending"] as? Bool == true else {
            fatalError("Recovery validation admission is already active")
        }
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
            recoveryValidationContinuation = continuation
        }
        let current = FixtureScenarioSupport.regularBytes(
            recordingsDirectory.appendingPathComponent(sessionID).appendingPathComponent(".active"), limit: 4_096)
        guard current == marker else { throw ScarecrowBridgeClientError.commandFailed(
            "Synthetic recovery marker changed while validation was pending.") }
        recoveryAudit?["admission_pending"] = false
        audit()
    }

    private func releaseRecoveryValidation(requestID: String, requestFile: URL) {
        guard recoveryValidationContinuation != nil,
              recoveryValidationRelease == nil,
              recoveryAudit?["admission_pending"] as? Bool == true,
              let sessionID = scenario?.sessionID,
              let current = FixtureScenarioSupport.regularBytes(
                recordingsDirectory.appendingPathComponent(sessionID).appendingPathComponent(".active"), limit: 4_096),
              FixtureScenarioSupport.digest(current) == recoveryAudit?["selected_marker_sha256"] as? String else {
            return
        }
        do {
            try FileManager.default.removeItem(at: requestFile)
            recoveryAudit?["admission_pending"] = false
            recoveryValidationRelease = ["request_id": requestID, "released": true]
            audit()
            let continuation = recoveryValidationContinuation
            recoveryValidationContinuation = nil
            continuation?.resume()
        } catch { return }
    }

    private func releaseMetadataBlocker(requestID: String, requestFile: URL) {
        let sidecar = recordingsDirectory.appendingPathComponent(ScarecrowMacRecordingMetadataStore.sidecarName)
        var info = stat()
        guard lstat(recordingsDirectory.path, &info) == 0, (info.st_mode & S_IFMT) == S_IFDIR,
              info.st_uid == getuid(), (info.st_mode & 0o777) == 0o500,
              FixtureScenarioSupport.regularBytes(sidecar, limit: 4_096) == FixtureScenarioSupport.initialMetadata else {
            metadataRelease = ["request_id": requestID, "released": false, "permissions_restored": false]
            audit(); return
        }
        do {
            try FileManager.default.setAttributes([.posixPermissions: NSNumber(value: 0o700)],
                ofItemAtPath: recordingsDirectory.path)
            try FileManager.default.removeItem(at: requestFile)
            metadataRelease = ["request_id": requestID, "released": true, "permissions_restored": true]
            audit()
        } catch {
            metadataRelease = ["request_id": requestID, "released": false, "permissions_restored": false]
            audit()
        }
    }

    private func removeManualFixtureMarker(requestID: String, requestFile: URL) {
        let marker = recordingsDirectory.appendingPathComponent("2026-10-08_12-00-05")
            .appendingPathComponent(".active")
        let expected = Data("{}".utf8)
        guard FixtureScenarioSupport.regularBytes(marker, limit: 4_096) == expected else {
            manualMarkerCleanup = ["request_id": requestID, "before_sha256": NSNull(),
                "removed": false, "resulting_marker_sha256": NSNull(), "after_present": true]
            audit(); return
        }
        do {
            try FileManager.default.removeItem(at: marker)
            try FileManager.default.removeItem(at: requestFile)
            manualMarkerCleanup = ["request_id": requestID,
                "before_sha256": FixtureScenarioSupport.digest(expected), "removed": true,
                "resulting_marker_sha256": NSNull(), "after_present": false]
            audit()
        } catch {
            manualMarkerCleanup = ["request_id": requestID,
                "before_sha256": FixtureScenarioSupport.digest(expected), "removed": false,
                "resulting_marker_sha256": FixtureScenarioSupport.digest(expected), "after_present": true]
            audit()
        }
    }

    private func makeAsset(path: String) -> [String: Any] {
        ["path": path, "sha256": String(repeating: "a", count: 64), "size": 128,
         "metadata": ["architecture": extremes ? String(repeating: "A", count: 512) : "gemma4",
                      "tensor_count": 1, "name": extremes ? String(repeating: "N", count: 512) : "Synthetic model",
                      "license": extremes ? String(repeating: "L", count: 512) as Any : NSNull(),
                      "quantization": NSNull()]]
    }

    private enum FixtureError: Error { case invalid, ownerUnavailable }
}
