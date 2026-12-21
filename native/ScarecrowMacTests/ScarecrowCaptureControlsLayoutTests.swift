import AppKit
import Foundation
import SwiftUI
import XCTest
@_spi(Testing) import ScarecrowShared
@testable import ScarecrowMac

/// Never connects and never answers: the mounted layout is all these tests read.
@MainActor
private final class CaptureControlsLayoutBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String,
                      accepted: Bool, note: String?) async throws {}
}

/// The stacked Capture composition keeps Start beside the meters, never on a
/// row of its own, and every reachable composition stays inside the host.
@MainActor
final class ScarecrowCaptureControlsLayoutTests: XCTestCase {
    private struct Mounted {
        let model: ScarecrowLocalRecorderViewModel
        let host: NSView
    }

    func testStackedCaptureKeepsStartOnTheMetersRowAboveAnnotations() async throws {
        enableAccessibility()
        let mounted = try mount(windowWidth: 1280, summaryWidth: 420, collapsed: false)
        await drain(mounted.host)

        let ringElement = await element(["scarecrow.captureRing", "recording-rail"], in: mounted.host)
        let contextElement = await element(["annotation-context"], in: mounted.host)
        let micElement = await element(["meter-mic"], in: mounted.host)
        let systemElement = await element(["meter-system"], in: mounted.host)
        let ring = try XCTUnwrap(ringElement, "The Start ring must render")
        let context = try XCTUnwrap(contextElement, "The Context annotation must render")
        let mic = try XCTUnwrap(micElement, "The mic meter must render")
        let system = try XCTUnwrap(systemElement, "The system meter must render")
        let ringRect = try XCTUnwrap(frame(of: ring, in: mounted.host))
        let contextRect = try XCTUnwrap(frame(of: context, in: mounted.host))
        let micRect = try XCTUnwrap(frame(of: mic, in: mounted.host))
        let systemRect = try XCTUnwrap(frame(of: system, in: mounted.host))
        let metrics = micRect.union(systemRect)

        // The ring rides the meters row, which sits above the annotation row.
        if mounted.host.isFlipped {
            XCTAssertLessThan(ringRect.midY, contextRect.minY, "Ring \(ringRect) vs Context \(contextRect)")
        } else {
            XCTAssertGreaterThan(ringRect.midY, contextRect.maxY, "Ring \(ringRect) vs Context \(contextRect)")
        }
        // The ring sits to the right of the meters, so only the vertical band
        // is shared; a point-in-rect check on x would always fail.
        XCTAssertGreaterThanOrEqual(ringRect.midY, metrics.minY - 1,
            "The ring must share the meters' band: ring=\(ringRect) metrics=\(metrics)")
        XCTAssertLessThanOrEqual(ringRect.midY, metrics.maxY + 1,
            "The ring must share the meters' band: ring=\(ringRect) metrics=\(metrics)")
        XCTAssertGreaterThanOrEqual(ringRect.minX, mounted.host.bounds.minX)
        XCTAssertLessThanOrEqual(ringRect.maxX, mounted.host.bounds.maxX,
                                 "The ring must stay inside the capture surface")
    }

