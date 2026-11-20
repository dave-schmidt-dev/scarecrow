import AppKit
import Foundation
import SwiftUI
import XCTest
@_spi(Testing) import ScarecrowShared
@testable import ScarecrowMac

/// Never connects and never answers: the mounted layout is all these tests read.
@MainActor
private final class ProcessStepsPanelBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String,
                      accepted: Bool, note: String?) async throws {}
}

/// Inline processing status reserves its own space, retires completed runs,
/// and keeps failed runs dismissible.
@MainActor
final class ScarecrowProcessStepsPanelTests: XCTestCase {
    private struct Mounted {
        let model: ScarecrowLocalRecorderViewModel
        let host: NSView
    }

    func testProcessingStatusReservesSpaceAboveTheTranscript() async throws {
        enableAccessibility()
        let mounted = try mount()
        await drain(mounted.host)

        mounted.model.runtimeState = .processing
        mounted.model.processingSteps = [Self.step(.diarize, .running, elapsed: 4.0)]
        await drain(mounted.host)

        let visible = await element(["scarecrow.processing.panel"], in: mounted.host)
        XCTAssertNotNil(visible, "The step list is visible in the floating panel")
        let withSteps = try await regionFrame(in: mounted.host)
        try retainRender(mounted.host)

        mounted.model.processingSteps = []
        mounted.model.processingProgress = nil
        await drain(mounted.host)

        let hidden = await element(["scarecrow.processing.panel"], in: mounted.host)
        XCTAssertNil(hidden, "No steps and no caption means no panel")
        let withoutSteps = try await regionFrame(in: mounted.host)
        XCTAssertNotEqual(withSteps, withoutSteps,
                          "Inline progress reserves space instead of covering the transcript")
    }

