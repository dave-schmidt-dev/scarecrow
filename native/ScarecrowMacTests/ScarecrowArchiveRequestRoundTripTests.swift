import AVFAudio
import Darwin
import Foundation
import XCTest
import ScarecrowShared
@testable import ScarecrowMac

fileprivate struct ScarecrowArchiveRoundTripCall {
    let name: String
    let payload: [String: Any]
    let requestID: String
    let response: ScarecrowRecordingDocumentResponse
}

@MainActor
final class ScarecrowArchiveRequestRoundTripTests: XCTestCase {
    private static var sourceRoot: URL {
        URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent()
            .deletingLastPathComponent()
            .deletingLastPathComponent()
    }

    private static var python: URL {
        if let configured = ProcessInfo.processInfo.environment["SCARECROW_TEST_PYTHON"],
           configured.hasPrefix("/") {
            return URL(fileURLWithPath: configured)
        }
        return sourceRoot.appendingPathComponent(".venv/bin/python")
    }

    private func scratch() throws -> URL {
        let root = FileManager.default.temporaryDirectory
            .appendingPathComponent("archive-request-roundtrip-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: false)
        addTeardownBlock { try? FileManager.default.removeItem(at: root) }
        return root
    }

    private func writeSyntheticWAV(_ url: URL) throws {
        let format = try XCTUnwrap(AVAudioFormat(standardFormatWithSampleRate: 16_000, channels: 1))
        let file = try AVAudioFile(forWriting: url, settings: format.settings)
        let buffer = try XCTUnwrap(AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 160))
        buffer.frameLength = 160
        let channels = try XCTUnwrap(buffer.floatChannelData)
        channels[0].initialize(repeating: 0, count: 160)
        try file.write(from: buffer)
    }