    func testPausedStackedCaptureKeepsTheRingFixedAndActionsBesideAnnotations() async throws {
        enableAccessibility()
        let mounted = try mount(windowWidth: 1280, summaryWidth: 420, collapsed: false)
        mounted.model.runtimeState = .recording
        await drain(mounted.host)

        let liveElement = await element(["scarecrow.captureRing"], in: mounted.host)
        let liveRing = try XCTUnwrap(liveElement, "The ring must render while recording")
        let liveRect = try XCTUnwrap(frame(of: liveRing, in: mounted.host))

        mounted.model.runtimeState = .paused
        XCTAssertTrue(mounted.model.canResume)
        await drain(mounted.host)

        let ringElement = await element(["scarecrow.captureRing"], in: mounted.host)
        let processElement = await element(["process"], in: mounted.host)
        let contextElement = await element(["annotation-context"], in: mounted.host)
        let ring = try XCTUnwrap(ringElement, "The ring must render while paused")
        let process = try XCTUnwrap(processElement, "Process must render while paused")
        let context = try XCTUnwrap(contextElement, "The Context annotation must render")
        let ringRect = try XCTUnwrap(frame(of: ring, in: mounted.host))
        let processRect = try XCTUnwrap(frame(of: process, in: mounted.host))
        let contextRect = try XCTUnwrap(frame(of: context, in: mounted.host))

        // The ring keeps its recording-state footprint when the actions appear.
        XCTAssertEqual(ringRect.midX, liveRect.midX, accuracy: 1,
            "The ring shifted when paused: \(liveRect) -> \(ringRect)")
        XCTAssertEqual(ringRect.midY, liveRect.midY, accuracy: 1,
            "The ring shifted when paused: \(liveRect) -> \(ringRect)")

        // Process sits in the annotation row below the ring, never above it.
        if mounted.host.isFlipped {
            XCTAssertGreaterThanOrEqual(processRect.minY, ringRect.minY - 1,
                "Process must sit below the ring's top: \(processRect) vs \(ringRect)")
            XCTAssertLessThanOrEqual(processRect.maxY, contextRect.maxY + 1,
                "Process must stay in the Context row band: \(processRect) vs \(contextRect)")
        } else {
            XCTAssertLessThanOrEqual(processRect.maxY, ringRect.maxY + 1,
                "Process must sit below the ring's top: \(processRect) vs \(ringRect)")
            XCTAssertGreaterThanOrEqual(processRect.minY, contextRect.minY - 1,
                "Process must stay in the Context row band: \(processRect) vs \(contextRect)")
        }
    }

    func testNarrowStackedCaptureKeepsTheRingFullyInsideTheHost() async throws {
        enableAccessibility()
        let mounted = try mount(windowWidth: 760, summaryWidth: 420, collapsed: true)
        await drain(mounted.host)

        let ringElement = await element(["scarecrow.captureRing", "recording-rail"], in: mounted.host)
        let ring = try XCTUnwrap(ringElement, "The Start ring must render")
        let ringRect = try XCTUnwrap(frame(of: ring, in: mounted.host))
        XCTAssertGreaterThanOrEqual(ringRect.minX, mounted.host.bounds.minX)
        XCTAssertLessThanOrEqual(ringRect.maxX, mounted.host.bounds.maxX)
        XCTAssertGreaterThanOrEqual(ringRect.minY, mounted.host.bounds.minY)
        XCTAssertLessThanOrEqual(ringRect.maxY, mounted.host.bounds.maxY)
    }

    /// CLEAR-MAC-6: the icon-only sidebar toggle keeps the shared 44-point hit area.
    func testSidebarToggleKeepsTheSharedMinimumHitTarget() async throws {
        enableAccessibility()
        let mounted = try mount(windowWidth: 1280, summaryWidth: 420, collapsed: true)
        await drain(mounted.host)

        let toggleElement = await element(["scarecrow.header.sidebarToggle"], in: mounted.host)
        let toggle = try XCTUnwrap(toggleElement, "The sidebar toggle must render")
        let rect = try XCTUnwrap(frame(of: toggle, in: mounted.host))
        let minimum = ScarecrowDesign.Metrics.minimumHitTarget
        XCTAssertGreaterThanOrEqual(rect.width, minimum - 0.5, "Sidebar toggle \(rect)")
        XCTAssertGreaterThanOrEqual(rect.height, minimum - 0.5, "Sidebar toggle \(rect)")
    }

