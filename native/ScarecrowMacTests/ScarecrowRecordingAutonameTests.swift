import AppKit
import SwiftUI
import CryptoKit
import Darwin
import AVFAudio
import Foundation
import XCTest
import ScarecrowShared
@testable import ScarecrowMac

@MainActor
private final class TitleBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    let root: URL
    let address: String
    let source: String
    var requests: [String] = []
    var starts = 0
    var hold = false
    var release = false
    var staleProjection = false
    enum Failure {
        case rejected(code: String, error: String)
        case polled(error: String, message: String? = nil)
        case invalidFrame
    }
    var failure: Failure?
    var beforeFinalSnapshot: (() -> Void)?
    private var snapshots = 0
    private var intent = ""
    private var date = ""
    init(root: URL, address: String) throws {
        self.root = root; self.address = address
        source = SHA256.hash(data: try Data(contentsOf: root.appendingPathComponent(address + "/transcript.jsonl"))).map { String(format: "%02x", $0) }.joined()
    }
    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String,
                      accepted: Bool, note: String?) async throws {}
    var documentPayload: [String: Any] {
        ["session_id": address, "source_sha256": source, "revision": 0, "document_version": 3,
         "has_conflict": false, "is_read_only": false, "has_more": false,
         "entries": [], "history": [], "receipts": [], "retained_corrections": [],
         "summary_chunks": [] as [String], "summary_available": false]
    }
    func sendDocumentCommand(name: String, payload: [String: Any], requestID: String) async throws -> ScarecrowRecordingDocumentResponse {
        requests.append(name)
        var value: [String: Any] = [:]
        switch name {
        case "recording_document":
            value = documentPayload
        case "recording_snapshot":
            snapshots += 1
            if snapshots == 2 { beforeFinalSnapshot?() }
            value = ["recording_id": address, "source_digest": source, "revision": 0,
                     "projection_digest": String(repeating: staleProjection && snapshots > 1 ? "c" : "a", count: 64)]
        case "archive_job_admit":
            intent = try XCTUnwrap(payload["intent_id"] as? String)
            date = try XCTUnwrap((payload["template"] as? [String: Any])?["date"] as? String)
            XCTAssertEqual(payload["expected_source_sha256"] as? String, source)
            XCTAssertEqual(payload["expected_projection_digest"] as? String, String(repeating: "a", count: 64))
            value = status("admitted")
        case "archive_job_start", "archive_job_status":
            if name == "archive_job_start" { starts += 1 }
            switch failure {
            case let .rejected(code, error) where name == "archive_job_start":
                return .init(requestID: requestID, command: name, ok: false, state: "stopped",
                             errorCode: code, error: error)
            case .invalidFrame where name == "archive_job_start":
                throw ScarecrowBridgeClientError.invalidFrame
            case .polled where name == "archive_job_start":
                value = status("running")
            case let .polled(error, message):
                value = status("failed")
                value["error"] = error
                value["message"] = message
            default:
                if hold && !release { value = status("running") }
                else {
                    let directory = root.appendingPathComponent(address + "/archive_jobs/" + intent)
                    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
                    let result: [String: Any] = ["intent_digest": String(repeating: "b", count: 64), "kind": "title", "source_revision": 0,
                        "source_digest": source, "projection_digest": String(repeating: "a", count: 64),
                        "title": ["schema_version": 1, "title": "Local Project Planning", "date": date, "display_title": date + " Local Project Planning"]]
                    try JSONSerialization.data(withJSONObject: result).write(to: directory.appendingPathComponent("result.json"))
                    value = status("completed"); value["result_path"] = directory.appendingPathComponent("result.json").path
                }
            }
        case "archive_job_cancel": value = status("cancelled")
        default: XCTFail("Unexpected title command \(name)")
        }
        return .init(requestID: requestID, command: name, ok: true, state: "stopped", payload: value)
    }
    private func status(_ state: String) -> [String: Any] {
        ["intent_id": intent, "intent_digest": String(repeating: "b", count: 64), "kind": "title", "state": state]
    }
}