    func testProductionTitleRequestUsesPythonSnapshotAndAdmission() async throws {
        let root = try scratch()
        let address = "2025-02-03_10-00-00"
        let session = root.appendingPathComponent(address, isDirectory: true)
        try FileManager.default.createDirectory(at: session, withIntermediateDirectories: false)
        try Data("{\"type\":\"transcript\",\"text\":\"Synthetic quarterly planning review.\",\"source\":\"sys\"}\n".utf8)
            .write(to: session.appendingPathComponent("transcript.jsonl"))
        try Data("Synthetic summary.\n".utf8).write(to: session.appendingPathComponent("summary.md"))
        try writeSyntheticWAV(session.appendingPathComponent("audio.wav"))

        let defaultsSuite = "ScarecrowArchiveRequestRoundTrip.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: defaultsSuite))
        addTeardownBlock { ScarecrowTestSuite.remove(defaults, suite: defaultsSuite) }
        let row = try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: root)
            .load().first { $0.canonicalDirectoryName == address })
        XCTAssertEqual(row.processingState, .complete)

        let bridge = PythonArchiveBridge(root: root, address: address,
                                         python: Self.python, sourceRoot: Self.sourceRoot)
        let library = ScarecrowMacRecordingsViewModel(recordingsDirectory: root)
        library.suggestTitle(for: row, bridge: bridge,
                             preferences: ScarecrowRecordingDefaults(defaults: defaults))
        for _ in 0..<800 where library.isAutomaticallyTitling {
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertFalse(library.isAutomaticallyTitling)

        let snapshot = try XCTUnwrap(bridge.calls.first { $0.name == "recording_snapshot" })
        XCTAssertTrue(snapshot.response.ok)
        XCTAssertEqual(snapshot.response.requestID, snapshot.requestID)
        XCTAssertEqual(snapshot.response.command, "recording_snapshot")
        let snapshotReply = snapshot.response.payloadDictionary
        XCTAssertEqual(snapshot.payload["recording_id"] as? String, address)
        XCTAssertEqual(snapshotReply["recording_id"] as? String, address)
        XCTAssertEqual(recordingWireInteger(snapshotReply["revision"]), 0)
        let sourceDigest = try XCTUnwrap(snapshotReply["source_digest"] as? String)
        let projectionDigest = try XCTUnwrap(snapshotReply["projection_digest"] as? String)
        XCTAssertTrue([sourceDigest, projectionDigest].allSatisfy(Self.isSHA256))

        let admission = try XCTUnwrap(bridge.calls.first { $0.name == "archive_job_admit" })
        XCTAssertTrue(admission.response.ok)
        XCTAssertEqual(admission.response.requestID, admission.requestID)
        XCTAssertEqual(admission.response.command, "archive_job_admit")
        XCTAssertEqual(admission.payload["recording_id"] as? String, address)
        XCTAssertEqual(recordingWireInteger(admission.payload["expected_revision"]), 0)
        XCTAssertEqual(admission.payload["expected_source_sha256"] as? String, sourceDigest)
        XCTAssertEqual(admission.payload["expected_projection_digest"] as? String, projectionDigest)
        XCTAssertEqual(admission.payload["kind"] as? String, "title")
        XCTAssertEqual(admission.payload["system"] as? String, "Return one descriptive local title.")
        let template = try XCTUnwrap(admission.payload["template"] as? [String: Any])
        XCTAssertEqual(recordingWireInteger(template["title_contract"]), 1)
        XCTAssertEqual(template["date"] as? String, "2025-02-03")

        let admissionReply = admission.response.payloadDictionary
        let intentID = try XCTUnwrap(admission.payload["intent_id"] as? String)
        XCTAssertEqual(admissionReply["intent_id"] as? String, intentID)
        XCTAssertEqual(admissionReply["kind"] as? String, "title")
        XCTAssertEqual(admissionReply["state"] as? String, "admitted")
        XCTAssertTrue(Self.isSHA256(admissionReply["intent_digest"] as? String ?? ""))

        XCTAssertEqual(bridge.pythonCommands.filter { $0 == "archive_job_admit" }.count, 1)
        XCTAssertFalse(bridge.pythonCommands.contains("archive_job_start"),
                       "The Python round trip stops before model startup.")

        let intentURL = session.appendingPathComponent("archive_jobs/\(intentID)/intent.json")
        let persisted = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(contentsOf: intentURL)) as? [String: Any])
        XCTAssertEqual(persisted["recording_id"] as? String, address)
        XCTAssertEqual(persisted["intent_id"] as? String, intentID)
        XCTAssertEqual(persisted["kind"] as? String, "title")
        XCTAssertEqual(persisted["system"] as? String, admission.payload["system"] as? String)
        let frozenSnapshot = try XCTUnwrap(persisted["snapshot"] as? [String: Any])
        XCTAssertEqual(frozenSnapshot["source_digest"] as? String, sourceDigest)
        XCTAssertEqual(frozenSnapshot["projection_digest"] as? String, projectionDigest)
        let job = try XCTUnwrap(persisted["job"] as? [String: Any])
        let selection = try XCTUnwrap(job["selection"] as? [String: Any])
        let receipt = try XCTUnwrap(selection["receipt"] as? [String: Any])
        XCTAssertEqual(receipt["runtime"] as? String, "llama-cpp-python")
        XCTAssertEqual(receipt["owner_id"] as? String, "synthetic-existing-owner")
        let contextSize = try XCTUnwrap(persisted["context_size"] as? Int)
        XCTAssertTrue((2048...131072).contains(contextSize))

        let document = try await ScarecrowRecordingDocumentClient(
            bridge: bridge, recordingsDirectory: root).loadDocument(sessionID: address)
        let reportModel = ScarecrowRecordingReportViewModel(root: root) { name, payload, id in
            try await bridge.sendDocumentCommand(name: name, payload: payload, requestID: id)
        }
        await reportModel.loadTemplates()
        XCTAssertFalse(reportModel.templates.isEmpty)
        reportModel.goal = "Synthetic project review"
        reportModel.generate(row: row, document: document)
        for _ in 0..<800 where reportModel.isPending {
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertFalse(reportModel.isPending)

        let report = try XCTUnwrap(bridge.calls.first { $0.name == "recording_report_submit" })
        XCTAssertTrue(report.response.ok)
        XCTAssertEqual(report.payload["recording_id"] as? String, address)
        XCTAssertEqual(recordingWireInteger(report.payload["expected_revision"]), document.revision)
        XCTAssertEqual(report.payload["expected_source_sha256"] as? String, document.sourceSHA256)
        XCTAssertEqual(report.payload["expected_projection_digest"] as? String, document.projectionDigest)
        XCTAssertEqual(report.payload["template_id"] as? String, "meeting-report")
        XCTAssertEqual(report.payload["goal"] as? String, "Synthetic project review")
        XCTAssertTrue(report.payload["cadence"] is NSNull)
        XCTAssertEqual(recordingWireBoolean(report.payload["user_initiated"]), true)

        let reportReply = report.response.payloadDictionary
        let reportIntent = try XCTUnwrap(report.payload["intent_id"] as? String)
        XCTAssertEqual(reportReply["intent_id"] as? String, reportIntent)
        XCTAssertEqual(reportReply["kind"] as? String, "report")
        XCTAssertEqual(reportReply["state"] as? String, "admitted")
        let reportDigest = try XCTUnwrap(reportReply["intent_digest"] as? String)
        XCTAssertTrue(Self.isSHA256(reportDigest))
        let reportURL = session.appendingPathComponent("archive_jobs/\(reportIntent)/intent.json")
        let reportIntentValue = try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(contentsOf: reportURL)) as? [String: Any])
        XCTAssertEqual(reportIntentValue["kind"] as? String, "report")
        let reportTemplate = try XCTUnwrap(reportIntentValue["template"] as? [String: Any])
        let reportMetadata = try XCTUnwrap(reportTemplate["metadata"] as? [String: Any])
        XCTAssertEqual(reportMetadata["goal"] as? String, "Synthetic project review")
        XCTAssertTrue(reportMetadata["cadence"] is NSNull)
        let reportJob = try XCTUnwrap(reportIntentValue["job"] as? [String: Any])
        let reportSelection = try XCTUnwrap(reportJob["selection"] as? [String: Any])
        let reportReceipt = try XCTUnwrap(reportSelection["receipt"] as? [String: Any])
        XCTAssertEqual(reportReceipt["runtime"] as? String, "llama-cpp-python")
        XCTAssertEqual(reportReceipt["owner_id"] as? String, "synthetic-existing-owner")

        XCTAssertFalse(bridge.pythonCommands.contains("archive_job_start"),
                       "The Python round trip stops before model startup.")
        XCTAssertFalse(bridge.pythonCommands.contains("recording_report_status"),
                       "The report probe stops before model execution.")
    }

    func testAutomaticReportStatusFromPythonIsAcceptedByReportViewModel() async throws {
        let root = try scratch()
        let recordingID = "report-status-probe"
        let row = ScarecrowMacRecordingRow(
            id: recordingID, canonicalDirectoryName: recordingID, recordedAt: Date(),
            source: .local, byteCount: nil, location: .mac, transferBadge: nil, enabledActions: [],
            audioURL: root.appendingPathComponent(recordingID).appendingPathComponent("audio.wav"))
        let document = ScarecrowRecordingDocument(
            sessionID: recordingID, sourceSHA256: String(repeating: "a", count: 64), revision: 0,
            entries: [], projectionDigest: String(repeating: "b", count: 64),
            inputDigest: String(repeating: "c", count: 64))
        let helper = Self.sourceRoot.appendingPathComponent("tests/report_status_roundtrip_probe.py")
        let model = ScarecrowRecordingReportViewModel(root: root) { name, payload, requestID in
            XCTAssertEqual(name, "recording_report_status")
            let replyRecordingID = try XCTUnwrap(payload["recording_id"] as? String)
            let result = try RoundTripProcess.run(
                executable: Self.python,
                arguments: [
                    "-I", "-S", helper.path,
                    "--recordings-root", root.path,
                    "--recording-id", replyRecordingID,
                    "--request-id", requestID,
                ],
                sourceRoot: Self.sourceRoot,
                scratch: root)
            XCTAssertFalse(result.timedOut, "Python report status probe exceeded its deadline")
            XCTAssertFalse(result.oversized, "Python report status reply exceeded its output bound")
            XCTAssertEqual(result.exitCode, 0, String(decoding: result.stderr, as: UTF8.self))
            guard let message = try JSONSerialization.jsonObject(with: result.stdout) as? [String: Any],
                  let ok = message["ok"] as? Bool,
                  let state = message["state"] as? String,
                  let responsePayload = message["payload"] as? [String: Any] else {
                throw ScarecrowBridgeClientError.unsupportedDocuments
            }
            return ScarecrowRecordingDocumentResponse(
                requestID: message["request_id"] as? String ?? requestID,
                command: message["command"] as? String ?? name,
                ok: ok, state: state, payload: responsePayload,
                errorCode: message["error_code"] as? String,
                error: message["error"] as? String)
        }

        await model.loadStatus(row: row, document: document)

        XCTAssertEqual(model.status, "Recording has priority. Retry after processing finishes.")
        XCTAssertEqual(model.errorMessage,
                       "Speaker publication could not be verified. Retry after processing finishes.")
    }

    private static func isSHA256(_ value: String) -> Bool {
        value.count == 64 && value.allSatisfy { "0123456789abcdef".contains($0) }
    }
}