    func testScreenshotAndWideWidthsUseFullLabelsWithoutMovingPausedRing() async throws {
        enableAccessibility()
        for width in [CGFloat(867), CGFloat(1150), CGFloat(1600)] {
            let mounted = try mount(windowWidth: width, summaryWidth: 320, collapsed: true)
            mounted.model.runtimeState = .recording
            await drain(mounted.host)
            let live = try await controlFrame("scarecrow.captureRing", in: mounted.host)
            for state in [ScarecrowBridgeRuntimeState.recording, .paused] {
                mounted.model.runtimeState = state
                await drain(mounted.host)
                let ring = try await controlFrame("scarecrow.captureRing", in: mounted.host)
                XCTAssertEqual(ring.midX, live.midX, accuracy: 1)
                XCTAssertEqual(ring.midY, live.midY, accuracy: 1)
                let participants = try await controlFrame("annotation-speakers", in: mounted.host)
                let context = try await controlFrame("annotation-context", in: mounted.host)
                XCTAssertEqual(participants.midY, context.midY, accuracy: 1)
                XCTAssertLessThanOrEqual(participants.maxX, mounted.host.bounds.maxX)
                XCTAssertFalse(accessibilityElements(mounted.host).contains {
                    axValue($0, "accessibilityIdentifier") as? String == "capture-actions.menu"
                }, "Full labels fit at \(width)pt in \(state)")
                if state == .paused {
                    let process = try await controlFrame("process", in: mounted.host)
                    XCTAssertEqual(process.midY, context.midY, accuracy: 1)
                    XCTAssertGreaterThanOrEqual(process.minX, participants.maxX)
                    XCTAssertLessThanOrEqual(process.maxX, mounted.host.bounds.maxX)
                }
            }
        }
    }

    func testNarrowSummaryWorkspaceUsesMenuAndKeepsPausedActionsInside() async throws {
        enableAccessibility()
        // 780 - 65 sidebar - 328 summary - 24 padding = 363pt for controls.
        let mounted = try mount(windowWidth: 780, summaryWidth: 320, collapsed: false)
        mounted.model.runtimeState = .recording
        await drain(mounted.host)
        let live = try await controlFrame("scarecrow.captureRing", in: mounted.host)
        for state in [ScarecrowBridgeRuntimeState.recording, .paused] {
            mounted.model.runtimeState = state
            await drain(mounted.host)
            let ring = try await controlFrame("scarecrow.captureRing", in: mounted.host)
            XCTAssertEqual(ring.midX, live.midX, accuracy: 1)
            XCTAssertEqual(ring.midY, live.midY, accuracy: 1)
            let menu = try await controlFrame("capture-actions.menu", in: mounted.host)
            let context = try await controlFrame("annotation-context", in: mounted.host)
            XCTAssertEqual(menu.midY, context.midY, accuracy: 1)
            XCTAssertFalse(accessibilityElements(mounted.host).contains {
                axValue($0, "accessibilityIdentifier") as? String == "annotation-speakers"
            })
            if state == .paused {
                let process = try await controlFrame("process", in: mounted.host)
                XCTAssertLessThanOrEqual(process.maxX, mounted.host.bounds.maxX)
                XCTAssertGreaterThanOrEqual(process.minX, context.minX)
                XCTAssertGreaterThan(abs(process.midY - context.midY), 1,
                                     "Terminal actions move below instead of overflowing")
            }
        }
    }

