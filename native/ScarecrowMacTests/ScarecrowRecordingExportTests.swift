import AppKit
import SwiftUI
import CryptoKit
import Foundation
import ScarecrowShared
import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowRecordingExportTests: XCTestCase {
    private struct Fixture {
        let root: URL
        let row: ScarecrowMacRecordingRow
        let document: ScarecrowRecordingDocument
        let data: Data
        let id = String(repeating: "e", count: 64)
        var selection: ScarecrowRecordingExportSelection {
            get throws { try .init(row: row, document: document, root: root) }
        }
        func receipt(options: ScarecrowRecordingExportOptions = .init()) throws -> [String: Any] {
            ["schema_version": 1, "recording_id": row.canonicalDirectoryName,
             "revision": document.revision, "source_sha256": document.sourceSHA256,
             "input_digest": document.inputDigest!, "projection_digest": document.projectionDigest!,
             "options_digest": try options.digest, "export_id": id, "format": options.format.rawValue,
             "relative_path": "exports/\(id)/recording.\(options.format.rawValue)",
             "byte_count": data.count, "sha256": SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined(),
             "warnings": ["selected_summary_stale"]]
        }
        func artifact(options: ScarecrowRecordingExportOptions = .init()) throws -> ScarecrowRecordingExportArtifact {
            try .decode(receipt(options: options), selection: selection, options: options)
        }
    }

    private func fixture() throws -> Fixture {
        let root = FileManager.default.temporaryDirectory.resolvingSymlinksInPath()
            .appendingPathComponent("canonical-export-\(UUID())")
        let id = String(repeating: "e", count: 64)
        let directory = root.appendingPathComponent("session/exports/\(id)")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        addTeardownBlock { try? FileManager.default.removeItem(at: root) }
        let data = Data("Canonical render\nAccepted correction\nSelected summary\n".utf8)
        for format in ScarecrowRecordingExportOptions.Format.allCases {
            try data.write(to: directory.appendingPathComponent("recording.\(format.rawValue)"))
        }
        let row = ScarecrowMacRecordingRow(id: "session", canonicalDirectoryName: "session", recordedAt: Date(),
            source: .local, byteCount: nil, location: .mac, transferBadge: nil, enabledActions: [],
            audioURL: root.appendingPathComponent("session/audio.wav"))
        let entry = ScarecrowRecordingEntry(id: "line1", lineIndex: 0, sourceDigest: String(repeating: "1", count: 64),
            entryType: "transcript", source: "mic", elapsed: 1, timestamp: "", text: "Accepted correction", originalText: "Original words")
        let document = ScarecrowRecordingDocument(sessionID: "session", sourceSHA256: String(repeating: "a", count: 64),
            revision: 2, entries: [entry], projectionDigest: String(repeating: "b", count: 64),
            inputDigest: String(repeating: "c", count: 64), selectedSummaryStale: true)
        return .init(root: root, row: row, document: document, data: data)
    }

    private func model(_ fixture: Fixture, bridge: ExportFixtureBridge) -> ScarecrowRecordingExportViewModel {
        .init(client: .init(bridge: bridge, recordingsDirectory: fixture.root))
    }

    func testSelectedOptionsSentOnceWithPendingAndStaleWarning() async throws {
        let fixture = try fixture()
        let bridge = ExportFixtureBridge()
        bridge.held = true
        let model = model(fixture, bridge: bridge)
        model.options.format = .txt; model.options.timestamps = false; model.options.participants = false
        bridge.payload = try fixture.receipt(options: model.options)
        model.prepare(row: fixture.row, document: fixture.document)
        model.prepare(row: fixture.row, document: fixture.document)
        XCTAssertTrue(model.isPending)
        await bridge.waitUntilEntered()
        XCTAssertEqual(bridge.requests.count, 1)
        let payload = try XCTUnwrap(bridge.requests.first?.1)
        XCTAssertEqual(payload["recording_id"] as? String, "session")
        XCTAssertEqual(recordingWireInteger(payload["expected_revision"]), 2)
        XCTAssertEqual(payload["expected_source_sha256"] as? String, fixture.document.sourceSHA256)
        XCTAssertEqual(payload["expected_projection_digest"] as? String, fixture.document.projectionDigest)
        let options = try XCTUnwrap(payload["options"] as? [String: Any])
        XCTAssertEqual(Set(options.keys), Set(["format", "speakers", "timestamps", "summary", "notes", "tasks", "participants"]))
        XCTAssertEqual(options["format"] as? String, "txt")
        XCTAssertEqual(recordingWireBoolean(options["timestamps"]), false)
        XCTAssertEqual(recordingWireBoolean(options["participants"]), false)
        bridge.release()
        await settle(model)
        XCTAssertEqual(model.artifact?.warnings, ["selected_summary_stale"])
        XCTAssertEqual(model.shareText, String(data: fixture.data, encoding: .utf8))
        XCTAssertTrue(ScarecrowRecordingExportSheet.warningText("selected_summary_stale").contains("out of date"))
        XCTAssertNil(model.errorMessage)
    }

    func testEditedCanonicalBytesSaveAtExactOwnerNameAndCancelledPanelWritesNothing() async throws {
        let fixture = try fixture()
        let bridge = ExportFixtureBridge(); bridge.payload = try fixture.receipt()
        // Recreated document state provides the durable edited selection, not a Swift TXT builder.
        let model = model(fixture, bridge: bridge)
        model.prepare(row: fixture.row, document: fixture.document)
        await settle(model)
        XCTAssertEqual(model.artifact?.selection.revision, 2)
        let destination = fixture.root.appendingPathComponent("Owner selected.name.custom")
        let result = await model.perform(.save(destination))?.value
        XCTAssertEqual(result, destination)
        XCTAssertEqual(try Data(contentsOf: destination), fixture.data)
        XCTAssertTrue(try String(contentsOf: destination, encoding: .utf8).contains(fixture.document.entries[0].text))
        XCTAssertEqual(fixture.document.entries[0].originalText, "Original words")
        let before = try FileManager.default.contentsOfDirectory(atPath: fixture.root.path).sorted()
        model.chooseAndSave { nil }
        await settle(model)
        XCTAssertEqual(try FileManager.default.contentsOfDirectory(atPath: fixture.root.path).sorted(), before)
        XCTAssertNil(model.errorMessage)
    }

    func testNavigationOrOptionsChangeRejectLateReceipt() async throws {
        for changeOptions in [false, true] {
            let fixture = try fixture()
            let bridge = ExportFixtureBridge(); bridge.held = true; bridge.payload = try fixture.receipt()
            let model = model(fixture, bridge: bridge)
            model.prepare(row: fixture.row, document: fixture.document)
            await bridge.waitUntilEntered()
            if changeOptions { model.options.notes = false } else { model.navigationChanged() }
            bridge.release()
            await settle(model)
            XCTAssertNil(model.artifact)
            XCTAssertNil(model.shareText)
        }
    }

    func testMalformedStaleAndTraversalReceiptsAreRejected() throws {
        let fixture = try fixture()
        for (key, value) in ["revision": 3, "recording_id": "another", "format": "txt",
                             "options_digest": String(repeating: "0", count: 64), "projection_digest": "bad",
                             "input_digest": "bad", "source_sha256": "bad", "export_id": "../escape",
                             "relative_path": "/outside/recording.md", "byte_count": true] as [String: Any] {
            var raw = try fixture.receipt(); raw[key] = value
            XCTAssertThrowsError(try ScarecrowRecordingExportArtifact.decode(raw, selection: fixture.selection, options: .init()), key)
        }
    }

    func testSymlinkChangedBytesAndWrongTrustedRootRefuseActions() async throws {
        let fixture = try fixture()
        let artifact = try fixture.artifact()
        let original = try artifact.verifiedBytes()
        XCTAssertEqual(original, fixture.data)
        try Data("tampered".utf8).write(to: artifact.fileURL)
        XCTAssertThrowsError(try artifact.verifiedBytes())
        try fixture.data.write(to: artifact.fileURL)
        let outside = fixture.root.appendingPathComponent("outside.md")
        try fixture.data.write(to: outside)
        try FileManager.default.removeItem(at: artifact.fileURL)
        try FileManager.default.createSymbolicLink(at: artifact.fileURL, withDestinationURL: outside)
        XCTAssertThrowsError(try artifact.verifiedBytes())
        let otherRoot = fixture.root.appendingPathComponent("other")
        let wrongSelection = try ScarecrowRecordingExportSelection(row: fixture.row, document: fixture.document, root: otherRoot)
        let wrong = try ScarecrowRecordingExportArtifact.decode(fixture.receipt(), selection: wrongSelection, options: .init())
        XCTAssertThrowsError(try wrong.verifiedBytes())
        let bridge = ExportFixtureBridge(); bridge.payload = try fixture.receipt()
        let model = model(fixture, bridge: bridge)
        model.prepare(row: fixture.row, document: fixture.document)
        await settle(model)
        XCTAssertNil(model.artifact)
        XCTAssertNotNil(model.errorMessage)
    }

    func testSavePanelAndAudioShareUseOneLeaseAndCancelDrainsBeforeRetry() async throws {
        let fixture = try fixture()
        let bridge = ExportFixtureBridge(); bridge.payload = try fixture.receipt()
        let model = model(fixture, bridge: bridge)
        model.prepare(row: fixture.row, document: fixture.document)
        await settle(model)
        var finishPanel: CheckedContinuation<URL?, Never>?
        model.chooseAndSave { await withCheckedContinuation { finishPanel = $0 } }
        while finishPanel == nil { await Task.yield() }
        XCTAssertTrue(model.isPending)
        let audio = ScarecrowRecordingExportViewModel(export: { _, _, _ in
            XCTFail("Audio exporter cannot run while a destination panel holds the lease")
            throw CancellationError()
        }, discard: { _ in })
        audio.share(fixture.row, channelName: "mic")
        XCTAssertFalse(audio.isPending)
        XCTAssertNotNil(audio.errorMessage)
        model.cancel()
        let destination = fixture.root.appendingPathComponent("must-not-write.md")
        finishPanel?.resume(returning: destination)
        await settle(model)
        XCTAssertFalse(FileManager.default.fileExists(atPath: destination.path))
        model.chooseAndSave { nil }
        await settle(model)
        XCTAssertNil(model.errorMessage)
    }

    func testCancelledHeldArtifactReadDrainsBeforeLeaseReleaseAndDoesNotWriteDestination() async throws {
        let fixture = try fixture()
        let bridge = ExportFixtureBridge(); bridge.payload = try fixture.receipt()
        let model = model(fixture, bridge: bridge)
        model.prepare(row: fixture.row, document: fixture.document)
        await settle(model)
        let entered = expectation(description: "Actual canonical read held after first chunk")
        let releaseRead = DispatchSemaphore(value: 0)
        model.readArtifact = { artifact in
            try artifact.verifiedBytes {
                entered.fulfill()
                guard releaseRead.wait(timeout: .now() + 3) == .success else { throw CancellationError() }
            }
        }
        let destination = fixture.root.appendingPathComponent("cancelled-owner-name.custom")
        let operation = try XCTUnwrap(model.perform(.save(destination)))
        await fulfillment(of: [entered], timeout: 2)
        model.cancel()
        XCTAssertTrue(model.isPending, "Lease remains held until the cancelled read drains")
        XCTAssertTrue(model.isBusy)
        releaseRead.signal()
        let result = await operation.value
        XCTAssertNil(result)
        await settle(model)
        XCTAssertFalse(model.isBusy)
        XCTAssertFalse(FileManager.default.fileExists(atPath: destination.path))
        XCTAssertEqual(try fixture.artifact().verifiedBytes(), fixture.data)
    }

    func testClipboardCopyFailureAndStaleRecordingLeaveExistingPasteboardUntouched() async throws {
        let fixture = try fixture()
        let bridge = ExportFixtureBridge(); bridge.payload = try fixture.receipt()
        let model = model(fixture, bridge: bridge)
        model.prepare(row: fixture.row, document: fixture.document)
        await settle(model)
        let pasteboard = NSPasteboard(name: .init("scarecrow-export-copy-failure-\(UUID().uuidString)"))
        addTeardownBlock { pasteboard.releaseGlobally() }
        pasteboard.clearContents()
        XCTAssertTrue(pasteboard.writeObjects(["Prior clipboard text" as NSString]))
        var staleWrite = false
        model.writeClipboard = { _ in staleWrite = true; return true }
        model.copy(recordingID: "different-recording")
        await settle(model)
        XCTAssertFalse(staleWrite)
        XCTAssertEqual(pasteboard.string(forType: .string), "Prior clipboard text")
        XCTAssertNil(model.errorMessage)

        model.writeClipboard = { _ in false }
        model.copy(recordingID: fixture.row.canonicalDirectoryName)
        await settle(model)
        XCTAssertTrue(model.errorMessage?.contains("could not be copied") == true)
        XCTAssertEqual(pasteboard.string(forType: .string), "Prior clipboard text")
    }

    func testCancelledClipboardReadDoesNotReplaceExistingPasteboardText() async throws {
        let fixture = try fixture()
        let bridge = ExportFixtureBridge(); bridge.payload = try fixture.receipt()
        let model = model(fixture, bridge: bridge)
        model.prepare(row: fixture.row, document: fixture.document)
        await settle(model)
        let pasteboard = NSPasteboard(name: .init("scarecrow-export-copy-cancel-\(UUID().uuidString)"))
        addTeardownBlock { pasteboard.releaseGlobally() }
        pasteboard.clearContents()
        XCTAssertTrue(pasteboard.writeObjects(["Prior clipboard text" as NSString]))
        model.writeClipboard = { ScarecrowClipboardTextWriter.write($0, to: pasteboard) }
        let entered = expectation(description: "Verified canonical copy read held after first chunk")
        let releaseRead = DispatchSemaphore(value: 0)
        model.readArtifact = { artifact in
            try artifact.verifiedBytes {
                entered.fulfill()
                guard releaseRead.wait(timeout: .now() + 3) == .success else { throw CancellationError() }
            }
        }
        let operation = try XCTUnwrap(model.perform(.copy, expectedRecordingID: fixture.row.canonicalDirectoryName))
        await fulfillment(of: [entered], timeout: 2)
        model.cancel()
        XCTAssertTrue(model.isPending)
        releaseRead.signal()
        let result = await operation.value
        XCTAssertNil(result)
        await settle(model)
        XCTAssertEqual(pasteboard.string(forType: .string), "Prior clipboard text")
        XCTAssertFalse(model.isBusy)
    }

    func testClipboardCopyUsesVerifiedCanonicalTextAndTrashFenceDrainsHeldRead() async throws {
        let fixture = try fixture()
        let bridge = ExportFixtureBridge(); bridge.payload = try fixture.receipt()
        let model = model(fixture, bridge: bridge)
        model.prepare(row: fixture.row, document: fixture.document)
        await settle(model)
        let pasteboard = NSPasteboard(name: .init("scarecrow-export-copy-\(UUID().uuidString)"))
        addTeardownBlock { pasteboard.releaseGlobally() }
        model.writeClipboard = { ScarecrowClipboardTextWriter.write($0, to: pasteboard) }
        model.copy(recordingID: fixture.row.canonicalDirectoryName)
        await settle(model)
        XCTAssertEqual(pasteboard.string(forType: .string), String(data: fixture.data, encoding: .utf8))
        XCTAssertEqual(model.statusMessage, "Export copied.")
        XCTAssertNil(model.errorMessage)
        let entered = expectation(description: "Canonical descriptor held across fence")
        let unblock = DispatchSemaphore(value: 0)
        model.readArtifact = { artifact in try artifact.verifiedBytes {
            entered.fulfill()
            guard unblock.wait(timeout: .now() + 3) == .success else { throw CancellationError() }
        } }
        let destination = fixture.root.appendingPathComponent("must-not-save-on-fence.custom")
        let copy = try XCTUnwrap(model.perform(.save(destination)))
        await fulfillment(of: [entered], timeout: 1)
        let intent = UUID().uuidString.lowercased()
        let draining = Task { try await ScarecrowRecordingArchiveOperations.freezeAndDrain(root: fixture.root, recordingID: "session", intentID: intent) }
        while !ScarecrowRecordingArchiveOperations.isFenced(root: fixture.root, recordingID: "session") { await Task.yield() }
        XCTAssertThrowsError(try ScarecrowRecordingArchiveOperations.beginRead(root: fixture.root, recordingID: "session"))
        let other = try ScarecrowRecordingArchiveOperations.beginRead(root: fixture.root, recordingID: "other"); other.close()
        unblock.signal()
        try await draining.value
        let saved = await copy.value
        XCTAssertNil(saved)
        XCTAssertFalse(FileManager.default.fileExists(atPath: destination.path))
        try ScarecrowRecordingArchiveOperations.releaseFence(root: fixture.root, recordingID: "session", intentID: intent)
    }

    func testFailedReceiptReadPreservesExistingOwnerCopy() async throws {
        let fixture = try fixture()
        let bridge = ExportFixtureBridge(); bridge.payload = try fixture.receipt()
        let model = model(fixture, bridge: bridge)
        model.prepare(row: fixture.row, document: fixture.document)
        await settle(model)
        let destination = fixture.root.appendingPathComponent("existing-owner-export.custom")
        let good = Data("Previous successful owner copy".utf8)
        try good.write(to: destination)
        try Data("tampered".utf8).write(to: fixture.artifact().fileURL)
        let result = await model.perform(.save(destination))?.value
        XCTAssertNil(result)
        XCTAssertNotNil(model.errorMessage)
        XCTAssertEqual(try Data(contentsOf: destination), good)
    }

    func testExportReportAndArchiveJobReplyRegistrationRoutesRealClientConsumeToDocumentSubscribers() async throws {
        for command in ["recording_export", "recording_report_templates", "recording_report_submit",
                        "recording_report_status", "recording_report_cancel", "archive_job_admit",
                        "archive_job_start", "archive_job_status", "archive_job_cancel", "recording_trash_prepare",
                        "recording_trash_status", "recording_trash_move", "recording_trash_result", "recording_trash_reconcile"] {
            XCTAssertTrue(ScarecrowBridgeFrameParser.documentCommands.contains(command), command)
            let client = ScarecrowBridgeClient(socketPath: "/synthetic-unused-export.sock", bridgeCommand: ["/usr/bin/false"])
            let requestID = "canonical-\(command)-request"
            let observed = expectation(description: "Real document response route consumed \(command)")
            let subscription = client.subscribeDocumentEvents { response in
                XCTAssertEqual(response.command, command)
                XCTAssertEqual(response.requestID, requestID)
                observed.fulfill()
            }
            let frame = try JSONSerialization.data(withJSONObject: [
                "protocol": ScarecrowBridgeFrameParser.protocolName, "version": 1,
                "type": "response", "command": command, "request_id": requestID,
                "ok": true, "state": "idle", "payload": [:]] as [String: Any])
            let consumed = try client.consume(frame)
            XCTAssertTrue(consumed)
            await fulfillment(of: [observed], timeout: 1)
            withExtendedLifetime(subscription) {}
        }
    }

    func testCorrelatedRuntimeErrorExposesRetry() async throws {
        let fixture = try fixture()
        let bridge = ExportFixtureBridge(); bridge.failure = true
        let model = model(fixture, bridge: bridge)
        model.prepare(row: fixture.row, document: fixture.document)
        await settle(model)
        XCTAssertNotNil(model.errorMessage)
        XCTAssertNil(model.artifact)
        bridge.failure = false; bridge.payload = try fixture.receipt()
        model.prepare(row: fixture.row, document: fixture.document)
        await settle(model)
        XCTAssertNotNil(model.artifact)
        XCTAssertNil(model.errorMessage)
    }

    func testSubtitleFormatsUseCanonicalReceiptAndLegacyWordsStayOptional() throws {
        let fixture = try fixture()
        for format in [ScarecrowRecordingExportOptions.Format.srt, .vtt] {
            var options = ScarecrowRecordingExportOptions(); options.format = format
            let artifact = try fixture.artifact(options: options)
            XCTAssertEqual(artifact.fileURL.pathExtension, format.rawValue)
        }
        XCTAssertNotNil(ScarecrowRecordingExportSheet.subtitleUnavailableReason(fixture.document))
        var raw: [String: Any] = ["entry_id": "line_0", "line_index": 0,
            "source_digest": String(repeating: "a", count: 64), "text": "One two"]
        XCTAssertNil(try XCTUnwrap(ScarecrowRecordingEntry.fromDictionary(raw)).words)
        raw["words"] = [[0.0, 0.1, "One"], [0.2, 0.3, "two"]]
        XCTAssertEqual(try XCTUnwrap(ScarecrowRecordingEntry.fromDictionary(raw)).words?.count, 2)
        let malformed: [[[Any]]] = [[[true, 0.1, "One"]], [[-1.0, 0.1, "One"]],
            [[0.0, Double.infinity, "One"]], [[0.0, 0.2, "One"], [0.1, 0.3, "two"]]]
        for words in malformed {
            raw["words"] = words
            XCTAssertNil(ScarecrowRecordingEntry.fromDictionary(raw))
        }
    }

    func testExplicitReferencesOptionsAgreeWithCanonicalPythonDigestAndSubtitleIdentity() throws {
        var options = ScarecrowRecordingExportOptions()
        let legacy = try options.digest
        XCTAssertFalse(options.references)
        XCTAssertNil(options.dictionary["references"])
        options.references = true
        XCTAssertEqual(options.dictionary["references"] as? Bool, true)
        XCTAssertEqual(try options.digest, "1d0afc95e0e1d1eb1dfd8731d376d0d517f6b0ab1bc64713644598b02a2fe733")
        XCTAssertNotEqual(try options.digest, legacy)
        for format in [ScarecrowRecordingExportOptions.Format.srt, .vtt] {
            options.format = format
            let ignored = try options.digest
            XCTAssertNil(options.dictionary["references"])
            options.references = false
            XCTAssertEqual(try options.digest, ignored)
            options.references = true
        }
    }

    func testReferenceReceiptsRequireBoundedTypedEvidenceAndMatchingProjection() throws {
        let fixture = try fixture()
        var options = ScarecrowRecordingExportOptions(); options.references = true
        var raw = try fixture.receipt(options: options)
        XCTAssertThrowsError(try ScarecrowRecordingExportArtifact.decode(raw, selection: fixture.selection, options: options))
        let catalog: [String: Any] = ["catalog_id": "catalog-1", "revision": 1, "digest": String(repeating: "d", count: 64)]
        let evidence: [String: Any] = [
            "state": "present", "sidecar_sha256": String(repeating: "1", count: 64),
            "frozen_catalog_sha256": String(repeating: "2", count: 64),
            "current_catalog_sha256": String(repeating: "3", count: 64),
            "catalog": catalog, "current_catalog": catalog,
            "projection_digest": fixture.document.projectionDigest!,
            "transcript_revision": 2, "enrichment_revision": 3]
        raw["enrichment"] = evidence
        XCTAssertNoThrow(try ScarecrowRecordingExportArtifact.decode(raw, selection: fixture.selection, options: options))
        for (key, bad) in [("projection_digest", "wrong" as Any), ("transcript_revision", true),
                           ("enrichment_revision", -1), ("sidecar_sha256", "bad"),
                           ("state", "unknown"), ("catalog", ["revision": 1]),
                           ("current_catalog", ["catalog_id": "x", "revision": true, "digest": String(repeating: "d", count: 64)])] {
            var changed = evidence; changed[key] = bad; raw["enrichment"] = changed
            XCTAssertThrowsError(try ScarecrowRecordingExportArtifact.decode(raw, selection: fixture.selection, options: options), key)
        }
        var absent = evidence; absent["state"] = "absent"
        for key in ["sidecar_sha256", "frozen_catalog_sha256", "current_catalog_sha256", "catalog", "current_catalog", "enrichment_revision"] { absent[key] = NSNull() }
        raw["enrichment"] = absent
        XCTAssertNoThrow(try ScarecrowRecordingExportArtifact.decode(raw, selection: fixture.selection, options: options))
    }

    func testReferencesToggleIsMountedAndOptionsChangeCancelsHeldExport() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let fixture = try fixture()
        let bridge = ExportFixtureBridge(); bridge.payload = try fixture.receipt(); bridge.held = true
        let model = model(fixture, bridge: bridge)
        let host = NSHostingView(rootView: ScarecrowRecordingExportSheet(model: model, row: fixture.row, document: fixture.document))
        host.frame = NSRect(x: 0, y: 0, width: 540, height: 760)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false; window.contentView = host
        defer { window.contentView = nil; window.close() }
        await ScarecrowHostingAccessibility.drain(host, duration: 0.15)
        let bitmap = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
        host.cacheDisplay(in: host.bounds, to: bitmap)
        XCTAssertGreaterThan(bitmap.pixelsWide, 0)
        let elements = ScarecrowHostingAccessibility.elements(in: host)
        let labels = elements.flatMap { element in
            ["accessibilityLabel", "accessibilityTitle", "accessibilityValue"].compactMap {
                ScarecrowHostingAccessibility.value(element, $0) as? String
            }
        }
        XCTAssertTrue(elements.contains {
            ScarecrowHostingAccessibility.value($0, "accessibilityIdentifier") as? String == "scarecrow.export.references"
        })
        XCTAssertTrue(labels.contains(where: { $0.contains("References") }), labels.joined(separator: " | "))
        model.prepare(row: fixture.row, document: fixture.document)
        await bridge.waitUntilEntered()
        model.options.references = true
        bridge.release(); await settle(model)
        XCTAssertNil(model.artifact)
        XCTAssertFalse(model.isPending)
        XCTAssertTrue(model.options.references)
    }

    private func settle(_ model: ScarecrowRecordingExportViewModel) async {
        let deadline = Date().addingTimeInterval(3)
        while model.isPending && Date() < deadline { await Task.yield() }
        XCTAssertFalse(model.isPending)
    }
}

@MainActor
private final class ExportFixtureBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var payload: [String: Any] = [:]
    var requests: [(String, [String: Any])] = []
    var held = false
    var failure = false
    private var continuation: CheckedContinuation<Void, Never>?
    private var entered: CheckedContinuation<Void, Never>?
    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {}
    func waitUntilEntered() async {
        if !requests.isEmpty { return }
        await withCheckedContinuation { entered = $0 }
    }
    func release() { held = false; continuation?.resume(); continuation = nil }
    func sendDocumentCommand(name: String, payload: [String: Any], requestID: String) async throws -> ScarecrowRecordingDocumentResponse {
        requests.append((name, payload)); entered?.resume(); entered = nil
        if held { await withCheckedContinuation { continuation = $0 } }
        return .init(requestID: requestID, command: name, ok: !failure, state: "idle", payload: self.payload,
                     errorCode: failure ? "stale" : nil, error: failure ? "Recording changed. Reload and retry." : nil)
    }
}