@MainActor
private final class PythonArchiveBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    private let root: URL
    private let address: String
    private let python: URL
    private let sourceRoot: URL
    private(set) var calls: [ScarecrowArchiveRoundTripCall] = []
    private(set) var pythonCommands: [String] = []

    init(root: URL, address: String, python: URL, sourceRoot: URL) {
        self.root = root
        self.address = address
        self.python = python
        self.sourceRoot = sourceRoot
    }

    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String,
                      accepted: Bool, note: String?) async throws {}

    func sendDocumentCommand(name: String, payload: [String: Any], requestID: String) async throws -> ScarecrowRecordingDocumentResponse {
        let response: ScarecrowRecordingDocumentResponse
        switch name {
        case "archive_job_start":
            response = .init(requestID: requestID, command: name, ok: false, state: "stopped",
                             errorCode: "archive_model_load_failed", error: "Test stopped before model startup.")
        case "archive_job_cancel":
            response = .init(requestID: requestID, command: name, ok: true, state: "stopped",
                             payload: ["intent_id": payload["intent_id"] ?? "", "state": "cancelled"])
        case "recording_report_status":
            guard let submission = calls.last(where: { $0.name == "recording_report_submit" }),
                  let intentID = payload["intent_id"] as? String,
                  let digest = submission.response.payloadDictionary["intent_digest"] as? String else {
                throw ScarecrowBridgeClientError.unsupportedDocuments
            }
            response = .init(requestID: requestID, command: name, ok: true, state: "stopped", payload: [
                "schema_version": 1, "intent_id": intentID, "intent_digest": digest,
                "kind": "report", "state": "failed", "error": "archive_model_load_failed",
                "artifact": NSNull(),
            ])
        default:
            let envelope: [String: Any] = [
                "name": name,
                "request_id": requestID,
                "payload": payload,
            ]
            let encoded = try JSONSerialization.data(withJSONObject: envelope, options: [.sortedKeys])
            pythonCommands.append(name)
            let result = try RoundTripProcess.run(
                executable: python,
                arguments: [
                    "-I", "-S", sourceRoot.appendingPathComponent("tests/test_archive_request_roundtrip.py").path,
                    "--roundtrip-probe", "--recordings-root", root.path,
                    "--request-base64", encoded.base64EncodedString(),
                ],
                sourceRoot: sourceRoot,
                scratch: root)
            guard !result.timedOut, !result.oversized, result.exitCode == 0,
                  let message = try JSONSerialization.jsonObject(with: result.stdout) as? [String: Any],
                  let ok = message["ok"] as? Bool,
                  let state = message["state"] as? String,
                  let responsePayload = message["payload"] as? [String: Any] else {
                throw ScarecrowBridgeClientError.unsupportedDocuments
            }
            response = .init(
                requestID: message["request_id"] as? String ?? requestID,
                command: message["command"] as? String ?? name,
                ok: ok,
                state: state,
                payload: responsePayload,
                errorCode: message["error_code"] as? String,
                error: message["error"] as? String)
        }
        calls.append(.init(name: name, payload: payload, requestID: requestID, response: response))
        return response
    }
}

