import AppKit
import Foundation
import ObjectiveC
@_spi(Testing) import ScarecrowShared
import SwiftUI
import XCTest
@testable import ScarecrowMac

/// The mounted capture screen shows each start-blocked fix exactly once: in
/// the caption, the microphone banner or the recovery banner, never two.
@MainActor
final class ScarecrowVisibilityMountedTests: XCTestCase {
    func testMicrophoneBannerOffersSettingsThenHandsBackToTheCaption() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let mounted = try mount()
        mounted.model.microphonePermissionState = .denied
        mounted.model.setRecorderNotice(.microphoneDenied)
        mounted.model.showsMicrophoneDeniedNotice = true
        await ScarecrowHostingAccessibility.drain(mounted.host)

        XCTAssertNotNil(element("scarecrow.microphone-denied.open-settings", in: mounted.host))
        XCTAssertNil(element("scarecrow.capture.start-remedy", in: mounted.host),
                     "The banner already offers the fix; the caption must not repeat it")
        XCTAssertNil(element("scarecrow.recorder.action-error", in: mounted.host))

        let dismiss = try XCTUnwrap(element("scarecrow.microphone-denied.dismiss", in: mounted.host))
        XCTAssertTrue(try press(dismiss))
        await ScarecrowHostingAccessibility.drain(mounted.host)
        XCTAssertFalse(mounted.model.showsMicrophoneDeniedNotice)
        XCTAssertNil(element("scarecrow.microphone-denied", in: mounted.host))
        XCTAssertNotNil(element("scarecrow.capture.start-remedy", in: mounted.host),
                        "Dismissed, the caption still names the fix")
        XCTAssertTrue(ScarecrowHostingAccessibility.text(in: mounted.host).contains("Microphone access is off."))
    }

    func testALaterErrorKeepsItsOwnCapsuleBesideTheMicrophoneBanner() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let mounted = try mount()
        mounted.model.microphonePermissionState = .denied
        mounted.model.setRecorderNotice(.microphoneDenied)
        mounted.model.showsMicrophoneDeniedNotice = true
        await ScarecrowHostingAccessibility.drain(mounted.host)
        XCTAssertNil(element("scarecrow.recorder.action-error", in: mounted.host))

        let unrelated = "Recording folder is not writable."
        mounted.model.errorMessage = unrelated
        await ScarecrowHostingAccessibility.drain(mounted.host)
        let text = ScarecrowHostingAccessibility.text(in: mounted.host)
        XCTAssertNotNil(element("scarecrow.microphone-denied", in: mounted.host))
        XCTAssertTrue(text.contains(ScarecrowLocalRecorderViewModel.microphoneDeniedCopy),
                      "The banner keeps the microphone copy")
        XCTAssertNotNil(element("scarecrow.recorder.action-error", in: mounted.host),
                        "An unrelated error shows on its own, not under the microphone fix")
        let dismiss = try XCTUnwrap(element("scarecrow.microphone-denied.dismiss", in: mounted.host))
        XCTAssertTrue(try press(dismiss))
        await ScarecrowHostingAccessibility.drain(mounted.host)
        XCTAssertNil(element("scarecrow.microphone-denied", in: mounted.host))
        XCTAssertEqual(mounted.model.errorMessage, unrelated)
        XCTAssertNotNil(element("scarecrow.recorder.action-error", in: mounted.host))
    }

    func testDisconnectedCaptionOffersRetryAndDegradedLeavesItToTheRecoveryBanner() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let mounted = try mount()
        mounted.model.apply(connection: .disconnected)
        await ScarecrowHostingAccessibility.drain(mounted.host)
        XCTAssertNotNil(element("scarecrow.capture.start-remedy", in: mounted.host))
        XCTAssertTrue(ScarecrowHostingAccessibility.text(in: mounted.host).contains("Select Retry, then press Start."))

        mounted.model.apply(connection: .degraded(.init(
            phase: .heartbeat, errorKind: .heartbeatTimeout, elapsedMilliseconds: 4)))
        await ScarecrowHostingAccessibility.drain(mounted.host)
        XCTAssertNil(element("scarecrow.capture.start-remedy", in: mounted.host))
        XCTAssertNotNil(element("scarecrow.recorder.recovery", in: mounted.host))
        XCTAssertTrue(ScarecrowHostingAccessibility.text(in: mounted.host).contains("The recorder stopped responding."))
    }

    func testPendingStartReadsStartingOnTheRing() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let mounted = try mount()
        mounted.model.isStarting = true
        await ScarecrowHostingAccessibility.drain(mounted.host)
        let ring = try XCTUnwrap(element("scarecrow.captureRing", in: mounted.host))
        XCTAssertEqual(ScarecrowHostingAccessibility.value(ring, "accessibilityLabel") as? String, "Starting recording")
        XCTAssertNotNil(element("scarecrow.recorder.reconnecting", in: mounted.host),
                        "The status capsule shows the pending Start too")
        XCTAssertTrue(ScarecrowHostingAccessibility.text(in: mounted.host).contains("Starting…"),
                      "The capsule keeps its progress copy beside the motif")
    }

    func testSidebarKeepsDestinationsAccessibleInExpandedAndIconRailModes() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let mounted = try mount(expandedSidebar: true)
        await ScarecrowHostingAccessibility.drain(mounted.host)
        for destination in ScarecrowDesign.Destination.allCases {
            let button = try XCTUnwrap(element(destination.navigationIdentifier, in: mounted.host))
            XCTAssertEqual(ScarecrowHostingAccessibility.value(button, "accessibilityLabel") as? String,
                           destination.title)
        }

        let toggle = try XCTUnwrap(element("scarecrow.header.sidebarToggle", in: mounted.host))
        XCTAssertEqual(ScarecrowHostingAccessibility.value(toggle, "accessibilityLabel") as? String, "Collapse to icons")
        XCTAssertTrue(try press(toggle))
        await ScarecrowHostingAccessibility.drain(mounted.host)
        let railToggle = try XCTUnwrap(element("scarecrow.header.sidebarToggle", in: mounted.host))
        XCTAssertEqual(ScarecrowHostingAccessibility.value(railToggle, "accessibilityLabel") as? String,
                       "Show sidebar labels")
        for destination in ScarecrowDesign.Destination.allCases {
            let button = try XCTUnwrap(element(destination.navigationIdentifier, in: mounted.host))
            XCTAssertEqual(ScarecrowHostingAccessibility.value(button, "accessibilityLabel") as? String,
                           destination.title)
        }
    }

    // MARK: - Fixtures

    private struct Mounted {
        let model: ScarecrowLocalRecorderViewModel
        let host: NSView
    }

    private func mount(expandedSidebar: Bool = false) throws -> Mounted {
        let suite = "ScarecrowVisibilityMounted.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defaults.set(
            expandedSidebar ? ScarecrowMacContentView.sidebarWidth : ScarecrowMacContentView.sidebarRailWidth,
            forKey: "ScarecrowMacSidebarWidth")
        defaults.set(ScarecrowMacContentView.sidebarWidth, forKey: "ScarecrowMacSidebarLabeledWidth")
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(suite, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        model.runtimeState = .idle
        model.capabilities = []
        let recordings = ScarecrowMacRecordingsViewModel(recordingsDirectory: directory)
        let nearby = ScarecrowMacNearbyViewModel(
            keychain: ScarecrowNearbyKeychain(service: suite, defaults: defaults, useVolatileStore: true),
            recordingsDirectory: directory)
        let root = ScarecrowMacContentView(
            model: model, recordingsDirectory: directory,
            componentClient: ScarecrowComponentClient { role, completion in
                completion(.success(.init(role: role, state: .unknown, observedAt: Date(), source: "synthetic visibility")))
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
            model.disconnect()
            for index in bridge.calls.indices where !bridge.completedCalls.contains(index) {
                bridge.finish(index, error: ScarecrowBridgeClientError.commandFailed("synthetic visibility cleanup"))
            }
            window.contentView = nil
            window.close()
            ScarecrowTestSuite.remove(defaults, suite: suite)
            try? FileManager.default.removeItem(at: directory)
        }
        return .init(model: model, host: host)
    }

    private func element(_ id: String, in host: NSView) -> NSObject? {
        ScarecrowHostingAccessibility.elements(in: host).first {
            ScarecrowHostingAccessibility.value($0, "accessibilityIdentifier") as? String == id
        }
    }

    private func press(_ object: NSObject) throws -> Bool {
        let selector = NSSelectorFromString("accessibilityPerformPress")
        guard object.responds(to: selector), let kind = object_getClass(object),
              let method = class_getInstanceMethod(kind, selector) else {
            XCTFail("Control must expose accessibility press"); return false
        }
        typealias Press = @convention(c) (AnyObject, Selector) -> Bool
        return unsafeBitCast(method_getImplementation(method), to: Press.self)(object, selector)
    }
}
