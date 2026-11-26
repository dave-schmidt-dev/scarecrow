import Combine
import CryptoKit
import Darwin
import Foundation

struct ScarecrowReportTemplate: Identifiable, Equatable {
    let id: String
    let label: String
}

/// One explicit report intent, correlated across submission, progress and retry.
@MainActor
final class ScarecrowRecordingReportViewModel: ObservableObject {
    typealias Send = @MainActor (String, [String: Any], String) async throws -> ScarecrowRecordingDocumentResponse
    typealias ReadArtifact = @Sendable (ScarecrowRecordingReportArtifact) throws -> Data
    @Published private(set) var templates: [ScarecrowReportTemplate] = []
    @Published var templateID = "meeting-report" { didSet { if oldValue != templateID { navigationChanged() } } }
    @Published var goal = "" { didSet { if oldValue != goal { navigationChanged() } } }
    @Published var cadence = "" { didSet { if oldValue != cadence { navigationChanged() } } }
    @Published private(set) var isPending = false
    @Published private(set) var isLoadingTemplates = false
    @Published private(set) var isLoadingStatus = false
    /// No template list arrived; tracked apart from `errorMessage`, which edits clear.
    @Published private(set) var templateLoadFailed = false
    @Published private(set) var status = "Choose a template, then generate a report."
    @Published private(set) var errorMessage: String?
    @Published private(set) var artifact: ScarecrowRecordingReportArtifact?
    private let root: URL
    private let send: Send
    private let readArtifact: ReadArtifact
    private var task: Task<Void, Never>?
    private var templateTask: Task<Void, Never>?
    private var copyTask: Task<Void, Error>?
    private var copyID: UUID?
    private var cancellationTask: Task<Void, Never>?
    private var cancellationID: UUID?
    private var generation = UUID()
    private var intentID: String?
    private var intentDigest: String?
    private var intentCompleted = false
    private var selection: ScarecrowRecordingExportSelection?

    convenience init(client: ScarecrowRecordingDocumentClient) {
        self.init(root: client.recordingsDirectory) { name, payload, id in
            try await client.bridge.sendDocumentCommand(name: name, payload: payload, requestID: id)
        }
    }

    init(root: URL, readArtifact: @escaping ReadArtifact = { try $0.verifiedBytes() }, send: @escaping Send) {
        self.root = root; self.send = send; self.readArtifact = readArtifact
    }

    private func request(_ name: String, _ payload: [String: Any]) async throws -> [String: Any] {
        let id = UUID().uuidString
        let reply = try await send(name, payload, id)
        guard reply.requestID == id, reply.command == name else { throw ScarecrowBridgeClientError.invalidFrame }
        guard reply.ok else { throw ScarecrowBridgeClientError.commandFailed(Self.failureMessage(reply.error), code: reply.errorCode) }
        return reply.payloadDictionary
    }

    static func decodeTemplates(_ raw: [String: Any]) throws -> [ScarecrowReportTemplate] {
        guard recordingWireInteger(raw["schema_version"]) == 1,
              let rows = raw["templates"] as? [[String: Any]],
              (1...20).contains(rows.count) else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        var ids = Set<String>()
        return try rows.map { row in
            guard let id = row["id"] as? String,
                  ScarecrowRecordingExportSelection.component(id), id.utf8.count <= 64,
                  ids.insert(id).inserted,
                  let label = row["label"] as? String,
                  !label.isEmpty, label.utf8.count <= 80 else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
            return ScarecrowReportTemplate(id: id, label: label)
        }
    }

