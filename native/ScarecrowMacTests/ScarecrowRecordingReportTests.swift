import CryptoKit
import Foundation
import ScarecrowShared
import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowRecordingReportTests: XCTestCase {
    private struct Fixture {
        let root: URL
        let row: ScarecrowMacRecordingRow
        let document: ScarecrowRecordingDocument
        let data: Data
        let id = String(repeating: "d", count: 64)
        var selection: ScarecrowRecordingExportSelection {
            get throws { try .init(row: row, document: document, root: root) }
        }
        func receipt(intent: String = "report-test") -> [String: Any] {
            ["schema_version": 1, "recording_id": "session", "revision": document.revision,
             "source_sha256": document.sourceSHA256, "input_digest": document.inputDigest!,
             "projection_digest": document.projectionDigest!, "intent_id": intent, "intent_digest": id,
             "template_digest": String(repeating: "e", count: 64), "report_id": id,
             "relative_path": "reports/\(id)/report.md", "format": "md", "cadence": NSNull(),
             "byte_count": data.count, "sha256": SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined(),
             "warnings": ["unsupported_owner_omitted"], "source_refs": ["line1"]]
        }
        func status(intent: String, state: String = "completed") -> [String: Any] {
            ["schema_version": 1, "intent_id": intent, "intent_digest": id, "kind": "report",
             "state": state, "error": NSNull(), "artifact": state == "completed" ? receipt(intent: intent) : NSNull()]
        }
    }

    private func fixture() throws -> Fixture {
        let root = FileManager.default.temporaryDirectory.resolvingSymlinksInPath().appendingPathComponent("report-fixture-\(UUID())")
        let directory = root.appendingPathComponent("session/reports/\(String(repeating: "d", count: 64))")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        addTeardownBlock { try? FileManager.default.removeItem(at: root) }
        let data = Data("# Meeting Report\n\n## Executive Summary\n\nGrounded source.\n".utf8)
        try data.write(to: directory.appendingPathComponent("report.md"))
        let row = ScarecrowMacRecordingRow(id: "session", canonicalDirectoryName: "session", recordedAt: Date(),
            source: .local, byteCount: nil, location: .mac, transferBadge: nil, enabledActions: [],
            audioURL: root.appendingPathComponent("session/audio.wav"))
        let doc = ScarecrowRecordingDocument(sessionID: "session", sourceSHA256: String(repeating: "a", count: 64), revision: 2,
            entries: [], projectionDigest: String(repeating: "b", count: 64), inputDigest: String(repeating: "c", count: 64))
        return .init(root: root, row: row, document: doc, data: data)
    }

    private func settle(_ model: ScarecrowRecordingReportViewModel) async throws {
        let deadline = Date().addingTimeInterval(2)
        while model.isPending, Date() < deadline { try await Task.sleep(for: .milliseconds(1)) }
        XCTAssertFalse(model.isPending)
    }

    func testTrashFenceRejectsCanonicalReportHandlesUntilVerifiedRelease() async throws {
        let fixture = try fixture()
        let artifact = try ScarecrowRecordingReportArtifact.decode(fixture.receipt(), selection: fixture.selection,
            intentID: "report-test", intentDigest: fixture.id)
        XCTAssertEqual(try artifact.verifiedBytes(), fixture.data)
        let intent = UUID().uuidString.lowercased()
        try await ScarecrowRecordingArchiveOperations.freezeAndDrain(root: fixture.root, recordingID: "session", intentID: intent)
        XCTAssertThrowsError(try artifact.verifiedBytes())
        let other = try ScarecrowRecordingArchiveOperations.beginRead(root: fixture.root, recordingID: "other"); other.close()
        try ScarecrowRecordingArchiveOperations.releaseFence(root: fixture.root, recordingID: "session", intentID: intent)
        XCTAssertEqual(try artifact.verifiedBytes(), fixture.data)
    }

    func testExplicitSubmissionCarriesFrozenGuardsAndShowsWarnings() async throws {
        let f = try fixture()
        var calls: [(String, [String: Any])] = []
        let model = ScarecrowRecordingReportViewModel(root: f.root) { name, payload, id in
            calls.append((name, payload))
            return .init(requestID: id, command: name, ok: true, state: "stopped", payload: f.status(intent: payload["intent_id"] as! String))
        }
        model.goal = "Owner supplied goal"
        model.generate(row: f.row, document: f.document)
        model.generate(row: f.row, document: f.document)
        try await settle(model)
        XCTAssertEqual(calls.count, 1)
        XCTAssertEqual(calls[0].0, "recording_report_submit")
        XCTAssertEqual(recordingWireInteger(calls[0].1["expected_revision"]), 2)
        XCTAssertEqual(calls[0].1["expected_projection_digest"] as? String, f.document.projectionDigest)
        XCTAssertTrue(calls[0].1["cadence"] is NSNull)
        XCTAssertEqual(recordingWireBoolean(calls[0].1["user_initiated"]), true)
        XCTAssertEqual(model.artifact?.warnings, ["unsupported_owner_omitted"])
        XCTAssertEqual(model.artifact?.sourceRefs, ["line1"])
        XCTAssertEqual(model.status, "Report ready.")
    }

    func testHeldReplyLeavesMainActorResponsiveAndNavigationRejectsLateArtifact() async throws {
        let f = try fixture()
        var pending: CheckedContinuation<ScarecrowRecordingDocumentResponse, Error>?
        var requestID = "", intent = ""
        let entered = expectation(description: "report submit held")
        let model = ScarecrowRecordingReportViewModel(root: f.root) { name, payload, id in
            if name == "recording_report_cancel" { return .init(requestID: id, command: name, ok: true, state: "stopped", payload: f.status(intent: payload["intent_id"] as! String, state: "cancelled")) }
            requestID = id; intent = payload["intent_id"] as! String
            return try await withCheckedThrowingContinuation { pending = $0; entered.fulfill() }
        }
        model.generate(row: f.row, document: f.document)
        await fulfillment(of: [entered], timeout: 1)
        XCTAssertTrue(model.isPending)
        let progressed = expectation(description: "MainActor progresses during model job")
        Task { @MainActor in progressed.fulfill() }
        await fulfillment(of: [progressed], timeout: 0.5)
        model.navigationChanged()
        pending?.resume(returning: .init(requestID: requestID, command: "recording_report_submit", ok: true, state: "stopped", payload: f.status(intent: intent)))
        await Task.yield()
        XCTAssertNil(model.artifact)
        XCTAssertFalse(model.isPending)
    }

    func testFailedRetryUsesSameIntentAndRegenerationUsesNewIntent() async throws {
        let f = try fixture()
        var intents: [String] = []
        let model = ScarecrowRecordingReportViewModel(root: f.root) { name, payload, id in
            let intent = payload["intent_id"] as! String
            intents.append(intent)
            return .init(requestID: id, command: name, ok: true, state: "stopped", payload: f.status(intent: intent, state: intents.count == 1 ? "failed" : "completed"))
        }
        model.generate(row: f.row, document: f.document); try await settle(model)
        XCTAssertNotNil(model.errorMessage)
        model.generate(row: f.row, document: f.document); try await settle(model)
        XCTAssertEqual(intents[0], intents[1])
        model.generate(row: f.row, document: f.document); try await settle(model)
        XCTAssertNotEqual(intents[1], intents[2])
    }

    func testReceiptGuardsRejectForgedPathDigestAndCoercedRevision() throws {
        let f = try fixture()
        for (key, value) in [("relative_path", "reports/../../outside.md" as Any), ("sha256", "bad"), ("revision", true),
                             ("source_refs", ["line1", "line1"]), ("source_refs", ["line\n1"])] {
            var raw = f.receipt(); raw[key] = value
            XCTAssertThrowsError(try ScarecrowRecordingReportArtifact.decode(raw, selection: f.selection, intentID: "report-test", intentDigest: f.id))
        }
    }

    func testExactSaveDestinationAndCancelledSave() async throws {
        let f = try fixture()
        let model = ScarecrowRecordingReportViewModel(root: f.root) { name, payload, id in
            .init(requestID: id, command: name, ok: true, state: "stopped", payload: f.status(intent: payload["intent_id"] as! String))
        }
        model.generate(row: f.row, document: f.document); try await settle(model)
        let destination = f.root.appendingPathComponent("Owner selected report.custom")
        await model.saveCopy(to: nil)
        XCTAssertFalse(FileManager.default.fileExists(atPath: destination.path))
        await model.saveCopy(to: destination)
        XCTAssertEqual(try Data(contentsOf: destination), f.data)
    }

    func testStatusDigestDriftIsRejectedUnderSameIntent() async throws {
        let f = try fixture()
        let model = ScarecrowRecordingReportViewModel(root: f.root) { name, payload, id in
            var reply = f.status(intent: payload["intent_id"] as! String, state: name == "recording_report_submit" ? "running" : "completed")
            if name == "recording_report_status" { reply["intent_digest"] = String(repeating: "e", count: 64) }
            return .init(requestID: id, command: name, ok: true, state: "stopped", payload: reply)
        }
        model.generate(row: f.row, document: f.document); try await settle(model)
        XCTAssertNil(model.artifact)
        XCTAssertNotNil(model.errorMessage)
    }

    func testHeldCopyCancellationDrainsAndDuplicateSaveDoesNotWrite() async throws {
        let f = try fixture()
        let entered = expectation(description: "owned report read held")
        let release = DispatchSemaphore(value: 0)
        let model = ScarecrowRecordingReportViewModel(root: f.root, readArtifact: { artifact in
            entered.fulfill(); _ = release.wait(timeout: .now() + 2)
            return try artifact.verifiedBytes()
        }) { name, payload, id in
            .init(requestID: id, command: name, ok: true, state: "stopped", payload: f.status(intent: payload["intent_id"] as! String))
        }
        model.generate(row: f.row, document: f.document); try await settle(model)
        let first = f.root.appendingPathComponent("cancelled.md"), duplicate = f.root.appendingPathComponent("duplicate.md")
        let copy = Task { await model.saveCopy(to: first) }
        await fulfillment(of: [entered], timeout: 1)
        XCTAssertTrue(model.isPending)
        XCTAssertEqual(model.status, "Saving report…")
        await model.saveCopy(to: duplicate)
        model.cancel()
        XCTAssertTrue(model.isPending)
        release.signal()
        await copy.value
        XCTAssertFalse(model.isPending)
        XCTAssertFalse(FileManager.default.fileExists(atPath: first.path))
        XCTAssertFalse(FileManager.default.fileExists(atPath: duplicate.path))
    }

    func testAcknowledgedCancelAllowsNewExplicitIntent() async throws {
        let f = try fixture()
        var first: (String, String, CheckedContinuation<ScarecrowRecordingDocumentResponse, Error>)?
        var intents: [String] = []
        let entered = expectation(description: "initial report held")
        let model = ScarecrowRecordingReportViewModel(root: f.root) { name, payload, id in
            let intent = payload["intent_id"] as! String
            if name == "recording_report_cancel" {
                return .init(requestID: id, command: name, ok: true, state: "stopped", payload: f.status(intent: intent, state: "cancelled"))
            }
            intents.append(intent)
            if intents.count == 1 {
                return try await withCheckedThrowingContinuation { first = (id, intent, $0); entered.fulfill() }
            }
            return .init(requestID: id, command: name, ok: true, state: "stopped", payload: f.status(intent: intent))
        }
        model.generate(row: f.row, document: f.document)
        await fulfillment(of: [entered], timeout: 1)
        model.cancel(); try await settle(model)
        first?.2.resume(returning: .init(requestID: first!.0, command: "recording_report_submit", ok: true, state: "stopped", payload: f.status(intent: first!.1, state: "cancelled")))
        model.generate(row: f.row, document: f.document); try await settle(model)
        XCTAssertEqual(intents.count, 2)
        XCTAssertNotEqual(intents[0], intents[1])
        XCTAssertNotNil(model.artifact)
    }

    func testFailedStatusShowsPlainReasonInsteadOfCode() async throws {
        let f = try fixture()
        let model = ScarecrowRecordingReportViewModel(root: f.root) { name, payload, id in
            var status = f.status(intent: payload["intent_id"] as! String, state: "failed")
            status["error"] = "archive_context_capacity"
            return .init(requestID: id, command: name, ok: true, state: "stopped", payload: status)
        }
        model.generate(row: f.row, document: f.document); try await settle(model)
        XCTAssertEqual(model.errorMessage, "This recording is too long for a local report.")
        XCTAssertEqual(model.status, "Report not generated.")
    }

    func testRejectedSubmissionMapsBoundedReasonToPlainText() async throws {
        let f = try fixture()
        let model = ScarecrowRecordingReportViewModel(root: f.root) { name, _, id in
            .init(requestID: id, command: name, ok: false, state: "stopped",
                  errorCode: "invalid_command", error: "archive_output_invalid_json")
        }
        model.generate(row: f.row, document: f.document); try await settle(model)
        XCTAssertEqual(model.errorMessage, "The local model's reply could not be used. Retry to generate it again.")
    }

    func testFailureMessagesNeverExposeRawCodes() {
        let codes = ["archive_context_capacity", "archive_context_overflow", "archive_timeout",
                     "archive_output_invalid_json", "archive_output_truncated", "archive_model_load_failed",
                     "archive_resource_busy", "report_source_changed", "archive_job_rejected",
                     "report_request_rejected", "speaker_publication_unproven", "report_artifact_changed",
                     "report_publication_corrupt", "something_new", nil]
        for code in codes {
            let message = ScarecrowRecordingReportViewModel.failureMessage(code)
            XCTAssertFalse(message.contains("_"), "\(code ?? "nil") -> \(message)")
            XCTAssertTrue(message.hasSuffix("."))
        }
        XCTAssertEqual(ScarecrowRecordingReportViewModel.failureMessage("archive_model_load_failed"),
                       "The local summary model is unavailable. Check Models, then retry.")
        XCTAssertEqual(ScarecrowRecordingReportViewModel.failureMessage("speaker_publication_unproven"),
                       "Speaker publication could not be verified. Retry after processing finishes.")
        XCTAssertEqual(ScarecrowRecordingReportViewModel.failureMessage("report_artifact_changed"),
                       "The saved report could not be verified. Regenerate to create it again.")
    }

    func testLoadStatusForCompletedReportAndNeedsRegeneration() async throws {
        let f = try fixture()
        var calls: [String] = []
        let model = ScarecrowRecordingReportViewModel(root: f.root) { name, payload, id in
            calls.append(name)
            if name == "recording_report_status" {
                var st = f.status(intent: "auto-report-session")
                st["recording_id"] = "session"
                st["needs_regeneration"] = true
                return .init(requestID: id, command: name, ok: true, state: "stopped", payload: st)
            }
            let intent = payload["intent_id"] as! String
            return .init(requestID: id, command: name, ok: true, state: "stopped", payload: f.status(intent: intent))
        }
        await model.loadStatus(row: f.row, document: f.document)
        XCTAssertEqual(model.status, "Needs regeneration.")
        XCTAssertEqual(model.primaryActionTitle, "Regenerate")
        XCTAssertNotNil(model.artifact)

        // Regenerate creates a new intent
        model.generate(row: f.row, document: f.document)
        try await settle(model)
        XCTAssertEqual(calls, ["recording_report_status", "recording_report_submit"])
        XCTAssertEqual(model.status, "Report ready.")
    }

    func testTemplateChoicesIncludeBuiltInAndCustomReportTemplates() throws {
        let templates = try ScarecrowRecordingReportViewModel.decodeTemplates([
            "schema_version": 1,
            "templates": [
                ["id": "meeting-report", "label": "Meeting Report"],
                ["id": "one-on-one", "label": "One-on-one"],
            ],
        ])

        XCTAssertEqual(templates.map(\.id), ["meeting-report", "one-on-one"])
        XCTAssertEqual(templates.map(\.label), ["Meeting Report", "One-on-one"])
    }

    func testLoadStatusDeferredUnprovenSpeakerPublication() async throws {
        let f = try fixture()
        let model = ScarecrowRecordingReportViewModel(root: f.root) { name, _, id in
            .init(requestID: id, command: name, ok: true, state: "stopped", payload: [
                "schema_version": 1, "recording_id": "session", "intent_id": "auto-report-session",
                "intent_digest": f.id, "kind": "report", "state": "deferred",
                "error": "speaker_publication_unproven", "artifact": NSNull(),
                "needs_regeneration": false
            ])
        }
        await model.loadStatus(row: f.row, document: f.document)
        XCTAssertEqual(model.status, "Recording has priority. Retry after processing finishes.")
        XCTAssertEqual(model.errorMessage, "Speaker publication could not be verified. Retry after processing finishes.")
        XCTAssertEqual(model.primaryActionTitle, "Retry")
    }

    func testLoadStatusWaitsForAutomaticReportThenExposesVerifiedMarkdown() async throws {
        let f = try fixture()
        var statusCalls = 0
        let model = ScarecrowRecordingReportViewModel(root: f.root) { name, _, id in
            statusCalls += 1
            var status = f.status(intent: "automatic-intent", state: statusCalls == 1 ? "running" : "completed")
            status["recording_id"] = "session"
            return .init(requestID: id, command: name, ok: true, state: "stopped", payload: status)
        }

        await model.loadStatus(row: f.row, document: f.document)

        XCTAssertEqual(statusCalls, 2)
        XCTAssertEqual(model.status, "Report ready.")
        XCTAssertNotNil(model.artifact)
        XCTAssertEqual(model.artifact?.fileURL.lastPathComponent, "report.md")
    }

    func testRetryReloadsTemplatesAfterTemplateLoadFailure() async throws {
        let f = try fixture()
        var calls: [String] = []
        let model = ScarecrowRecordingReportViewModel(root: f.root) { name, _, id in
            calls.append(name)
            guard calls.count > 1 else {
                return .init(requestID: id, command: name, ok: false, state: "stopped", error: "report_service_closed")
            }
            return .init(requestID: id, command: name, ok: true, state: "stopped",
                         payload: ["schema_version": 1, "templates": [["id": "meeting-report", "label": "Meeting Report"]]])
        }
        await model.loadTemplates()
        XCTAssertTrue(model.templates.isEmpty)
        XCTAssertEqual(model.errorMessage, "Recording resources are busy. Retry after processing finishes.")
        XCTAssertTrue(model.canGenerate, "Retry must stay clickable after a template-load failure")
        await model.primaryAction(row: f.row, document: f.document)
        XCTAssertEqual(calls, ["recording_report_templates", "recording_report_templates"])
        XCTAssertEqual(model.templates.map(\.id), ["meeting-report"])
        XCTAssertNil(model.errorMessage)
    }
}