    func testPanelShowsCompressionRunningThenDoneAfterPublish() async throws {
        enableAccessibility()
        let order: [ScarecrowProcessingStep.Step] = [
            .admission, .diarize, .speakerReview, .generate, .review, .publish, .compress,
        ]
        let states: [ScarecrowProcessingStep.State] = [.running, .done]
        for state in states {
            let steps = order.map { Self.step($0, $0 == .compress ? state : .done, elapsed: 8) }
            let panel = ScarecrowProcessStepsPanel(
                steps: steps, progress: nil, reduceMotion: true, showsCloseButton: true, onClose: {})
            let host = NSHostingView(rootView: panel)
            host.frame = NSRect(x: 0, y: 0, width: 480, height: 400)
            let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless],
                                  backing: .buffered, defer: false)
            window.isReleasedWhenClosed = false
            window.contentView = host
            defer { window.close() }
            await drain(host)
            let found = await element(["scarecrow.processing.step.compress"], in: host)
            let row = try XCTUnwrap(found)
            let status = state == .running ? "in progress" : "done"
            XCTAssertEqual(axValue(row, "accessibilityLabel") as? String,
                           "Compress audio, step 7 of 7, \(status), 8 s")
            try retainRender(host, environment: "SCARECROW_PROCESS_RENDER_DIR",
                             filename: "compress-\(state.rawValue).png")
        }
    }

    func testThePanelHidesWhenSummaryReviewIsDisplayed() async throws {
        enableAccessibility()
        let mounted = try mount()
        await drain(mounted.host)

        mounted.model.runtimeState = .processing
        mounted.model.processingSteps = [
            Self.step(.admission, .running),
            Self.step(.diarize, .pending),
            Self.step(.speakerReview, .pending),
            Self.step(.generate, .done, elapsed: 12),
            Self.step(.review, .waiting, elapsed: 15),
            Self.step(.publish, .pending),
            Self.step(.compress, .pending),
        ]
        mounted.model.pendingDecision = .init(
            id: "synthetic-summary-review", kind: "summary", prompt: "Review the synthetic summary",
            options: ["accept", "edit"], summary: "## Synthetic summary", tasks: [])
        await drain(mounted.host)

        var identifiers = accessibilityElements(mounted.host).compactMap {
            axValue($0, "accessibilityIdentifier") as? String
        }
        XCTAssertTrue(identifiers.contains("scarecrow.summary-review"),
                      "The interactive summary review must be rendered")
        XCTAssertTrue(identifiers.contains("scarecrow.review.accept"),
                      "The review action remains reachable")
        XCTAssertFalse(identifiers.contains("scarecrow.processing.panel"),
                       "The floating panel must not cover an interactive review")
        XCTAssertEqual(mounted.model.processingSteps.count, 7,
                       "Hiding the panel preserves the actual step outcomes")

        mounted.model.pendingDecision = nil
        mounted.model.reviewTimedOut = true
        mounted.model.reviewTimedOutSummary = "## Synthetic summary"
        mounted.model.processingSteps = [Self.step(.generate, .failed, elapsed: 12, error: "RuntimeError")]
        await drain(mounted.host)

        identifiers = accessibilityElements(mounted.host).compactMap {
            axValue($0, "accessibilityIdentifier") as? String
        }
        XCTAssertFalse(identifiers.contains("scarecrow.processing.panel"),
                       "A timed-out review replaces the overlay while processing")

        mounted.model.runtimeState = .stopped
        await drain(mounted.host)
        identifiers = accessibilityElements(mounted.host).compactMap {
            axValue($0, "accessibilityIdentifier") as? String
        }
        XCTAssertTrue(identifiers.contains("scarecrow.processing.panel"),
                      "A failed terminal step remains visible after review timeout")
    }

    func testNewProcessingRunClearsPriorReviewTimeoutWithoutRecordingTransition() async throws {
        enableAccessibility()
        let mounted = try mount()
        await drain(mounted.host)

        mounted.model.applyRuntimeState(.processing)
        mounted.model.processingSteps = [Self.step(.diarize, .running, elapsed: 4)]
        await drain(mounted.host)
        let firstRun = await element(["scarecrow.processing.panel"], in: mounted.host)
        XCTAssertNotNil(firstRun, "The first processing run shows its panel")

        mounted.model.reviewTimedOut = true
        mounted.model.reviewTimedOutSummary = "## Synthetic timed-out summary"
        mounted.model.applyRuntimeState(.processing)
        XCTAssertTrue(mounted.model.reviewTimedOut,
                      "A repeated processing state keeps this run's timeout")
        XCTAssertEqual(mounted.model.reviewTimedOutSummary, "## Synthetic timed-out summary")

        mounted.model.applyRuntimeState(.stopped)
        await drain(mounted.host)
        XCTAssertTrue(mounted.model.reviewTimedOut,
                      "The expired review remains available after its run ends")
        XCTAssertEqual(mounted.model.reviewTimedOutSummary, "## Synthetic timed-out summary")
        let reviewSurface = await element(["scarecrow.processing.panel"], in: mounted.host)
        XCTAssertNil(reviewSurface, "The timed-out review keeps its full reading surface")

        // Recovery/reprocessing may enter Processing directly, without a new Recording state.
        mounted.model.applyRuntimeState(.processing)
        mounted.model.processingSteps = [Self.step(.compress, .running, elapsed: 1)]
        await drain(mounted.host)

        XCTAssertFalse(mounted.model.reviewTimedOut)
        XCTAssertNil(mounted.model.reviewTimedOutSummary)
        let nextRun = await element(["scarecrow.processing.panel"], in: mounted.host)
        XCTAssertNotNil(nextRun, "A fresh processing run shows its panel after the old timeout")
    }

    func testAFinishedRunLeavesNoPanelWhenEveryStepSucceeded() async throws {
        enableAccessibility()
        let mounted = try mount()
        await drain(mounted.host)

        mounted.model.runtimeState = .processing
        mounted.model.processingSteps = [
            Self.step(.admission, .done, elapsed: 0.4),
            Self.step(.compress, .skipped),
        ]
        await drain(mounted.host)
        let processing = await element(["scarecrow.processing.panel"], in: mounted.host)
        XCTAssertNotNil(processing, "The panel is visible while the run processes")

        mounted.model.runtimeState = .stopped
        await drain(mounted.host)

        let retired = await element(["scarecrow.processing.panel"], in: mounted.host)
        XCTAssertNil(retired, "Completed and skipped steps must retire with the run")
        XCTAssertEqual(mounted.model.processingSteps.count, 2,
                       "Stored outcomes are preserved, not cleared")
    }

    func testAFailedStepKeepsThePanelUntilItsCloseButtonHidesIt() async throws {
        enableAccessibility()
        let mounted = try mount()
        await drain(mounted.host)

        mounted.model.runtimeState = .processing
        mounted.model.processingSteps = [
            Self.step(.admission, .done, elapsed: 0.4),
            Self.step(.generate, .failed, elapsed: 12.0, error: "RuntimeError during generate"),
        ]
        await drain(mounted.host)
        let processing = await element(["scarecrow.processing.panel"], in: mounted.host)
        XCTAssertNotNil(processing)

        mounted.model.runtimeState = .stopped
        await drain(mounted.host)
        let retained = await element(["scarecrow.processing.panel"], in: mounted.host)
        XCTAssertNotNil(retained, "A failed step keeps the panel after the run ends")

        try await press("scarecrow.processing.panel.close", in: mounted.host)
        await drain(mounted.host)

        let dismissed = await element(["scarecrow.processing.panel"], in: mounted.host)
        XCTAssertNil(dismissed, "The close button hides the panel until the next run")
        XCTAssertEqual(mounted.model.processingSteps.count, 2,
                       "Hiding the panel never clears the stored outcomes")

        // The next run clears the dismissal.
        mounted.model.runtimeState = .recording
        mounted.model.processingSteps = []
        await drain(mounted.host)
        mounted.model.runtimeState = .processing
        mounted.model.processingSteps = [Self.step(.diarize, .running, elapsed: 2.0)]
        await drain(mounted.host)
        let nextRun = await element(["scarecrow.processing.panel"], in: mounted.host)
        XCTAssertNotNil(nextRun, "The next run shows the panel again")
    }

    /// The runtime stays Processing after a failed run, so Open in Recordings
    /// keys off the failed finish, not the state.
    func testAFailedRunStillProcessingOffersOpenInRecordings() async throws {
        enableAccessibility()
        let mounted = try mount()
        mounted.model.runtimeState = .processing
        mounted.model.processingSteps = [
            Self.step(.admission, .done, elapsed: 0.4),
            Self.step(.generate, .failed, elapsed: 12.0, error: "RuntimeError during generate"),
        ]
        await drain(mounted.host)
        let panel = await element(["scarecrow.processing.panel"], in: mounted.host)
        XCTAssertNotNil(panel)
        let early = await element(["scarecrow.processing.open-recording"], in: mounted.host, timeout: 0.5)
        XCTAssertNil(early, "No action before the run reports its finish")

        let frame = try JSONSerialization.data(withJSONObject: [
            "type": "event", "event": "pipeline_finished", "state": "processing",
            "payload": ["success": false, "discarded": false, "recording_address": "2026-10-18_meeting"],
        ])
        mounted.model.apply(event: try XCTUnwrap(ScarecrowBridgeFrameParser.parse(frame)))
        await drain(mounted.host)
        XCTAssertEqual(mounted.model.runtimeState, .processing)
        let open = await element(["scarecrow.processing.open-recording"], in: mounted.host)
        XCTAssertNotNil(open, "A failed finish offers Open in Recordings while still Processing")
        let close = await element(["scarecrow.processing.panel.close"], in: mounted.host)
        XCTAssertNotNil(close)
    }

    // MARK: Harness

    func testStepsAreOpenWhileWorkRunsAndCollapseForADecision() async throws {
        enableAccessibility()
        let mounted = try mount()
        mounted.model.runtimeState = .processing
        mounted.model.processingSteps = [Self.step(.diarize, .running, elapsed: 3)]
        await drain(mounted.host)
        let open = await element(["scarecrow.processing.details"], in: mounted.host)
        XCTAssertNotNil(open, "Running work shows the step list without a click")

        mounted.model.processingSteps = [Self.step(.speakerReview, .waiting, elapsed: 1)]
        mounted.model.pendingDecision = .init(id: "synthetic-speaker", kind: "speaker",
            prompt: "Name the synthetic speaker", options: ["skip"])
        await drain(mounted.host)
        let collapsed = await element(["scarecrow.processing.details"], in: mounted.host, timeout: 0.5)
        XCTAssertNil(collapsed, "A pending decision collapses the steps so review stays clear")

        mounted.model.pendingDecision = nil
        await drain(mounted.host)
        let reopened = await element(["scarecrow.processing.details"], in: mounted.host)
        XCTAssertNotNil(reopened, "Answering the decision reopens the steps")
    }

    func testCollapsedHeaderKeepsActivityAfterSpeakerAnswerThroughNextStage() async throws {
        enableAccessibility()
        let mounted = try mount()
        mounted.model.runtimeState = .processing
        mounted.model.processingSteps = [Self.step(.speakerReview, .waiting, elapsed: 8)]
        mounted.model.pendingDecision = .init(id: "synthetic-speaker", kind: "speaker",
            prompt: "Name the synthetic speaker", options: ["skip"])
        await drain(mounted.host)
        let waiting = await element(["scarecrow.processing.activity"], in: mounted.host, timeout: 0.5)
        XCTAssertNil(waiting, "Waiting for an answer must not imply background work")

        // The acknowledgement clears the card before the next stage/heartbeat arrives.
        mounted.model.pendingDecision = nil
        await drain(mounted.host)
        let resumed = await element(["scarecrow.processing.activity"], in: mounted.host)
        XCTAssertNotNil(resumed, "The collapsed row must show activity immediately after the answer")
        mounted.model.processingSteps = [Self.step(.speakerReview, .done, elapsed: 9)]
        await drain(mounted.host)
        let betweenStages = await element(["scarecrow.processing.activity"], in: mounted.host)
        XCTAssertNotNil(betweenStages, "Activity must survive the gap between stages")

        for elapsed in [0.0, 5.0, 15.0] {
            mounted.model.processingSteps = [Self.step(.generate, .running, elapsed: elapsed)]
            await drain(mounted.host)
            let running = await element(["scarecrow.processing.activity"], in: mounted.host)
            let timer = await element(["scarecrow.processing.elapsed"], in: mounted.host)
            XCTAssertNotNil(running)
            XCTAssertNotNil(timer, "The runtime heartbeat remains visible without expanding details")
        }
        try retainRender(mounted.host)
        mounted.model.runtimeState = .stopped
        mounted.model.processingSteps = [Self.step(.generate, .done, elapsed: 15)]
        await drain(mounted.host)
        let finished = await element(["scarecrow.processing.activity"], in: mounted.host, timeout: 0.5)
        XCTAssertNil(finished, "Finished processing must not retain an activity indicator")
    }

    private static func step(
        _ step: ScarecrowProcessingStep.Step,
        _ state: ScarecrowProcessingStep.State,
        elapsed: Double = 0,
        error: String? = nil
    ) -> ScarecrowProcessingStep {
        let index = (ScarecrowProcessingStep.Step.allCases.firstIndex(of: step) ?? 0) + 1
        return ScarecrowProcessingStep(
            step: step, state: state, index: index, total: 7,
            detail: "", elapsed: elapsed, error: error)
    }

    /// Retains only this synthetic fixture when explicitly requested.
    private func retainRender(_ host: NSView, environment: String = "SCARECROW_PROCESS_PANEL_RENDER_DIR",
                              filename: String = "r5-process-panel.png") throws {
        guard let path = ProcessInfo.processInfo.environment[environment] else { return }
        XCTAssertTrue((path as NSString).isAbsolutePath)
        guard (path as NSString).isAbsolutePath else { return }
        let directory = URL(fileURLWithPath: path, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let bitmap = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
        host.effectiveAppearance.performAsCurrentDrawingAppearance { host.cacheDisplay(in: host.bounds, to: bitmap) }
        try XCTUnwrap(bitmap.representation(using: .png, properties: [:])).write(
            to: directory.appendingPathComponent(filename), options: .atomic)
    }

    private func mount() throws -> Mounted {
        let suite = "ScarecrowProcessStepsPanel.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent(suite, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let bridge = ProcessStepsPanelBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge, microphonePermission: CaptureFakePermission())
        model.connectionState = .connected
        let recordings = ScarecrowMacRecordingsViewModel(recordingsDirectory: directory)
        let nearby = ScarecrowMacNearbyViewModel(keychain: ScarecrowNearbyKeychain(
            service: suite, defaults: defaults, useVolatileStore: true), recordingsDirectory: directory)
        let root = ScarecrowMacContentView(model: model, recordingsDirectory: directory,
            componentClient: ScarecrowComponentClient { role, completion in
                completion(.success(.init(role: role, state: .unknown, observedAt: Date(),
                                          source: "synthetic process panel")))
                return {}
            }, componentDraftStorage: defaults, nearbyModel: nearby, recordingsModel: recordings,
            initialDestination: .capture)
        let host = NSHostingView(rootView: AnyView(root.defaultAppStorage(defaults)))
        host.frame = NSRect(x: 0, y: 0, width: 1280, height: 800)
        host.appearance = NSAppearance(named: .darkAqua)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless],
                              backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        addTeardownBlock { @MainActor in
            window.contentView = nil
            window.close()
            model.disconnect()
            ScarecrowTestSuite.remove(defaults, suite: suite)
            try? FileManager.default.removeItem(at: directory)
        }
        return Mounted(model: model, host: host)
    }

    /// Transcript bounds are compared with the separate inline progress region.
    func testSpeakerPlaybackControlsStayClearOfProcessingStatus() async throws {
        enableAccessibility()
        let mounted = try mount()
        mounted.model.runtimeState = .processing
        mounted.model.processingSteps = [Self.step(.speakerReview, .waiting)]
        mounted.model.pendingDecision = .init(id: "speaker-playback", kind: "speaker",
            prompt: "Name the synthetic speaker", options: ["skip"],
            speakerEvidence: .init(talkSeconds: 21, source: "sys",
                samples: ["We can confirm the delivery on Thursday.", "Please send the revised schedule."],
                sampleAudio: [.init(isExactQuote: true, ranges: []), .init(isExactQuote: true, ranges: [])],
                recordingID: "synthetic"))
        for width in [1280, 900] {
            mounted.host.frame.size = NSSize(width: width, height: 800)
            await drain(mounted.host)
            let panelElement = await element(["scarecrow.processing.panel"], in: mounted.host)
            let panel = try XCTUnwrap(panelElement)
            let panelFrame = try XCTUnwrap(frame(of: panel, in: mounted.host))
            for identifier in ["scarecrow.speaker.evidence.play.0", "scarecrow.speaker.evidence.play.1", "scarecrow.speaker.accept"] {
                let controlElement = await element([identifier], in: mounted.host)
                let control = try XCTUnwrap(controlElement)
                let controlFrame = try XCTUnwrap(frame(of: control, in: mounted.host))
                XCTAssertFalse(panelFrame.intersects(controlFrame), identifier)
                XCTAssertTrue(mounted.host.bounds.contains(controlFrame), identifier)
            }
            try retainRender(mounted.host)
        }
    }

    private func regionFrame(in host: NSView) async throws -> CGRect {
        let found = await element(
            ["live-transcript", "scarecrow.mac.liveTranscript.emptyState"], in: host)
        let region = try XCTUnwrap(found, "The transcript region must render")
        return try XCTUnwrap(frame(of: region, in: host))
    }

    /// SwiftUI builds no accessibility tree in this process until an assistive
    /// client asks for one; make the same request and restore the prior value.
    private func enableAccessibility() {
        let attribute = "AXEnhancedUserInterface" as NSString
        let set = NSSelectorFromString("accessibilitySetValue:forAttribute:")
        let get = NSSelectorFromString("accessibilityAttributeValue:")
        let prior = NSApp.perform(get, with: attribute)?.takeUnretainedValue() ?? NSNumber(value: false)
        _ = NSApp.perform(set, with: NSNumber(value: true), with: attribute)
        addTeardownBlock { @MainActor in _ = NSApp.perform(set, with: prior, with: attribute) }
    }

    private func element(_ identifiers: [String], in host: NSView,
                         timeout: TimeInterval = 15) async -> NSObject? {
        let deadline = Date().addingTimeInterval(timeout)
        repeat {
            turn(host)
            let elements = accessibilityElements(host)
            for identifier in identifiers {
                if let found = elements.first(where: {
                    axValue($0, "accessibilityIdentifier") as? String == identifier
                }) { return found }
            }
            try? await Task.sleep(for: .milliseconds(20))
        } while Date() < deadline
        return nil
    }

    /// Performs the element's native press; a missing action fails, it never skips.
    private func press(_ identifier: String, in host: NSView) async throws {
        let found = await element([identifier], in: host)
        let element = try XCTUnwrap(found, identifier)
        let selector = NSSelectorFromString("accessibilityPerformPress")
        XCTAssertTrue(element.responds(to: selector), "\(identifier) exposes no native press")
        typealias Press = @convention(c) (AnyObject, Selector) -> Bool
        XCTAssertTrue(
            unsafeBitCast(element.method(for: selector), to: Press.self)(element, selector),
            identifier)
    }

    /// Screen-space frames convert back through the fixture window to the host.
    private func frame(of object: NSObject, in host: NSView) -> CGRect? {
        if let view = object as? NSView, view.window === host.window {
            return host.convert(view.bounds, from: view)
        }
        guard let window = host.window,
              let element = object as? any NSAccessibilityElementProtocol else { return nil }
        let screen = element.accessibilityFrame()
        guard !screen.isEmpty else { return nil }
        return host.convert(window.convertFromScreen(screen), from: nil)
    }

    /// Every object the mounted tree exposes to accessibility, in walk order.
    private func accessibilityElements(_ root: NSView) -> [NSObject] {
        var seen = Set<ObjectIdentifier>()
        var elements: [NSObject] = []
        if let window = root.window { walk(window, depth: 0, seen: &seen, into: &elements) }
        walk(root, depth: 0, seen: &seen, into: &elements)
        return elements
    }

    private func walk(_ object: NSObject, depth: Int, seen: inout Set<ObjectIdentifier>,
                      into elements: inout [NSObject]) {
        guard depth < 40, elements.count < 4_000,
              seen.insert(ObjectIdentifier(object)).inserted else { return }
        elements.append(object)
        if let view = object as? NSView {
            for child in view.subviews { walk(child, depth: depth + 1, seen: &seen, into: &elements) }
            for child in NSAccessibility.unignoredChildren(from: view.subviews) as? [NSObject] ?? [] {
                walk(child, depth: depth + 1, seen: &seen, into: &elements)
            }
        }
        for key in ["accessibilityChildren", "accessibilityVisibleChildren",
                    "accessibilityChildrenInNavigationOrder"] {
            for child in axValue(object, key) as? [NSObject] ?? [] {
                walk(child, depth: depth + 1, seen: &seen, into: &elements)
            }
        }
        if let actual = NSAccessibility.unignoredDescendant(of: object) as? NSObject, actual !== object {
            walk(actual, depth: depth + 1, seen: &seen, into: &elements)
        }
    }

    private func axValue(_ object: NSObject, _ name: String) -> AnyObject? {
        let selector = NSSelectorFromString(name)
        guard object.responds(to: selector) else { return nil }
        return object.perform(selector)?.takeUnretainedValue()
    }

    /// SwiftUI needs AppKit run-loop turns, not just Task yields, to apply layout.
    private func drain(_ host: NSView) async {
        let deadline = Date().addingTimeInterval(0.25)
        repeat {
            turn(host)
            try? await Task.sleep(for: .milliseconds(5))
        } while Date() < deadline
        host.layoutSubtreeIfNeeded()
    }

    private func turn(_ host: NSView) {
        host.layoutSubtreeIfNeeded()
        host.window?.displayIfNeeded()
        _ = RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.005))
    }
}