    func testExtraLargeMinimumWorkspaceUsesTheCompleteSecondaryMenu() async throws {
        enableAccessibility()
        let mounted = try mount(windowWidth: 760, summaryWidth: 320, collapsed: false,
                                textSize: .extraLarge)
        mounted.model.runtimeState = .recording
        await drain(mounted.host)
        let menu = try await controlFrame("capture-actions.menu", in: mounted.host)
        recordControlGeometry(in: mounted.host)
        // The native menu cell's AX ink bounds cannot establish its hit area.
        // Keep glyph containment here; the registered capture-follow UI journey
        // requires actual center +/-21pt clicks across the 44pt target.
        let menuGlyphWidth = ("…" as NSString).size(withAttributes: [
            .font: ScarecrowFont.system(.headline, design: .default, weight: .medium)
                .nsFont(scale: ScarecrowMacTextSize.extraLarge.scaleFactor),
        ]).width
        XCTAssertGreaterThanOrEqual(menu.width, ceil(menuGlyphWidth) - 1)
        // The native run exposes four primary labels at this actual proposal;
        // test their full text and containment instead of demanding they hide.
        for category in ScarecrowMacAnnotationCategory.allCases where category != .speakers {
            let rect = try await controlFrame("annotation-\(category.rawValue)", in: mounted.host)
            let titleWidth = (category.title as NSString).size(withAttributes: [
                .font: ScarecrowFont.system(.body, design: .default, weight: .semibold)
                    .nsFont(scale: ScarecrowMacTextSize.extraLarge.scaleFactor),
            ]).width
            // AX reports the visible icon/title union, not the 64pt VStack.
            // Keep the complete-title guarantee here; capture-follow probes
            // the narrow Task button at +/-31pt x and +/-21pt y separately.
            XCTAssertGreaterThanOrEqual(rect.width, ceil(titleWidth) - 1,
                                        "The complete \(category.title) title must fit")
            XCTAssertGreaterThanOrEqual(rect.height, ScarecrowDesign.Metrics.minimumHitTarget - 1)
            XCTAssertFalse(rect.intersects(menu), "The fitted label must not overlap its menu")
        }
    }

    func test720PointExpandedSummaryFitsAllMetricsAtDefaultAndExtraLarge() async throws {
        enableAccessibility()
        for textSize in [ScarecrowMacTextSize.defaultChoice, .extraLarge] {
            let mounted = try mount(windowWidth: 720, summaryWidth: 320, collapsed: false,
                                    textSize: textSize)
            mounted.model.sessionName = "Class"
            mounted.model.runtimeState = .recording
            await drain(mounted.host)
            let live = try await controlFrame("scarecrow.captureRing", in: mounted.host)
            for state in [ScarecrowBridgeRuntimeState.recording, .paused] {
                mounted.model.runtimeState = state
                await drain(mounted.host)
                let page = try await controlFrame(
                    ScarecrowDesign.Destination.capture.pageIdentifier, in: mounted.host)
                XCTAssertGreaterThanOrEqual(page.width, ScarecrowMacContentView.captureMinimumWidth)
                let summaryElement = await element(["scarecrow.liveSummary.panel"], in: mounted.host)
                let summary = try XCTUnwrap(summaryElement, "The summary must stay expanded")
                let summaryRect = try XCTUnwrap(frame(of: summary, in: mounted.host))
                XCTAssertGreaterThanOrEqual(summaryRect.width,
                                            ScarecrowMacContentView.liveSummaryMinimumWidth)
                let padded = page.insetBy(dx: 12, dy: 0)
                var frames: [String: CGRect] = [:]
                for id in ["meter-mic-level", "meter-mic-toggle", "meter-system-level", "meter-system-toggle",
                           "scarecrow.capture.name", "capture-elapsed", "word-count",
                           "scarecrow.captureRing"] {
                    let rect = try await controlFrame(id, in: mounted.host)
                    XCTAssertGreaterThanOrEqual(rect.minX, padded.minX - 1, "\(textSize) \(state) \(id)")
                    XCTAssertLessThanOrEqual(rect.maxX, padded.maxX + 1, "\(textSize) \(state) \(id)")
                    frames[id] = rect
                }
                let mic = try XCTUnwrap(frames["meter-mic-level"])
                let system = try XCTUnwrap(frames["meter-system-level"])
                let expectedGaugeWidth = ScarecrowMacLevelMeterBehavior.gaugeWidth
                    * ScarecrowMacLevelMeterBehavior.gaugeScale(textScale: textSize.scaleFactor)
                XCTAssertGreaterThanOrEqual(mic.width, expectedGaugeWidth - 1)
                XCTAssertGreaterThanOrEqual(system.width, expectedGaugeWidth - 1)
                for id in ["meter-mic", "meter-system"] {
                    let menu = try await controlFrame(id, in: mounted.host)
                    XCTAssertGreaterThanOrEqual(menu.width, expectedGaugeWidth - 1,
                                                "The gain menu must open from its whole label: \(id)")
                    XCTAssertGreaterThanOrEqual(menu.height, ScarecrowDesign.Metrics.minimumHitTarget - 1)
                }
                let elapsed = try XCTUnwrap(frames["capture-elapsed"])
                let words = try XCTUnwrap(frames["word-count"])
                let name = try XCTUnwrap(frames["scarecrow.capture.name"])
                let meters = mic.union(system)
                let status = elapsed.union(words).union(name)
                if mounted.host.isFlipped {
                    XCTAssertGreaterThanOrEqual(status.minY, meters.maxY)
                } else {
                    XCTAssertLessThanOrEqual(status.maxY, meters.minY)
                }
                let ring = try XCTUnwrap(frames["scarecrow.captureRing"])
                // AX includes the 2pt circle stroke centered on the 92pt content.
                // Keep outer-frame containment above and verify the content size.
                let content = ring.insetBy(dx: 1, dy: 1)
                XCTAssertEqual(content.width, 92, accuracy: 1)
                XCTAssertEqual(content.height, 92, accuracy: 1)
                XCTAssertEqual(ring.midX, live.midX, accuracy: 1)
                XCTAssertEqual(ring.midY, live.midY, accuracy: 1)
                XCTAssertFalse(ring.intersects(meters.union(status)))
            }
        }
    }

