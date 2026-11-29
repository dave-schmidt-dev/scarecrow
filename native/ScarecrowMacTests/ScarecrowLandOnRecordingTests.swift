import AppKit
import SwiftUI
import XCTest
@_spi(Testing) import ScarecrowShared
@testable import ScarecrowMac

/// Never answers a capture command; answers each recording document read for the asked folder.
@MainActor
final class LandingBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    private(set) var documentReads: [String] = []
    /// Each answered decision's request id and JSON value, in send order.
    private(set) var decisions: [(id: String, value: String)] = []
    private var sequence = 0
    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String,
                      accepted: Bool, note: String?) async throws {
        decisions.append((request.id, value))
    }

    func sendDocumentCommand(name: String, payload: [String: Any],
                             requestID: String) async throws -> ScarecrowRecordingDocumentResponse {
        guard name == "recording_document", let address = payload["session_id"] as? String else {
            throw ScarecrowBridgeClientError.unsupportedDocuments
        }
        documentReads.append(address)
        return .init(requestID: requestID, command: name, ok: true, state: "stopped", payload: [
            "session_id": address, "source_sha256": "sha256:synthetic", "revision": 1,
            "has_conflict": false, "is_read_only": false, "has_more": false,
            "history": [], "receipts": [], "retained_corrections": [],
            "entries": [["entry_id": "entry-1", "line_index": 0, "source_digest": "digest-1",
                         "text": LandingWire.transcriptText, "original_text": LandingWire.transcriptText]],
            "summary_available": true, "summary_chunks": [LandingWire.summaryText]])
    }

    /// One runtime event framed as `native_bridge/connection.py` sends it, decoded by the client's parser.
    func emit(_ name: String, state: String, _ payload: [String: Any]) throws {
        sequence += 1
        let frame: [String: Any] = [
            "protocol": ScarecrowBridgeFrameParser.protocolName, "version": ScarecrowBridgeFrameParser.version,
            "type": "event", "sequence": sequence, "event": name, "state": state,
            "timestamp": LandingWire.startedAt + Double(sequence), "payload": payload]
        let data = try JSONSerialization.data(withJSONObject: frame)
        onEvent?(try XCTUnwrap(ScarecrowBridgeFrameParser.parse(data), "\(name) must decode as an event"))
    }
}

/// A catalog read held until the test releases it, so rows arrive after `pipeline_finished`.
/// Every later read returns the current rows at once.
@MainActor
final class GatedCatalog {
    var rows: [ScarecrowMacRecordingRow]
    private(set) var loads = 0
    private var holding: Bool
    private var waiting: [CheckedContinuation<[ScarecrowMacRecordingRow], Never>] = []

    init(rows: [ScarecrowMacRecordingRow], holding: Bool = true) {
        self.rows = rows
        self.holding = holding
    }

    func load() async -> [ScarecrowMacRecordingRow] {
        loads += 1
        guard holding else { return rows }
        return await withCheckedContinuation { waiting.append($0) }
    }

    func release() {
        holding = false
        let held = waiting
        waiting = []
        held.forEach { $0.resume(returning: rows) }
    }
}

/// Real-shape payloads: `_transition` state frames carry the full session path while recording
/// and "" once capture closes; `pipeline_finished` carries the folder name.
enum LandingWire {
    static let startedAt = 1_791_000_000.0
    static let folder = "2026-10-12_10-00-00_synthetic-landing"
    static let sessionPath = "/synthetic/recordings/\(folder)"
    static let otherFolder = "2026-10-11_09-00-00"
    static let nextSessionPath = "/synthetic/recordings/2026-10-12_11-00-00"
    static let summaryText = "Synthetic finished summary"
    static let oldLiveSummaryText = "Old live summary stays off the review surface"
    static let transcriptText = "Synthetic transcript line"

    static func state(_ sessionID: String) -> [String: Any] {
        ["session_id": sessionID, "started_at": sessionID.isEmpty ? 0.0 : startedAt]
    }

    static func finished(address: Any, success: Bool = true, discarded: Bool = false,
                         reviewTimedOut: Bool = false) -> [String: Any] {
        ["success": success, "error": NSNull(), "summary_skipped": false, "processing_skipped": false,
         "discarded": discarded, "recording_address": address, "review_timed_out": reviewTimedOut]
    }