@MainActor
final class ScarecrowRecordingAutonameTests: XCTestCase {
    private let address = "2026-10-15_10-00-00"
    private func fixture() throws -> (URL, UserDefaults, ScarecrowMacRecordingsViewModel, TitleBridge) {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("scarecrow-autoname-test-\(UUID().uuidString)")
        let session = root.appendingPathComponent(address)
        try FileManager.default.createDirectory(at: session, withIntermediateDirectories: true)
        try Data("{\"type\":\"transcript\",\"text\":\"synthetic\"}\n".utf8).write(to: session.appendingPathComponent("transcript.jsonl"))
        try writeSyntheticWAV(session.appendingPathComponent("audio.wav"))
        let suite = "ScarecrowAutonameTests.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        addTeardownBlock { ScarecrowTestSuite.remove(defaults, suite: suite); try? FileManager.default.removeItem(at: root) }
        let row = try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: root).load().first { $0.canonicalDirectoryName == address })
        XCTAssertEqual(row.processingState, .complete, "Title lifecycle requires a catalog-qualified completed recording")
        let bridge = try TitleBridge(root: root, address: address)
        let document = try XCTUnwrap(ScarecrowRecordingDocument.fromPayload(bridge.documentPayload))
        XCTAssertFalse(document.isReadOnly); XCTAssertFalse(document.hasConflict)
        return (root, defaults, .init(recordingsDirectory: root), bridge)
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
    private func wait(_ library: ScarecrowMacRecordingsViewModel) async throws {
        for _ in 0..<300 where library.isAutomaticallyTitling { try await Task.sleep(for: .milliseconds(10)) }
        XCTAssertFalse(library.isAutomaticallyTitling)
    }
    private func catalogRow(in root: URL) throws -> ScarecrowMacRecordingRow {
        try XCTUnwrap(ScarecrowMacRecordingCatalog(recordingsDirectory: root).load().first {
            $0.canonicalDirectoryName == address
        })
    }

    func testSuggestTitleRetriesFailedAutomaticTitle() async throws {
        let (root, defaults, library, bridge) = try fixture()
        let prefs = ScarecrowRecordingDefaults(defaults: defaults)
        let store = ScarecrowMacRecordingMetadataStore(recordingsDirectory: root)
        bridge.failure = .polled(error: "archive_model_load_failed")
        library.automaticTitle(afterCompletion: address, bridge: bridge, preferences: prefs)
        try await wait(library)
        XCTAssertEqual(bridge.starts, 1)
        XCTAssertTrue(bridge.requests.contains("archive_job_status"))
        XCTAssertTrue(try store.load().isEmpty)

        let row = try catalogRow(in: root)
        XCTAssertTrue(library.canSuggestTitle(for: row))
        bridge.failure = nil
        library.suggestTitle(for: row, bridge: bridge, preferences: prefs)
        XCTAssertFalse(library.canSuggestTitle(for: row), "A pending title hides the retry action")
        try await wait(library)
        XCTAssertEqual(bridge.starts, 2)
        let metadata = try XCTUnwrap(store.load()[address])
        XCTAssertEqual(metadata.displayTitle, "2026-10-15 Local Project Planning")
        XCTAssertEqual(metadata.titleOrigin, "generated")
        XCTAssertFalse(library.canSuggestTitle(for: try catalogRow(in: root)))
    }

    func testSuggestTitlePreservesOwnerTitleEvenWithStaleRow() async throws {
        let (root, defaults, library, bridge) = try fixture()
        let untitled = try catalogRow(in: root)
        let saved = await library.saveMetadata(sessionID: address, displayTitle: "Owner typed name", details: nil)
        XCTAssertTrue(saved)
        let titled = try catalogRow(in: root)
        XCTAssertFalse(library.canSuggestTitle(for: titled))
        for row in [titled, untitled] {
            library.suggestTitle(for: row, bridge: bridge, preferences: .init(defaults: defaults))
            try await wait(library)
            let metadata = try XCTUnwrap(ScarecrowMacRecordingMetadataStore(recordingsDirectory: root).load()[address])
            XCTAssertEqual(metadata.displayTitle, "Owner typed name")
            XCTAssertEqual(metadata.titleOrigin, "manual")
        }
    }

    func testSuggestTitleWorksWithAutomaticTitlesDisabled() async throws {
        let (root, defaults, library, bridge) = try fixture()
        let prefs = ScarecrowRecordingDefaults(defaults: defaults)
        prefs.saveAutomaticTitles(false)
        let row = try catalogRow(in: root)
        XCTAssertTrue(library.canSuggestTitle(for: row))
        library.suggestTitle(for: row, bridge: bridge, preferences: prefs)
        try await wait(library)
        XCTAssertEqual(bridge.starts, 1)
        XCTAssertEqual(try catalogRow(in: root).displayTitle, "2026-10-15 Local Project Planning")
    }

    func testMountedSuggestTitleButtonInvokesRowAndDisappearsAfterRename() async throws {
        let (root, _, library, bridge) = try fixture()
        let row = try catalogRow(in: root)
        library.refresh()
        for _ in 0..<300 where library.isRefreshing { try await Task.sleep(for: .milliseconds(10)) }
        XCTAssertEqual(library.rows.map(\.canonicalDirectoryName), [address])
        let client = ScarecrowRecordingDocumentClient(bridge: bridge, recordingsDirectory: root)
        var invoked: [String] = []
        let view = ScarecrowRecordingLibraryView(library: library, client: client, autoRefresh: false,
            suggestTitle: { invoked.append($0.canonicalDirectoryName) })
        typealias AX = ScarecrowHostingAccessibility
        AX.enable(for: self)
        let bounds = NSRect(x: 0, y: 0, width: 1100, height: 680)
        let window = NSWindow(contentRect: bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        defer { window.close() }
        let host = NSHostingView(rootView: view)
        host.frame = bounds
        window.contentView = host
        let identifier = "scarecrow.recordings.suggestTitle." + address
        let found = await AX.element(identifier, in: host)
        let button = try XCTUnwrap(found)
        XCTAssertEqual(AX.value(button, "accessibilityRole") as? String, "AXButton")
        XCTAssertTrue(["accessibilityLabel", "accessibilityTitle"].contains {
            AX.value(button, $0) as? String == "Suggest title"
        })
        try retainSuggestTitleRender(host)
        XCTAssertEqual(AX.performPress(button), true)
        await AX.drain(host)
        XCTAssertEqual(invoked, [row.canonicalDirectoryName])

        let saved = await library.saveMetadata(sessionID: address, displayTitle: "Owner typed name", details: nil)
        XCTAssertTrue(saved)
        await AX.drain(host)
        XCTAssertTrue(AX.text(in: host).contains("Owner typed name"))
        let hidden = await AX.element(identifier, in: host, timeout: 0.2)
        XCTAssertNil(hidden)
        XCTAssertFalse(AX.text(in: host).contains("Suggest title"))
    }

    private func retainSuggestTitleRender(_ host: NSView) throws {
        guard let path = ProcessInfo.processInfo.environment["SCARECROW_SUGGEST_TITLE_RENDER_DIR"] else { return }
        guard (path as NSString).isAbsolutePath else { return XCTFail("Expected an absolute render directory") }
        let directory = URL(fileURLWithPath: path, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let bitmap = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
        host.effectiveAppearance.performAsCurrentDrawingAppearance { host.cacheDisplay(in: host.bounds, to: bitmap) }
        try XCTUnwrap(bitmap.representation(using: .png, properties: [:])).write(
            to: directory.appendingPathComponent("suggest-title-action.png"), options: .atomic)
    }

    func testDisabledPreferenceInvokesNoJobAndLegacyUnknownTitleWins() async throws {
        let (root, defaults, library, bridge) = try fixture()
        let prefs = ScarecrowRecordingDefaults(defaults: defaults)
        prefs.saveAutomaticTitles(false)
        library.automaticTitle(afterCompletion: address, bridge: bridge, preferences: prefs)
        XCTAssertTrue(bridge.requests.isEmpty); XCTAssertFalse(library.isAutomaticallyTitling)
        let legacy: [String: Any] = [address: ["displayTitle": "Owner legacy title", "details": "Owner details", "titleOrigin": "unknown"]]
        try JSONSerialization.data(withJSONObject: legacy).write(to: root.appendingPathComponent(ScarecrowMacRecordingMetadataStore.sidecarName))
        prefs.saveAutomaticTitles(true)
        library.automaticTitle(afterCompletion: address, bridge: bridge, preferences: prefs); try await wait(library)
        XCTAssertTrue(bridge.requests.isEmpty)
        XCTAssertEqual(try ScarecrowMacRecordingMetadataStore(recordingsDirectory: root).load()[address]?.titleOrigin, "manual")
    }
    func testGeneratedTitleDateReceiptIdempotenceAndUndoKeepCanonicalIdentity() async throws {
        let (root, defaults, library, bridge) = try fixture()
        let bytes = try Data(contentsOf: root.appendingPathComponent(address + "/transcript.jsonl"))
        let prefs = ScarecrowRecordingDefaults(defaults: defaults)
        library.automaticTitle(afterCompletion: address, bridge: bridge, preferences: prefs); try await wait(library)
        let undo = try XCTUnwrap(library.automaticTitleUndo)
        let store = ScarecrowMacRecordingMetadataStore(recordingsDirectory: root)
        XCTAssertEqual(try store.load()[address]?.displayTitle, "2026-10-15 Local Project Planning")
        XCTAssertEqual(try store.load()[address]?.titleReceipt?.intentID, undo.receipt.intentID)
        library.automaticTitle(afterCompletion: address, bridge: bridge, preferences: prefs); try await wait(library)
        XCTAssertEqual(bridge.starts, 1)
        await library.undoAutomaticTitle(undo)
        XCTAssertNil(try store.load()[address]?.displayTitle)
        XCTAssertEqual(try Data(contentsOf: root.appendingPathComponent(address + "/transcript.jsonl")), bytes)
        XCTAssertTrue(FileManager.default.fileExists(atPath: root.appendingPathComponent(address).path))
    }
    func testManualDuringInferenceAndProjectionDriftPreventPublication() async throws {
        for manual in [false, true] {
            let (root, defaults, library, bridge) = try fixture()
            bridge.hold = true; bridge.staleProjection = !manual
            library.automaticTitle(afterCompletion: address, bridge: bridge, preferences: .init(defaults: defaults))
            for _ in 0..<200 where bridge.starts == 0 { try await Task.sleep(for: .milliseconds(10)) }
            XCTAssertEqual(bridge.starts, 1)
            let store = ScarecrowMacRecordingMetadataStore(recordingsDirectory: root)
            if manual { try store.update(sessionID: address, displayTitle: "Owner title", details: "Owner details") }
            bridge.release = true; try await wait(library)
            XCTAssertNil(library.automaticTitleUndo)
            XCTAssertEqual(try store.load()[address]?.displayTitle, manual ? "Owner title" : nil)
            XCTAssertEqual(try store.load()[address]?.details, manual ? "Owner details" : nil)
        }
    }
    func testModelFailureKeepsDefaultNameWithoutBannerOrWrites() async throws {
        let (root, defaults, library, bridge) = try fixture()
        bridge.failure = .polled(error: "archive_model_load_failed")
        library.automaticTitle(afterCompletion: address, bridge: bridge, preferences: .init(defaults: defaults))
        try await wait(library)
        XCTAssertEqual(bridge.starts, 1)
        XCTAssertNil(library.automaticTitleStatus, "A model failure must not leave a visible banner")
        XCTAssertNil(library.automaticTitleUndo); XCTAssertNil(library.errorMessage)
        XCTAssertTrue(bridge.requests.contains("archive_job_cancel"))
        XCTAssertTrue(try ScarecrowMacRecordingMetadataStore(recordingsDirectory: root).load().isEmpty)
    }
    private func captureTitleFailure(_ failure: TitleBridge.Failure) async throws -> (skip: String, messages: [String]) {
        let (_, defaults, library, bridge) = try fixture()
        bridge.failure = failure
        let sink = ScarecrowMemoryLogSink()
        ScarecrowLog.shared.replaceSinks([sink])
        let previousLevel = ScarecrowLog.shared.minimumLevel
        ScarecrowLog.shared.minimumLevel = .debug
        defer {
            ScarecrowLog.shared.minimumLevel = previousLevel
            ScarecrowLog.shared.replaceSinks([])
        }

        library.automaticTitle(afterCompletion: address, bridge: bridge, preferences: .init(defaults: defaults))
        try await wait(library)
        XCTAssertEqual(bridge.starts, 1)
        if case .polled = failure {
            XCTAssertTrue(bridge.requests.contains("archive_job_status"))
        }
        let records = sink.drain()
        let skip = try XCTUnwrap(records.first {
            $0.category == ScarecrowLogCategory.ui && $0.level == .warning && $0.message.contains("Automatic title skipped")
        })
        return (skip.message, records.map(\.message))
    }
    func testAutomaticTitleSkipLogsPolledModelFailure() async throws {
        let log = try await captureTitleFailure(.polled(error: "archive_model_load_failed"))
        XCTAssertNotNil(log.skip.range(of: #"\barchive_model_load_failed\b"#, options: .regularExpression),
                        "Expected archive_model_load_failed in '\(log.skip)'")
    }
    func testAutomaticTitleSkipLogsImmediateRejectionReason() async throws {
        let log = try await captureTitleFailure(.rejected(code: "invalid_command", error: "archive_timeout"))
        XCTAssertNotNil(log.skip.range(of: #"\barchive_timeout\b"#, options: .regularExpression),
                        "Expected archive_timeout in '\(log.skip)'")
    }
    private let unknownCode = "unrecognized_fixture_code"
    private let transcriptMarker = "MoonlitTurnip427"

    private func assertPrivateFallback(_ failure: TitleBridge.Failure) async throws {
        let log = try await captureTitleFailure(failure)
        XCTAssertNotNil(log.skip.range(of: #"\bother\b"#, options: .regularExpression),
                        "Expected other in '\(log.skip)'")
        XCTAssertFalse(log.messages.contains { $0.contains(unknownCode) })
        XCTAssertFalse(log.messages.contains { $0.contains(transcriptMarker) })
    }
    func testAutomaticTitleSkipHidesUnknownImmediateRejection() async throws {
        try await assertPrivateFallback(.rejected(code: unknownCode, error: "Synthetic transcript mentions \(transcriptMarker)."))
    }
    func testAutomaticTitleSkipHidesUnknownPolledFailure() async throws {
        try await assertPrivateFallback(.polled(error: unknownCode, message: "Synthetic transcript mentions \(transcriptMarker)."))
    }
    func testAutomaticTitleSkipHidesThrownClientError() async throws {
        let log = try await captureTitleFailure(.invalidFrame)
        XCTAssertNotNil(log.skip.range(of: #"\bother\b"#, options: .regularExpression),
                        "Expected other in '\(log.skip)'")
        for detail in ["ScarecrowBridgeClientError", "invalidFrame", ScarecrowBridgeClientError.invalidFrame.localizedDescription] {
            XCTAssertFalse(log.messages.contains { $0.contains(detail) })
        }
    }
    func testOwnerRenameAfterGeneratedTitleWinsAndSecondRunIsNoOp() async throws {
        let (root, defaults, library, bridge) = try fixture()
        let prefs = ScarecrowRecordingDefaults(defaults: defaults)
        library.automaticTitle(afterCompletion: address, bridge: bridge, preferences: prefs); try await wait(library)
        let store = ScarecrowMacRecordingMetadataStore(recordingsDirectory: root)
        XCTAssertEqual(try store.load()[address]?.titleOrigin, "generated")
        let saved = await library.saveMetadata(sessionID: address, displayTitle: "Owner typed name", details: nil)
        XCTAssertTrue(saved)
        library.automaticTitle(afterCompletion: address, bridge: bridge, preferences: prefs); try await wait(library)
        XCTAssertEqual(bridge.starts, 1)
        XCTAssertEqual(try store.load()[address]?.displayTitle, "Owner typed name")
        XCTAssertEqual(try store.load()[address]?.titleOrigin, "manual")
    }
    func testCancellationKeepsOwnerMetadataAndCancelsExistingIntent() async throws {
        let (root, defaults, library, bridge) = try fixture(); bridge.hold = true
        library.automaticTitle(afterCompletion: address, bridge: bridge, preferences: .init(defaults: defaults))
        for _ in 0..<200 where bridge.starts == 0 { try await Task.sleep(for: .milliseconds(10)) }
        library.cancelAutomaticTitles(); try await wait(library)
        XCTAssertTrue(bridge.requests.contains("archive_job_cancel")); XCTAssertNil(library.automaticTitleUndo)
        XCTAssertTrue(try ScarecrowMacRecordingMetadataStore(recordingsDirectory: root).load().isEmpty)
    }
    func testUndoCannotTargetAnotherLibraryWithCopiedIntentMetadata() async throws {
        let (root, defaults, library, bridge) = try fixture()
        library.automaticTitle(afterCompletion: address, bridge: bridge, preferences: .init(defaults: defaults))
        try await wait(library)
        let undo = try XCTUnwrap(library.automaticTitleUndo)
        let (other, _, _, _) = try fixture()
        let name = ScarecrowMacRecordingMetadataStore.sidecarName
        try Data(contentsOf: root.appendingPathComponent(name)).write(to: other.appendingPathComponent(name))
        library.reconfigure(recordingsDirectory: other)
        await library.undoAutomaticTitle(undo)
        XCTAssertEqual(try ScarecrowMacRecordingMetadataStore(recordingsDirectory: other).load()[address]?.displayTitle,
                       "2026-10-15 Local Project Planning")
        XCTAssertNotNil(library.errorMessage)
    }
    func testCancellationWhileGeneratedWriterWaitsForLockCannotPublish() async throws {
        let (root, defaults, library, bridge) = try fixture()
        let lock = open(root.appendingPathComponent(".recording-library-metadata.lock").path, O_CREAT | O_RDWR, 0o600)
        XCTAssertGreaterThanOrEqual(lock, 0)
        defer { flock(lock, LOCK_UN); close(lock) }
        var held = false
        bridge.beforeFinalSnapshot = { XCTAssertEqual(flock(lock, LOCK_EX), 0); held = true }
        library.automaticTitle(afterCompletion: address, bridge: bridge, preferences: .init(defaults: defaults))
        for _ in 0..<200 where !held || library.automaticTitleStatus != "Saving automatic title…" {
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertTrue(held)
        try await Task.sleep(for: .milliseconds(30))
        library.cancelAutomaticTitles()
        try await Task.sleep(for: .milliseconds(30))
        flock(lock, LOCK_UN)
        try await wait(library)
        XCTAssertTrue(try ScarecrowMacRecordingMetadataStore(recordingsDirectory: root).load().isEmpty)
        XCTAssertNil(library.automaticTitleUndo)
    }
}