    /// Plain text for the bounded reason codes the runtime reports; raw codes are never shown.
    static func failureMessage(_ code: String?) -> String {
        switch code {
        case "speaker_publication_unproven":
            return "Speaker publication could not be verified. Retry after processing finishes."
        case "report_artifact_changed", "report_publication_corrupt":
            return "The saved report could not be verified. Regenerate to create it again."
        case "archive_context_capacity", "archive_context_overflow", "archive_input_capacity":
            return "This recording is too long for a local report."
        case "archive_timeout":
            return "The local model took too long. Retry the same request."
        case "archive_output_invalid_json", "archive_output_truncated", "archive_output_capacity",
             "invalid_report_model_schema", "report_claim_capacity", "report_output_capacity":
            return "The local model's reply could not be used. Retry to generate it again."
        case "archive_model_load_failed", "archive_model_failed", "archive_model_changed",
             "qualified_existing_local_owner_required":
            return "The local summary model is unavailable. Check Models, then retry."
        case "archive_resident_release_unproven", "archive_resource_busy", "archive_service_closed",
             "archive_intent_capacity", "report_service_closed":
            return "Recording resources are busy. Retry after processing finishes."
        case "archive_source_changed", "archive_requested_source_changed", "archive_source_unavailable",
             "archive_publication_guard", "archive_template_changed", "archive_permit_changed",
             "archive_address_changed", "archive_address_fenced", "report_source_changed":
            return "The recording changed while the report was prepared. Retry to use the current version."
        default:
            return "Report could not be generated. Retry when recording resources are available."
        }
    }

    /// The sheet's main button: a failed template list is reloaded first,
    /// since no report can be generated without one.
    var primaryActionTitle: String {
        if errorMessage != nil || templateLoadFailed { return "Retry" }
        if status == "Needs regeneration." { return "Regenerate" }
        return artifact == nil ? "Generate Report" : "Regenerate"
    }

    var canGenerate: Bool {
        !isPending && !isLoadingTemplates && !isLoadingStatus && (!templates.isEmpty || templateLoadFailed)
    }

    /// Reload templates when they never arrived; otherwise generate or retry the report.
    func primaryAction(row: ScarecrowMacRecordingRow, document: ScarecrowRecordingDocument) async {
        if templates.isEmpty { await loadTemplates() } else { generate(row: row, document: document) }
    }

    /// Overlapping callers share one in-flight load, so a stale failure can never
    /// land after a newer success.
    func loadTemplates() async {
        if let templateTask { return await templateTask.value }
        let load = Task { await fetchTemplates() }
        templateTask = load; isLoadingTemplates = true
        await load.value
        templateTask = nil; isLoadingTemplates = false
    }

    private func fetchTemplates() async {
        if templateLoadFailed { errorMessage = nil }
        do {
            let raw = try await request("recording_report_templates", [:])
            let values = try Self.decodeTemplates(raw)
            templates = values; templateLoadFailed = false; errorMessage = nil
        } catch { templateLoadFailed = templates.isEmpty; errorMessage = error.localizedDescription }
    }

    func loadStatus(row: ScarecrowMacRecordingRow, document: ScarecrowRecordingDocument) async {
        guard !isPending, !isLoadingStatus else { return }
        isLoadingStatus = true
        defer { isLoadingStatus = false }
        do {
            let selected = try ScarecrowRecordingExportSelection(row: row, document: document, root: root)
            let deadline = Date().addingTimeInterval(180)
            var raw = try await request("recording_report_status", ["recording_id": selected.recordingID])
            while !Task.isCancelled {
                guard recordingWireInteger(raw["schema_version"]) == 1,
                      raw["recording_id"] as? String == selected.recordingID,
                      raw["kind"] as? String == "report",
                      let state = raw["state"] as? String else {
                    return
                }
                let needsRegeneration = (raw["needs_regeneration"] as? Bool) == true
                switch state {
                case "completed":
                    guard let artifactRaw = raw["artifact"] as? [String: Any],
                          let intent = raw["intent_id"] as? String,
                          let digest = raw["intent_digest"] as? String else {
                        errorMessage = Self.failureMessage("report_artifact_changed")
                        status = "Report not generated."
                        return
                    }
                    do {
                        let result = try ScarecrowRecordingReportArtifact.decode(
                            artifactRaw, selection: selected, intentID: intent, intentDigest: digest)
                        _ = try await Task.detached { try result.verifiedBytes() }.value
                        guard !Task.isCancelled else { return }
                        artifact = result
                        intentID = intent
                        intentDigest = digest
                        intentCompleted = true
                        selection = selected
                        status = needsRegeneration ? "Needs regeneration." : "Report ready."
                        errorMessage = nil
                    } catch {
                        errorMessage = Self.failureMessage("report_artifact_changed")
                        status = "Report not generated."
                    }
                    return
                case "deferred":
                    let code = raw["error"] as? String
                    errorMessage = code != nil ? Self.failureMessage(code) : nil
                    status = "Recording has priority. Retry after processing finishes."
                    return
                case "running", "admitted":
                    status = "Generating report…"
                    guard Date() < deadline else {
                        errorMessage = "Report timed out. Retry the same request."
                        status = "Report not generated."
                        return
                    }
                    try await Task.sleep(for: .milliseconds(500))
                    raw = try await request("recording_report_status", ["recording_id": selected.recordingID])
                case "failed":
                    errorMessage = Self.failureMessage(raw["error"] as? String)
                    status = "Report not generated."
                    return
                case "cancelled":
                    status = "Report cancelled."
                    return
                default:
                    return
                }
            }
        } catch {
            if !Task.isCancelled {
                errorMessage = error.localizedDescription
                status = "Report status unavailable."
            }
        }
    }