private enum RoundTripProcess {
    struct Result {
        let exitCode: Int32
        let stdout: Data
        let stderr: Data
        let timedOut: Bool
        let oversized: Bool
    }

    static func run(executable: URL, arguments: [String], sourceRoot: URL,
                    scratch: URL, deadline: TimeInterval = 20,
                    maximumOutput: Int = 32 * 1024) throws -> Result {
        let process = Process()
        process.executableURL = executable
        process.arguments = arguments
        process.currentDirectoryURL = scratch
        process.environment = [
            "PATH": "/usr/bin:/bin",
            "PYTHONPATH": sourceRoot.path,
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "TMPDIR": scratch.path,
        ]
        let output = Pipe()
        let errors = Pipe()
        process.standardOutput = output
        process.standardError = errors
        try process.run()
        let pid = process.processIdentifier
        var reaped = false
        defer {
            if !reaped {
                if process.isRunning { _ = kill(pid, SIGKILL) }
                process.waitUntilExit()
            }
            try? output.fileHandleForReading.close()
            try? errors.fileHandleForReading.close()
        }
        let outputFD = output.fileHandleForReading.fileDescriptor
        let errorFD = errors.fileHandleForReading.fileDescriptor
        _ = fcntl(outputFD, F_SETFL, O_NONBLOCK)
        _ = fcntl(errorFD, F_SETFL, O_NONBLOCK)
        var stdout = Data()
        var stderr = Data()
        let expires = Date().addingTimeInterval(deadline)
        var timedOut = false
        var oversized = false
        repeat {
            drain(outputFD, into: &stdout, limit: maximumOutput)
            drain(errorFD, into: &stderr, limit: maximumOutput)
            oversized = stdout.count > maximumOutput || stderr.count > maximumOutput
            timedOut = Date() >= expires
            if oversized || timedOut {
                _ = kill(pid, SIGKILL)
                break
            }
            if !process.isRunning { break }
            usleep(10_000)
        } while true
        process.waitUntilExit()
        reaped = true
        drain(outputFD, into: &stdout, limit: maximumOutput)
        drain(errorFD, into: &stderr, limit: maximumOutput)
        oversized = oversized || stdout.count > maximumOutput || stderr.count > maximumOutput
        return .init(exitCode: process.terminationStatus, stdout: stdout, stderr: stderr,
                     timedOut: timedOut, oversized: oversized)
    }

    private static func drain(_ fd: Int32, into data: inout Data, limit: Int) {
        var buffer = [UInt8](repeating: 0, count: 4096)
        while data.count <= limit {
            let count = Darwin.read(fd, &buffer, buffer.count)
            if count <= 0 { return }
            data.append(contentsOf: buffer.prefix(count))
        }
    }
}
