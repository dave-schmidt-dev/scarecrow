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

    // MARK: Harness

    private func mount(windowWidth: CGFloat, summaryWidth: Double, collapsed: Bool) throws -> Mounted {
        let suite = "ScarecrowCaptureControlsLayout.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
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