    func generate(row: ScarecrowMacRecordingRow, document: ScarecrowRecordingDocument) {
        guard !isPending else { return }
        do {
            let selected = try ScarecrowRecordingExportSelection(row: row, document: document, root: root)
            guard goal.utf8.count <= 2048, cadence.utf8.count <= 256 else { throw ScarecrowBridgeClientError.invalidFrame }
            if selection != selected || intentCompleted || status == "Needs regeneration." { intentID = nil }
            if intentID == nil { intentDigest = nil }
            intentCompleted = false
            selection = selected
            let intent = intentID ?? "report-" + UUID().uuidString
            intentID = intent
            generation = UUID()
            let token = generation
            isPending = true; errorMessage = nil; status = "Preparing report…"
            let chosenTemplate = templateID, chosenGoal = goal, chosenCadence = cadence.trimmingCharacters(in: .whitespacesAndNewlines)
            task = Task { [weak self] in
                guard let self else { return }
                defer { if generation == token { isPending = false; task = nil } }
                do {
                    var reply = try await request("recording_report_submit", [
                        "recording_id": selected.recordingID, "expected_revision": selected.revision,
                        "expected_source_sha256": selected.sourceSHA256, "expected_projection_digest": selected.projectionDigest,
                        "intent_id": intent, "template_id": chosenTemplate, "goal": chosenGoal,
                        "cadence": chosenCadence.isEmpty ? NSNull() : chosenCadence as Any,
                        "user_initiated": true])
                    let deadline = Date().addingTimeInterval(180)
                    while true {
                        try Task.checkCancellation()
                        guard generation == token, selection == selected else { return }
                        guard recordingWireInteger(reply["schema_version"]) == 1, reply["intent_id"] as? String == intent,
                              reply["kind"] as? String == "report", let digest = reply["intent_digest"] as? String,
                              ScarecrowRecordingExportSelection.hex(digest), let state = reply["state"] as? String else {
                            throw ScarecrowBridgeClientError.invalidFrame
                        }
                        guard intentDigest == nil || intentDigest == digest else { throw ScarecrowBridgeClientError.invalidFrame }
                        intentDigest = digest
                        switch state {
                        case "completed":
                            guard let raw = reply["artifact"] as? [String: Any] else { throw ScarecrowBridgeClientError.invalidFrame }
                            let result = try ScarecrowRecordingReportArtifact.decode(raw, selection: selected, intentID: intent, intentDigest: digest)
                            try await Task.detached { _ = try result.verifiedBytes() }.value
                            guard generation == token, selection == selected, !Task.isCancelled else { return }
                            artifact = result; intentCompleted = true
                            let needsRegeneration = (reply["needs_regeneration"] as? Bool) == true
                            status = needsRegeneration ? "Needs regeneration." : "Report ready."
                            return
                        case "deferred":
                            let code = reply["error"] as? String
                            if let code { errorMessage = Self.failureMessage(code) }
                            status = "Recording has priority. Retry after processing finishes."
                            return
                        case "cancelled": intentID = nil; status = "Report cancelled."; return
                        case "failed":
                            let code = reply["error"] as? String
                            throw ScarecrowBridgeClientError.commandFailed(Self.failureMessage(code), code: code)
                        case "admitted", "running": status = "Generating report…"
                        default: throw ScarecrowBridgeClientError.invalidFrame
                        }
                        guard Date() < deadline else { throw ScarecrowBridgeClientError.commandFailed("Report timed out. Retry the same request.") }
                        try await Task.sleep(for: .milliseconds(250))
                        reply = try await request("recording_report_status", ["intent_id": intent])
                    }
                } catch {
                    if generation == token, !Task.isCancelled { errorMessage = error.localizedDescription; status = "Report not generated." }
                }
            }
        } catch { errorMessage = error.localizedDescription }
    }