    /// Bounded synthetic-fixture evidence: AX labels and native view owners can
    /// have different frames, so do not infer a hit target from the first leaf.
    private func recordControlGeometry(in host: NSView) {
        let identifiers = Set(["capture-actions.menu", "scarecrow.captureRing", "meter-mic",
                               "meter-mic-level", "meter-system-level", "annotation-context",
                               "annotation-task", "annotation-notes", "annotation-name"])
        let elements = accessibilityElements(host)
        for object in elements {
            guard let id = axValue(object, "accessibilityIdentifier") as? String,
                  identifiers.contains(id) else { continue }
            let role = axValue(object, "accessibilityRole") as? String ?? "none"
            let rect = frame(of: object, in: host).map(String.init(describing:)) ?? "none"
            print("CAPTURE_CONTROL_GEOMETRY", "id=\(id)", "type=\(type(of: object))",
                  "role=\(role)", "frame=\(rect)")
            // Native Menu accessibility can belong to NSCell rather than
            // NSView. Its controlView owns the bounds missing from the AX leaf.
            let owner = (object as? NSCell)?.controlView ?? (object as? NSView)
            if id == "capture-actions.menu", let cell = object as? NSCell {
                XCTAssertNotNil(cell.controlView, "The native menu cell must expose its actual control")
            }
            if let cell = object as? NSCell, let owner, owner.window === host.window {
                let native = host.convert(owner.bounds, from: owner)
                if id == "capture-actions.menu" {
                    let minimum = ScarecrowDesign.Metrics.minimumHitTarget
                    XCTAssertGreaterThanOrEqual(native.width, minimum,
                                                "The actual native menu control must be at least 44pt wide")
                    XCTAssertGreaterThanOrEqual(native.height, minimum,
                                                "The actual native menu control must be at least 44pt tall")
                }
                print("CAPTURE_CONTROL_CELL_VIEW", "id=\(id)", "type=\(type(of: owner))",
                      "bounds=\(owner.bounds)", "frame=\(native)", "cellSize=\(cell.cellSize)",
                      "drawingRect=\(cell.drawingRect(forBounds: owner.bounds))")
                if id == "capture-actions.menu", let name = elements.first(where: {
                    axValue($0, "accessibilityIdentifier") as? String == "annotation-name"
                }), let nameRect = frame(of: name, in: host) {
                    // Compare a source-derived slot, never move the pointer to
                    // it without confirming the controlView's actual bounds.
                    let minimum = CGFloat(ScarecrowDesign.Metrics.minimumHitTarget)
                    let slot = CGRect(
                        x: nameRect.midX + max(64, nameRect.width) / 2 + CGFloat(ScarecrowDesign.Spacing.s),
                        y: nameRect.midY - minimum / 2, width: minimum, height: minimum)
                    print("CAPTURE_MENU_SLOT_GEOMETRY", "nameInk=\(nameRect)", "slot=\(slot)",
                          "nativeCenterDelta=\(CGPoint(x: native.midX - slot.midX, y: native.midY - slot.midY))")
                }
            }
            var ancestor = owner?.superview
            for depth in 0..<4 {
                guard let view = ancestor else { break }
                print("CAPTURE_CONTROL_OWNER", "id=\(id)", "depth=\(depth)",
                      "type=\(type(of: view))", "frame=\(host.convert(view.bounds, from: view))")
                ancestor = view.superview
            }
        }
    }