    static func summaryReview() -> [String: Any] {
        ["request_id": "synthetic-summary-review", "kind": "summary",
         "prompt": "Review the synthetic summary", "options": ["accept", "edit"],
         "context": ["summary": summaryText, "tasks": []] as [String: Any]]
    }

    static func row(_ folder: String, recordedAt seconds: TimeInterval) -> ScarecrowMacRecordingRow {
        .init(id: folder, canonicalDirectoryName: folder, recordedAt: Date(timeIntervalSince1970: seconds),
              source: .local, byteCount: 100, location: .mac, transferBadge: nil, enabledActions: [.rename],
              audioURL: URL(fileURLWithPath: "/synthetic/recordings/\(folder)/audio.wav"))
    }

    static var catalogRows: [ScarecrowMacRecordingRow] {
        [row(folder, recordedAt: 1_791_000_000), row(otherFolder, recordedAt: 1_790_900_000)]
    }
}

@MainActor
final class ScarecrowLandOnRecordingTests: XCTestCase {
    struct Mounted {
        let bridge: LandingBridge
        let model: ScarecrowLocalRecorderViewModel
        let recordings: ScarecrowMacRecordingsViewModel
        let gate: GatedCatalog
        let host: NSView
    }

    // MARK: Root view

    func testReviewHidesLiveSummaryAndCompletionRefreshesWithoutNavigation() async throws {
        enableAccessibility()
        let mounted = try mount()
        await drain(mounted.host)
        try replayToSummaryReview(mounted.bridge)
        mounted.model.liveSummary = .init(sessionID: LandingWire.sessionPath, revision: 1,
            updatedAt: Date(timeIntervalSince1970: LandingWire.startedAt),
            overview: LandingWire.oldLiveSummaryText)
        await drain(mounted.host)

        let beforeReview = LandingAccessibility(mounted.host)
        XCTAssertTrue(beforeReview.identifiers.contains("scarecrow.liveSummary.panel"))
        XCTAssertTrue(beforeReview.text.contains(LandingWire.oldLiveSummaryText))

        try mounted.bridge.emit("decision_request", state: "processing", LandingWire.summaryReview())
        await drain(mounted.host)
        var tree = LandingAccessibility(mounted.host)
        XCTAssertTrue(tree.identifiers.contains("scarecrow.summary-review"), tree.diagnostic)
        XCTAssertFalse(tree.identifiers.contains("scarecrow.liveSummary.panel"), tree.diagnostic)
        XCTAssertFalse(tree.text.contains(LandingWire.oldLiveSummaryText), tree.diagnostic)
        XCTAssertTrue(tree.identifiers.contains("scarecrow.page.capture"), tree.diagnostic)
        XCTAssertFalse(tree.identifiers.contains("scarecrow.processing.panel"), tree.diagnostic)
        XCTAssertNil(mounted.recordings.openRequest)
        let interactiveSummary = try ScarecrowRenderedText.read(mounted.host)
        XCTAssertEqual(interactiveSummary.components(separatedBy: LandingWire.summaryText).count - 1, 1,
                       interactiveSummary)

        try finishReview(mounted.bridge, address: LandingWire.folder, reviewTimedOut: true)
        let refreshStarted = await waitUntil(mounted.host) {
            mounted.gate.loads == 1 && mounted.recordings.isRefreshing
        }
        XCTAssertTrue(refreshStarted, "Completion starts one catalog refresh")
        await drain(mounted.host)
        let copy = "Summary and tasks saved without review."
        tree = LandingAccessibility(mounted.host)
        XCTAssertEqual(mounted.model.finishedRecordingAddress, LandingWire.folder)
        XCTAssertEqual(mounted.model.reviewTimedOutSummary, LandingWire.summaryText)
        XCTAssertTrue(tree.identifiers.contains("scarecrow.page.capture"), tree.diagnostic)
        XCTAssertFalse(tree.identifiers.contains("scarecrow.page.recordings"), tree.diagnostic)
        XCTAssertFalse(tree.identifiers.contains("scarecrow.liveSummary.panel"), tree.diagnostic)
        XCTAssertTrue(tree.text.contains(LandingWire.summaryText), tree.diagnostic)
        XCTAssertFalse(tree.text.contains(LandingWire.oldLiveSummaryText), tree.diagnostic)
        XCTAssertNil(mounted.recordings.openRequest)
        XCTAssertTrue(mounted.bridge.documentReads.isEmpty)
        let text = try ScarecrowRenderedText.read(mounted.host)
        XCTAssertTrue(text.contains(copy), text)
        XCTAssertEqual(text.components(separatedBy: copy).count - 1, 1, text)
        XCTAssertEqual(text.components(separatedBy: LandingWire.summaryText).count - 1, 1, text)

        mounted.gate.release()
        let catalogRefreshed = await waitUntil(mounted.host) {
            mounted.recordings.rows.count == 2 && !mounted.recordings.isRefreshing
        }
        XCTAssertTrue(catalogRefreshed, "The finished recording appears in the refreshed catalog")
        tree = LandingAccessibility(mounted.host)
        XCTAssertTrue(tree.identifiers.contains("scarecrow.page.capture"), tree.diagnostic)
        XCTAssertNil(mounted.recordings.openRequest)
        XCTAssertTrue(mounted.bridge.documentReads.isEmpty)

        // The completion action opens the actual saved Summary without answering review.
        let openControl = await ScarecrowHostingAccessibility.element(
            "scarecrow.review.saved.open", in: mounted.host)
        let button = try XCTUnwrap(openControl)
        XCTAssertTrue(ScarecrowHostingAccessibility.performPress(button) ?? false)
        XCTAssertTrue(mounted.bridge.decisions.isEmpty)
        let explicitlyOpened = await waitUntil(mounted.host) {
            let current = LandingAccessibility(mounted.host)
            return current.identifiers.contains("scarecrow.page.recordings")
                && mounted.bridge.documentReads == [LandingWire.folder]
                && ((try? ScarecrowRenderedText.read(mounted.host).contains(LandingWire.summaryText)) == true)
        }
        XCTAssertTrue(explicitlyOpened, "An explicit library open still reads the saved summary")
        let detail = try ScarecrowRenderedText.read(mounted.host)
        XCTAssertTrue(detail.contains(copy), detail)
        XCTAssertTrue(detail.contains("Legacy original-source snapshot"), detail)
    }