    func cancel() {
        let intent = intentID, wasGenerating = task != nil || (intentID != nil && !intentCompleted && selection != nil)
        generation = UUID(); task?.cancel(); task = nil; copyTask?.cancel()
        isPending = copyTask != nil || cancellationTask != nil
        status = isPending ? "Cancelling report…" : "Report cancelled."
        if wasGenerating, cancellationTask == nil, let intent {
            let id = UUID(), token = generation
            cancellationID = id; isPending = true; status = "Cancelling report…"
            cancellationTask = Task { [weak self] in
                guard let self else { return }
                defer {
                    if cancellationID == id {
                        cancellationID = nil; cancellationTask = nil
                        isPending = copyTask != nil
                    }
                }
                if let reply = try? await request("recording_report_cancel", ["intent_id": intent]), generation == token {
                    if reply["state"] as? String == "cancelled" { intentID = nil }
                    status = "Report cancelled."
                }
            }
        }
    }

    /// Keeps a template-load error: it still explains the Retry button.
    func navigationChanged() {
        cancel(); intentID = nil; intentDigest = nil; intentCompleted = false; selection = nil; artifact = nil
        if !templateLoadFailed { errorMessage = nil }
    }

    /// The owner-selected destination is used exactly; nil means cancelled Save.
    func saveCopy(to destination: URL?, expected: ScarecrowRecordingReportArtifact? = nil) async {
        guard let destination, let artifact, !isPending, expected == nil || expected == artifact else { return }
        let token = generation, id = UUID(), read = readArtifact
        isPending = true; status = "Saving report…"; errorMessage = nil; copyID = id
        let worker = Task.detached {
            let lease = try ScarecrowRecordingArchiveOperations.beginRead(
                root: artifact.selection.root, recordingID: artifact.selection.recordingID)
            defer { lease.close() }
            let bytes = try read(artifact)
            try lease.validate()
            try Task.checkCancellation()
            try bytes.write(to: destination, options: .atomic)
        }
        copyTask = worker
        defer {
            if copyID == id {
                copyID = nil; copyTask = nil; isPending = cancellationTask != nil
                if token != generation { status = "Report copy cancelled." }
            }
        }
        do {
            try await withTaskCancellationHandler { try await worker.value } onCancel: { worker.cancel() }
            if token == generation { status = "Report saved." }
        } catch {
            if token == generation {
                status = error is CancellationError ? "Report copy cancelled." : "Report could not be saved."
                if !(error is CancellationError) { errorMessage = error.localizedDescription }
            }
        }
    }
}

struct ScarecrowRecordingReportArtifact: Equatable, Sendable {
    let id: String
    let selection: ScarecrowRecordingExportSelection
    let byteCount: Int
    let sha256: String
    let warnings: [String]
    let sourceRefs: [String]
    var fileURL: URL {
        selection.root.appendingPathComponent(selection.recordingID, isDirectory: true)
            .appendingPathComponent("reports", isDirectory: true).appendingPathComponent(id, isDirectory: true)
            .appendingPathComponent("report.md")
    }