    private func controlFrame(_ identifier: String, in host: NSView) async throws -> CGRect {
        let match = await element([identifier], in: host)
        let control = try XCTUnwrap(match, "Missing \(identifier)")
        let rect = try XCTUnwrap(frame(of: control, in: host))
        XCTAssertFalse(rect.isEmpty, "Empty \(identifier)")
        XCTAssertGreaterThanOrEqual(rect.minX, host.bounds.minX - 1)
        XCTAssertLessThanOrEqual(rect.maxX, host.bounds.maxX + 1)
        let pageID = ScarecrowDesign.Destination.capture.pageIdentifier
        let pageElement = await element([pageID], in: host)
        let page = try XCTUnwrap(pageElement, "Capture surface must render")
        let surface = try XCTUnwrap(frame(of: page, in: host))
        XCTAssertGreaterThanOrEqual(rect.minX, surface.minX - 1)
        XCTAssertLessThanOrEqual(rect.maxX, surface.maxX + 1,
                                 "\(identifier) must not spill into the summary panel")
        return rect
    }

    // MARK: Harness

    private func mount(windowWidth: CGFloat, summaryWidth: Double, collapsed: Bool,
                       textSize: ScarecrowMacTextSize = .large) throws -> Mounted {
        let suite = "ScarecrowCaptureControlsLayout.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defaults.set(textSize.rawValue, forKey: ScarecrowMacTextSize.userDefaultsKey)
        defaults.set(64, forKey: "ScarecrowMacSidebarWidth")
        defaults.set(summaryWidth, forKey: "ScarecrowMacLiveSummaryWidth")
        defaults.set(collapsed, forKey: "ScarecrowMacLiveSummaryCollapsed")
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent(suite, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let bridge = CaptureControlsLayoutBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge, microphonePermission: CaptureFakePermission())
        model.connectionState = .connected
        let recordings = ScarecrowMacRecordingsViewModel(recordingsDirectory: directory)
        let nearby = ScarecrowMacNearbyViewModel(keychain: ScarecrowNearbyKeychain(
            service: suite, defaults: defaults, useVolatileStore: true), recordingsDirectory: directory)
        let root = ScarecrowMacContentView(model: model, recordingsDirectory: directory,
            componentClient: ScarecrowComponentClient { role, completion in
                completion(.success(.init(role: role, state: .unknown, observedAt: Date(),
                                          source: "synthetic capture controls")))
                return {}
            }, componentDraftStorage: defaults, nearbyModel: nearby, recordingsModel: recordings,
            initialDestination: .capture)
        let host = NSHostingView(rootView: AnyView(root.defaultAppStorage(defaults)))
        host.frame = NSRect(x: 0, y: 0, width: windowWidth, height: 800)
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