    func testDroppedExpiryRequestCannotCarryItsNoticeIntoALaterOpen() async throws {
        let (library, gate) = try makeLibrary(holding: false, rows: [])
        library.requestOpen(address: LandingWire.folder, reviewTimedOut: true)
        await settle(library)
        XCTAssertNil(library.openRequest)
        gate.rows = LandingWire.catalogRows
        library.requestOpen(address: LandingWire.folder)
        await settle(library)
        XCTAssertEqual(library.consumeOpenRequest()?.reviewTimedOut, false)
        XCTAssertNil(library.consumeOpenRequest())
    }

    func testNewRecordingBeforeTheCatalogAnswersStaysOnCapture() async throws {
        let mounted = try mount()
        await drain(mounted.host)
        try replayThroughFinish(mounted.bridge, address: LandingWire.folder)
        await drain(mounted.host)
        try mounted.bridge.emit("state", state: "recording", LandingWire.state(LandingWire.nextSessionPath))
        await drain(mounted.host)
        XCTAssertNil(mounted.model.finishedRecordingAddress)

        mounted.gate.release()
        let settled = await waitUntil(mounted.host) { !mounted.recordings.isRefreshing }
        XCTAssertTrue(settled)
        await drain(mounted.host)
        XCTAssertEqual(mounted.recordings.rows.count, 2)
        XCTAssertNil(mounted.recordings.openRequest)
        let tree = LandingAccessibility(mounted.host)
        XCTAssertFalse(tree.text.contains(LandingWire.folder), "A new recording keeps Capture on screen")
        XCTAssertTrue(mounted.bridge.documentReads.isEmpty)
    }

    // MARK: View models