    static func decode(_ raw: [String: Any], selection: ScarecrowRecordingExportSelection, intentID: String, intentDigest: String) throws -> Self {
        guard let encoded = try? JSONSerialization.data(withJSONObject: raw), encoded.count <= 8192,
              Set(raw.keys) == Set(["schema_version", "recording_id", "revision", "source_sha256", "input_digest",
                "projection_digest", "intent_id", "intent_digest", "template_digest", "report_id", "relative_path",
                "format", "byte_count", "sha256", "warnings", "cadence", "source_refs"]),
              recordingWireInteger(raw["schema_version"]) == 1, raw["recording_id"] as? String == selection.recordingID,
              recordingWireInteger(raw["revision"]) == selection.revision,
              raw["source_sha256"] as? String == selection.sourceSHA256,
              raw["input_digest"] as? String == selection.inputDigest,
              raw["projection_digest"] as? String == selection.projectionDigest,
              raw["intent_id"] as? String == intentID, raw["intent_digest"] as? String == intentDigest,
              let id = raw["report_id"] as? String, id == intentDigest, ScarecrowRecordingExportSelection.hex(id),
              raw["relative_path"] as? String == "reports/\(id)/report.md", raw["format"] as? String == "md",
              let template = raw["template_digest"] as? String, ScarecrowRecordingExportSelection.hex(template),
              let count = recordingWireInteger(raw["byte_count"]), (1...262144).contains(count),
              let hash = raw["sha256"] as? String, ScarecrowRecordingExportSelection.hex(hash),
              let warnings = raw["warnings"] as? [String], warnings.count <= 64,
              warnings.allSatisfy({ $0.utf8.count <= 128 }),
              let refs = raw["source_refs"] as? [String], refs.count <= 64, Set(refs).count == refs.count,
              refs.allSatisfy({ !$0.isEmpty && $0.utf8.count <= 256 && $0.rangeOfCharacter(from: .controlCharacters) == nil }),
              raw["cadence"] is NSNull || (raw["cadence"] as? String).map({ $0.utf8.count <= 256 }) == true else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        return .init(id: id, selection: selection, byteCount: count, sha256: hash, warnings: warnings, sourceRefs: refs)
    }

    func verifiedBytes() throws -> Data {
        let lease = try ScarecrowRecordingArchiveOperations.beginRead(root: selection.root, recordingID: selection.recordingID)
        defer { lease.close() }
        let session = selection.root.appendingPathComponent(selection.recordingID, isDirectory: true)
        let dirs = [selection.root, session, session.appendingPathComponent("reports", isDirectory: true), fileURL.deletingLastPathComponent()]
        guard dirs.allSatisfy(ScarecrowMacRecordingAudioInventory.directory), ScarecrowMacRecordingAudioInventory.regular(fileURL) else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        let identities = try dirs.map { try ScarecrowRecordingArchiveOperations.Identity(path: $0) }
        let initial = try ScarecrowRecordingArchiveOperations.Identity(path: fileURL)
        let fd = open(fileURL.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
        guard fd >= 0 else { throw ScarecrowBridgeClientError.invalidFrame }
        let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
        defer { try? handle.close() }
        guard initial.bytes == byteCount, initial == (try ScarecrowRecordingArchiveOperations.Identity(descriptor: fd)) else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        let bytes = try handle.read(upToCount: byteCount + 1) ?? Data()
        try lease.validate()
        guard bytes.count == byteCount, SHA256.hash(data: bytes).map({ String(format: "%02x", $0) }).joined() == sha256,
              initial == (try ScarecrowRecordingArchiveOperations.Identity(descriptor: fd)),
              initial == (try ScarecrowRecordingArchiveOperations.Identity(path: fileURL)),
              try zip(dirs, identities).allSatisfy({ try ScarecrowRecordingArchiveOperations.Identity(path: $0.0).sameObject(as: $0.1) }) else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        return bytes
    }
}