    func testFinishedAddressSurvivesTheStoppedResetAndEachFinishOverwritesIt() throws {
        let bridge = LandingBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge, microphonePermission: CaptureFakePermission())
        addTeardownBlock { @MainActor in model.disconnect() }
        try bridge.emit("state", state: "recording", LandingWire.state(LandingWire.sessionPath))
        try bridge.emit("state", state: "processing", LandingWire.state(""))
        try bridge.emit("pipeline_finished", state: "processing", LandingWire.finished(address: LandingWire.folder))
        try bridge.emit("state", state: "stopped", LandingWire.state(""))
        XCTAssertEqual(model.runtimeState, .stopped)
        XCTAssertTrue(model.transcriptLines.isEmpty, "The STOPPED reset ran")
        XCTAssertEqual(model.finishedRecordingAddress, LandingWire.folder)
        XCTAssertEqual(model.pipelineFinishedRevision, 1)

        // A later failed run (recovery or reprocess) must not re-open the earlier recording.
        try bridge.emit("pipeline_finished", state: "stopped",
                        LandingWire.finished(address: LandingWire.otherFolder, success: false))
        XCTAssertNil(model.finishedRecordingAddress)
        try bridge.emit("pipeline_finished", state: "stopped", LandingWire.finished(address: LandingWire.folder))
        XCTAssertEqual(model.finishedRecordingAddress, LandingWire.folder)
        try bridge.emit("pipeline_finished", state: "discarded",
                        LandingWire.finished(address: NSNull(), discarded: true))
        XCTAssertNil(model.finishedRecordingAddress)
        try bridge.emit("pipeline_finished", state: "stopped", LandingWire.finished(address: LandingWire.folder))
        try bridge.emit("state", state: "recording", LandingWire.state(LandingWire.nextSessionPath))
        XCTAssertNil(model.finishedRecordingAddress, "A new recording clears it")
    }

    func testMatchedRequestUsesTheFolderNameAndIsConsumedOnce() async throws {
        let (library, _) = try makeLibrary(holding: false)
        library.requestOpen(address: LandingWire.sessionPath)
        await settle(library)
        XCTAssertEqual(library.openRequest?.address, LandingWire.folder)
        XCTAssertEqual(library.openRequest?.tab, "Summary")
        XCTAssertEqual(library.consumeOpenRequest()?.address, LandingWire.folder)
        XCTAssertNil(library.openRequest)
        XCTAssertNil(library.consumeOpenRequest())
    }

    func testUnlistedFolderDropsTheRequestAndALaterRefreshDoesNotReviveIt() async throws {
        let (library, gate) = try makeLibrary(holding: false, rows: [LandingWire.row(LandingWire.otherFolder, recordedAt: 1)])
        var missing = 0
        library.requestOpen(address: LandingWire.folder) { missing += 1 }
        await settle(library)
        XCTAssertNil(library.openRequest)
        XCTAssertEqual(missing, 1)

        gate.rows = LandingWire.catalogRows
        library.refresh()
        await settle(library)
        XCTAssertTrue(library.rows.contains { $0.canonicalDirectoryName == LandingWire.folder })
        XCTAssertNil(library.openRequest, "A dropped request must not hijack a later visit")
    }

    func testFailedRefreshDropsTheRequest() async throws {
        let (library, gate) = try makeLibrary(holding: false)
        var fails = true
        library.loadRowsOverride = {
            if fails { throw CocoaError(.fileReadNoPermission) }
            return await gate.load()
        }
        library.requestOpen(address: LandingWire.folder)
        await settle(library)
        XCTAssertNotNil(library.errorMessage)
        XCTAssertNil(library.openRequest)

        fails = false
        library.refresh()
        await settle(library)
        XCTAssertEqual(library.rows.count, 2)
        XCTAssertNil(library.openRequest)
    }

    /// Manual open and Back cancel the whole request; root navigation cancels a waiting one.
    func testCancelledRequestsNeverLand() async throws {
        let (library, gate) = try makeLibrary(holding: true)
        library.requestOpen(address: LandingWire.folder)
        library.cancelOpenRequest()
        library.requestOpen(address: LandingWire.folder)
        library.cancelPendingOpen()
        gate.release()
        await settle(library)
        XCTAssertEqual(library.rows.count, 2)
        XCTAssertNil(library.openRequest)
    }

    // MARK: Harness

    private func replayThroughFinish(_ bridge: LandingBridge, address: String, reviewTimedOut: Bool = false) throws {
        try bridge.emit("state", state: "recording", LandingWire.state(LandingWire.sessionPath))
        try bridge.emit("state", state: "processing", LandingWire.state(LandingWire.sessionPath))
        try bridge.emit("lifecycle", state: "processing", ["action": "capture_closed"])
        try bridge.emit("state", state: "processing", LandingWire.state(""))
        try bridge.emit("state", state: "stopped", LandingWire.state(""))
        try bridge.emit("pipeline_finished", state: "stopped",
                        LandingWire.finished(address: address, reviewTimedOut: reviewTimedOut))
        try bridge.emit("lifecycle", state: "stopped", ["action": "stopped"])
    }

    func replayToSummaryReview(_ bridge: LandingBridge) throws {
        try bridge.emit("state", state: "recording", LandingWire.state(LandingWire.sessionPath))
        try bridge.emit("state", state: "processing", LandingWire.state(LandingWire.sessionPath))
    }

    func finishReview(_ bridge: LandingBridge, address: String, reviewTimedOut: Bool) throws {
        try bridge.emit("lifecycle", state: "processing", ["action": "capture_closed"])
        try bridge.emit("state", state: "processing", LandingWire.state(""))
        try bridge.emit("state", state: "stopped", LandingWire.state(""))
        try bridge.emit("pipeline_finished", state: "stopped",
                        LandingWire.finished(address: address, reviewTimedOut: reviewTimedOut))
        try bridge.emit("lifecycle", state: "stopped", ["action": "stopped"])
    }

    private func makeLibrary(
        holding: Bool, rows: [ScarecrowMacRecordingRow] = LandingWire.catalogRows
    ) throws -> (ScarecrowMacRecordingsViewModel, GatedCatalog) {
        let gate = GatedCatalog(rows: rows, holding: holding)
        let library = ScarecrowMacRecordingsViewModel(
            recordingsDirectory: FileManager.default.temporaryDirectory.appendingPathComponent(
                "ScarecrowLanding.\(UUID().uuidString)", isDirectory: true))
        library.loadRowsOverride = { await gate.load() }
        addTeardownBlock { @MainActor in gate.release() }
        return (library, gate)
    }

    /// Waits for the library's in-flight refresh to apply its rows or error.
    private func settle(_ library: ScarecrowMacRecordingsViewModel) async {
        for _ in 0..<200 {
            await Task.yield()
            if !library.isRefreshing { return }
            try? await Task.sleep(for: .milliseconds(2))
        }
        XCTFail("The refresh never finished")
    }

    func mount() throws -> Mounted {
        let suite = "ScarecrowLanding.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defaults.set(true, forKey: "ScarecrowMacSidebarExpanded")
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(suite, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let bridge = LandingBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge, microphonePermission: CaptureFakePermission())
        model.connectionState = .connected
        let gate = GatedCatalog(rows: LandingWire.catalogRows)
        let recordings = ScarecrowMacRecordingsViewModel(recordingsDirectory: directory)
        recordings.loadRowsOverride = { await gate.load() }
        let nearby = ScarecrowMacNearbyViewModel(keychain: ScarecrowNearbyKeychain(
            service: suite, defaults: defaults, useVolatileStore: true), recordingsDirectory: directory)
        let root = ScarecrowMacContentView(model: model, recordingsDirectory: directory,
            componentClient: ScarecrowComponentClient { role, completion in
                completion(.success(.init(role: role, state: .unknown, observedAt: Date(), source: "synthetic landing")))
                return {}
            }, componentDraftStorage: defaults, nearbyModel: nearby, recordingsModel: recordings,
            initialDestination: .capture)
        let host = NSHostingView(rootView: AnyView(root.defaultAppStorage(defaults)))
        host.frame = NSRect(x: 0, y: 0, width: 1280, height: 800)
        host.appearance = NSAppearance(named: .darkAqua)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        addTeardownBlock { @MainActor in
            gate.release()
            window.contentView = nil
            window.close()
            model.disconnect()
            ScarecrowTestSuite.remove(defaults, suite: suite)
            try? FileManager.default.removeItem(at: directory)
        }
        return Mounted(bridge: bridge, model: model, recordings: recordings, gate: gate, host: host)
    }

    /// SwiftUI builds no accessibility tree here until an assistive client asks for one.
    func enableAccessibility() {
        let attribute = "AXEnhancedUserInterface" as NSString
        let set = NSSelectorFromString("accessibilitySetValue:forAttribute:")
        let get = NSSelectorFromString("accessibilityAttributeValue:")
        let prior = NSApp.perform(get, with: attribute)?.takeUnretainedValue() ?? NSNumber(value: false)
        _ = NSApp.perform(set, with: NSNumber(value: true), with: attribute)
        addTeardownBlock { @MainActor in _ = NSApp.perform(set, with: prior, with: attribute) }
    }

    /// SwiftUI needs AppKit run-loop turns, not just Task yields, to apply model changes.
    func drain(_ host: NSView) async {
        let deadline = Date().addingTimeInterval(0.25)
        repeat {
            turn(host)
            try? await Task.sleep(for: .milliseconds(5))
        } while Date() < deadline
        host.layoutSubtreeIfNeeded()
    }

    /// Polls a rendered condition within a bounded deadline; the landing chain spans several hops.
    func waitUntil(_ host: NSView, timeout: TimeInterval = 5,
                   _ condition: @escaping () -> Bool) async -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            turn(host)
            if condition() { return true }
            try? await Task.sleep(for: .milliseconds(10))
        }
        return condition()
    }

    func turn(_ host: NSView) {
        host.layoutSubtreeIfNeeded()
        host.window?.displayIfNeeded()
        _ = RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.005))
    }
}

/// The text the mounted root exposes to accessibility, in walk order.
@MainActor
struct LandingAccessibility {
    private var strings: [String] = []
    var identifiers: [String] = []
    var text: String { strings.joined(separator: "\n") }
    var diagnostic: String { "text=\(strings.suffix(40))" }

    init(_ root: NSView) {
        root.layoutSubtreeIfNeeded()
        var seen = Set<ObjectIdentifier>()
        // SwiftUI may ignore NSHostingView; the owned fixture window is its entry point.
        if let window = root.window { walk(window, depth: 0, seen: &seen) }
        walk(root, depth: 0, seen: &seen)
    }

    private mutating func walk(_ object: NSObject, depth: Int, seen: inout Set<ObjectIdentifier>) {
        guard depth < 40, seen.count < 4_000, seen.insert(ObjectIdentifier(object)).inserted else { return }
        if let identifier = Self.value(object, "accessibilityIdentifier") as? String {
            identifiers.append(identifier)
        }
        for key in ["accessibilityLabel", "accessibilityValue", "accessibilityTitle"] {
            let actual = Self.value(object, key)
            if let string = actual as? String { strings.append(string) }
            else if let string = actual as? NSAttributedString { strings.append(string.string) }
        }
        // Ignored containers can have no AX children while their mounted views own AX nodes.
        if let view = object as? NSView {
            for child in view.subviews { walk(child, depth: depth + 1, seen: &seen) }
            for child in NSAccessibility.unignoredChildren(from: view.subviews) as? [NSObject] ?? [] {
                walk(child, depth: depth + 1, seen: &seen)
            }
        }
        for key in ["accessibilityChildren", "accessibilityVisibleChildren", "accessibilityChildrenInNavigationOrder"] {
            for child in Self.value(object, key) as? [NSObject] ?? [] { walk(child, depth: depth + 1, seen: &seen) }
        }
        if let actual = NSAccessibility.unignoredDescendant(of: object) as? NSObject, actual !== object {
            walk(actual, depth: depth + 1, seen: &seen)
        }
    }

    private static func value(_ object: NSObject, _ name: String) -> AnyObject? {
        let selector = NSSelectorFromString(name)
        guard object.responds(to: selector) else { return nil }
        return object.perform(selector)?.takeUnretainedValue()
    }
}
