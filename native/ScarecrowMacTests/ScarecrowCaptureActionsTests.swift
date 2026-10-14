import AppKit
import Foundation
import SwiftUI
import XCTest
@_spi(Testing) import ScarecrowShared
@testable import ScarecrowMac

/// A mounted Capture strip keeps Participants in the secondary menu in both
/// staging and live recording states, while opening the canonical editor.
@MainActor
final class ScarecrowCaptureActionsTests: XCTestCase {
    func testParticipantsIsOnlyInCaptureActionsBeforeRecording() async throws {
        try await assertParticipantsReachable(in: .idle)
    }

    func testParticipantsIsOnlyInCaptureActionsDuringRecording() async throws {
        try await assertParticipantsReachable(in: .recording)
    }

    func testContextPopoverIsObservableInMountedRecordingFixture() async throws {
        enableAccessibility()

        let mounted = try mount(state: .recording)
        await drain(mounted.host)
        try await assertOrderedFixtureReady(in: mounted.host)
        let contextStateBeforePress = recorderState(mounted.model)
        XCTAssertEqual(mounted.model.runtimeState, .recording,
                       "Context fixture runtime before press: \(contextStateBeforePress)")
        XCTAssertTrue(mounted.model.canAnnotate,
                      "Context fixture must be editable before press: \(contextStateBeforePress)")
        XCTAssertTrue(mounted.model.canEditParticipants,
                      "Context fixture roster must be editable before press: \(contextStateBeforePress)")
        XCTAssertTrue(mounted.root.canEditAnnotation(.context),
                      "The existing Context route must be enabled before press: \(contextStateBeforePress)")
        let context = await element("annotation-context", in: mounted.host)
        let button = try XCTUnwrap(context, "The primary Context button must be accessible")
        let didPressContext = try performAccessibilityPress(on: button)
        XCTAssertTrue(didPressContext,
                      "The mounted recording fixture must press the primary Context button")

        let editor = await element("scarecrow.annotation-pane", in: mounted.host, timeout: 3)
        let contextStateAfterPress = recorderState(mounted.model)
        XCTAssertEqual(mounted.model.runtimeState, .recording,
                       "Context fixture runtime after press: \(contextStateAfterPress)")
        XCTAssertTrue(mounted.model.canAnnotate,
                      "Context fixture must remain editable after press: \(contextStateAfterPress)")
        XCTAssertTrue(mounted.root.canEditAnnotation(.context),
                      "The existing Context route must remain enabled after press: \(contextStateAfterPress)")
        if let reason = popoverFixtureLimitation(
            contextPopover: editor,
            contextPressSucceeded: didPressContext,
            in: mounted.host,
            action: "Context AXPress") {
            throw XCTSkip(reason)
        }
        XCTAssertNotNil(editor,
                        "The mounted recording fixture must expose the existing Context popover. " +
                            "Before: \(contextStateBeforePress). After: \(contextStateAfterPress)")
    }

    private func assertParticipantsReachable(
        in state: ScarecrowBridgeRuntimeState
    ) async throws {
        enableAccessibility()

        let mounted = try mount(state: state)
        await drain(mounted.host)
        try await assertOrderedFixtureReady(in: mounted.host)
        let menuStateBeforePress = recorderState(mounted.model)
        XCTAssertEqual(mounted.model.runtimeState, state,
                       "Participants fixture runtime before menu press: \(menuStateBeforePress)")
        XCTAssertTrue(mounted.model.canEditParticipants,
                      "Participants must be editable before menu press: \(menuStateBeforePress)")
        XCTAssertTrue(mounted.root.canEditAnnotation(.speakers),
                      "The existing Participants route must be enabled before menu press: \(menuStateBeforePress)")

        let initial = accessibilityElements(mounted.host)
        let identifiers = initial.compactMap { axValue($0, "accessibilityIdentifier") as? String }
        XCTAssertFalse(identifiers.contains("annotation-speakers"),
                       "Participants must not remain a primary strip button in \(state)")
        for category in ["context", "task", "notes", "name"] {
            XCTAssertTrue(identifiers.contains("annotation-\(category)"),
                          "The primary \(category) annotation remains available in \(state)")
        }

        try await selectParticipantsThroughNativeMenu(in: mounted.host)
        await drain(mounted.host)
        let menuStateAfterPress = recorderState(mounted.model)
        XCTAssertEqual(mounted.model.runtimeState, state,
                       "Participants fixture runtime after menu press: \(menuStateAfterPress)")
        XCTAssertTrue(mounted.model.canEditParticipants,
                      "Participants must remain editable after menu press: \(menuStateAfterPress)")
        XCTAssertTrue(mounted.root.canEditAnnotation(.speakers),
                      "The existing Participants route must remain enabled after menu press: \(menuStateAfterPress)")
        let editor = await element("scarecrow.annotation-pane", in: mounted.host)
        if editor == nil, state == .recording {
            let context = await element("annotation-context", in: mounted.host)
            let button = try XCTUnwrap(context, "The primary Context button must remain accessible")
            let contextStateBeforePress = recorderState(mounted.model)
            let didPressContext = try performAccessibilityPress(on: button)
            XCTAssertTrue(didPressContext,
                          "The recording fixture must press Context to calibrate popover visibility: " +
                              contextStateBeforePress)
            let contextEditor = await element("scarecrow.annotation-pane", in: mounted.host, timeout: 3)
            let contextStateAfterPress = recorderState(mounted.model)
            XCTAssertEqual(mounted.model.runtimeState, .recording,
                           "Recording runtime after Context calibration press: \(contextStateAfterPress)")
            XCTAssertTrue(mounted.root.canEditAnnotation(.context),
                          "The existing Context route must remain enabled after calibration press: \(contextStateAfterPress)")
            if let reason = popoverFixtureLimitation(
                contextPopover: contextEditor,
                contextPressSucceeded: didPressContext,
                in: mounted.host,
                action: "Participants menu dispatch and Context AXPress") {
                throw XCTSkip(reason)
            }
        }
        XCTAssertNotNil(editor,
                        "The secondary Participants action opens the existing editor in \(state). " +
                            "Before menu: \(menuStateBeforePress). After menu: \(menuStateAfterPress)")
    }

    private func recorderState(_ model: ScarecrowLocalRecorderViewModel) -> String {
        "runtime=\(model.runtimeState), connection=\(model.connectionState), " +
            "canAnnotate=\(model.canAnnotate), canStageParticipants=\(model.canStageParticipants), " +
            "canEditParticipants=\(model.canEditParticipants)"
    }

    private func assertOrderedFixtureReady(in host: NSView) async throws {
        guard ScarecrowHostingAccessibility.orderedRootFixturesEnabled else { return }
        let window = try XCTUnwrap(host.window)
        let ready = await ScarecrowHostingAccessibility.waitForOrderedRootFixtureReadiness(window)
        XCTAssertTrue(ready, "The ordered Capture fixture did not become active and key before timeout")
        XCTAssertTrue(NSApp.isActive, "The ordered Capture fixture app must be active")
        XCTAssertTrue(window.isVisible, "The ordered Capture fixture window must be visible")
        XCTAssertTrue(window.isKeyWindow, "The ordered Capture fixture window must be key")
    }

    private func popoverFixtureLimitation(
        contextPopover: NSObject?,
        contextPressSucceeded: Bool,
        in host: NSView,
        action: String
    ) -> String? {
        guard contextPressSucceeded,
              contextPopover == nil,
              let window = host.window,
              !window.isVisible,
              !window.isKeyWindow else { return nil }
        return "\(action) did not expose the annotation popover in the mounted non-visible/non-key fixture " +
            "(visible=\(window.isVisible), key=\(window.isKeyWindow), main=\(window.isMainWindow), " +
            "windowNumber=\(window.windowNumber)). Popover visibility requires the real Capture Actions " +
            "XCUITest milestone journey, which must verify that Participants visibly opens the editor."
    }

    private struct Mounted {
        let model: ScarecrowLocalRecorderViewModel
        let root: ScarecrowMacContentView
        let host: NSView
    }

    private func mount(state: ScarecrowBridgeRuntimeState) throws -> Mounted {
        let suite = "ScarecrowCaptureActions.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent(suite, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)

        let bridge = CaptureActionsBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge, microphonePermission: CaptureActionsPermission())
        model.connectionState = .connected
        model.runtimeState = state
        let recordings = ScarecrowMacRecordingsViewModel(recordingsDirectory: directory)
        let nearby = ScarecrowMacNearbyViewModel(
            keychain: ScarecrowNearbyKeychain(service: suite, defaults: defaults, useVolatileStore: true),
            recordingsDirectory: directory)
        let root = ScarecrowMacContentView(
            model: model,
            recordingsDirectory: directory,
            componentClient: ScarecrowComponentClient { role, completion in
                completion(.success(.init(role: role, state: .unknown, observedAt: Date(),
                                          source: "synthetic Capture actions")))
                return {}
            },
            componentDraftStorage: defaults,
            nearbyModel: nearby,
            recordingsModel: recordings,
            initialDestination: .capture)
        let host = NSHostingView(rootView: AnyView(root.defaultAppStorage(defaults)))
        host.frame = NSRect(x: 0, y: 0, width: 1280, height: 800)
        host.appearance = NSAppearance(named: .darkAqua)
        let ordered = ScarecrowHostingAccessibility.orderedRootFixturesEnabled
        let styleMask: NSWindow.StyleMask = ordered ? [.titled, .closable] : [.borderless]
        let window = NSWindow(contentRect: host.bounds, styleMask: styleMask,
                              backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        if ordered {
            XCTAssertTrue(window.canBecomeKey, "The ordered Capture fixture window must accept key status")
            ScarecrowHostingAccessibility.orderRootFixture(
                window, title: "Scarecrow Synthetic Qualification — Capture Actions \(UUID().uuidString)"
            )
        }
        addTeardownBlock { @MainActor in
            window.contentView = nil
            window.close()
            model.disconnect()
            defaults.removePersistentDomain(forName: suite)
            try? FileManager.default.removeItem(at: directory)
        }
        return Mounted(model: model, root: root, host: host)
    }

    private func enableAccessibility() {
        let attribute = "AXEnhancedUserInterface" as NSString
        let set = NSSelectorFromString("accessibilitySetValue:forAttribute:")
        let get = NSSelectorFromString("accessibilityAttributeValue:")
        let prior = NSApp.perform(get, with: attribute)?.takeUnretainedValue() ?? NSNumber(value: false)
        _ = NSApp.perform(set, with: NSNumber(value: true), with: attribute)
        addTeardownBlock { @MainActor in _ = NSApp.perform(set, with: prior, with: attribute) }
    }

    private func element(_ identifier: String, in host: NSView,
                         timeout: TimeInterval = 5) async -> NSObject? {
        let deadline = Date().addingTimeInterval(timeout)
        repeat {
            await drain(host)
            if let match = accessibilityElements(host).first(where: {
                axValue($0, "accessibilityIdentifier") as? String == identifier
            }) { return match }
        } while Date() < deadline
        return nil
    }

    private func selectParticipantsThroughNativeMenu(in host: NSView) async throws {
        let match = await element("capture-actions.menu", in: host)
        let object = try XCTUnwrap(match, "The Capture actions menu must be accessible")
        let driver = CaptureActionsMenuTrackingDriver()
        let trackingNotification = NSMenu.didBeginTrackingNotification
        NotificationCenter.default.addObserver(
            driver,
            selector: #selector(CaptureActionsMenuTrackingDriver.menuDidBeginTracking(_:)),
            name: trackingNotification,
            object: nil)
        defer {
            NotificationCenter.default.removeObserver(driver, name: trackingNotification, object: nil)
            driver.finish()
        }

        driver.armFailSafe()
        let didPress = try performAccessibilityPress(on: object)
        let didSelectParticipants = await waitForParticipantsSelection(
            driver, in: host, timeout: 3)
        XCTAssertTrue(didPress || driver.didTrackMenu,
                      "The menu press must present the menu or select its real Participants item")
        XCTAssertTrue(driver.didTrackMenu, "The press must open the native Capture actions menu")
        XCTAssertTrue(didSelectParticipants,
                      "The native menu must contain and dispatch its Participants item")
    }

    private func waitForParticipantsSelection(
        _ driver: CaptureActionsMenuTrackingDriver,
        in host: NSView,
        timeout: TimeInterval
    ) async -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        while !driver.didSelectParticipants && !driver.didTimeOut && Date() < deadline {
            await drain(host)
        }
        return driver.didSelectParticipants
    }

    private func performAccessibilityPress(on object: NSObject) throws -> Bool {
        let selector = NSSelectorFromString("accessibilityPerformPress")
        guard object.responds(to: selector),
              let objectClass = object_getClass(object),
              let method = class_getInstanceMethod(objectClass, selector),
              method_getNumberOfArguments(method) == 2,
              copiedType(method_copyReturnType(method)) == "B",
              copiedType(method_copyArgumentType(method, 0)) == "@",
              copiedType(method_copyArgumentType(method, 1)) == ":" else {
            XCTFail("The Capture actions menu must expose a native Bool accessibility press")
            return false
        }
        typealias Press = @convention(c) (AnyObject, Selector) -> Bool
        return unsafeBitCast(method_getImplementation(method), to: Press.self)(object, selector)
    }

    private func copiedType(_ pointer: UnsafeMutablePointer<CChar>?) -> String? {
        guard let pointer else { return nil }
        defer { free(pointer) }
        return String(cString: pointer)
    }

    private func accessibilityElements(_ root: NSView) -> [NSObject] {
        ScarecrowHostingAccessibility.elements(in: root)
    }

    private func axValue(_ object: NSObject, _ name: String) -> AnyObject? {
        let selector = NSSelectorFromString(name)
        guard object.responds(to: selector) else { return nil }
        return object.perform(selector)?.takeUnretainedValue()
    }

    private func drain(_ host: NSView) async {
        let deadline = Date().addingTimeInterval(0.1)
        repeat {
            pumpAppKit(host)
            await Task.yield()
            try? await Task.sleep(for: .milliseconds(5))
        } while Date() < deadline
    }

    private func pumpAppKit(_ host: NSView) {
        host.layoutSubtreeIfNeeded()
        host.window?.displayIfNeeded()
        _ = RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.005))
    }
}

/// Selects the real SwiftUI Menu item from its NSMenu tracking notification.
/// Both timers run only in the nested event-tracking mode and bound the press.
@MainActor
private final class CaptureActionsMenuTrackingDriver: NSObject {
    private(set) var didTrackMenu = false
    private(set) var didSelectParticipants = false
    private(set) var didTimeOut = false
    private var trackedMenu: NSMenu?
    private var selectionTimer: Timer?
    private var actionTimer: Timer?
    private var failSafeTimer: Timer?

    func armFailSafe() {
        let timer = Timer(timeInterval: 2, target: self,
                          selector: #selector(cancelStuckMenu(_:)), userInfo: nil, repeats: false)
        failSafeTimer = timer
        RunLoop.main.add(timer, forMode: .eventTracking)
    }

    @objc func menuDidBeginTracking(_ notification: NSNotification) {
        guard trackedMenu == nil, let menu = notification.object as? NSMenu else { return }
        trackedMenu = menu
        didTrackMenu = true
        let timer = Timer(timeInterval: 0.08, target: self,
                          selector: #selector(selectParticipants(_:)), userInfo: nil, repeats: false)
        selectionTimer = timer
        RunLoop.main.add(timer, forMode: .eventTracking)
    }

    func finish() {
        selectionTimer?.invalidate()
        actionTimer?.invalidate()
        failSafeTimer?.invalidate()
        trackedMenu?.cancelTrackingWithoutAnimation()
    }

    @objc private func selectParticipants(_ timer: Timer) {
        guard let menu = trackedMenu,
              let index = menu.items.firstIndex(where: { $0.title == "Participants" && $0.isEnabled }) else {
            didTimeOut = true
            trackedMenu?.cancelTrackingWithoutAnimation()
            return
        }
        menu.cancelTrackingWithoutAnimation()
        let timer = Timer(timeInterval: 0, target: self,
                          selector: #selector(dispatchParticipantsAction(_:)), userInfo: index, repeats: false)
        actionTimer = timer
        RunLoop.main.add(timer, forMode: .default)
    }

    @objc private func dispatchParticipantsAction(_ timer: Timer) {
        guard let menu = trackedMenu,
              let index = timer.userInfo as? Int,
              menu.items.indices.contains(index),
              menu.items[index].title == "Participants",
              menu.items[index].isEnabled else {
            didTimeOut = true
            return
        }
        menu.performActionForItem(at: index)
        didSelectParticipants = true
    }

    @objc private func cancelStuckMenu(_ timer: Timer) {
        guard !didSelectParticipants else { return }
        didTimeOut = true
        trackedMenu?.cancelTrackingWithoutAnimation()
    }
}

@MainActor
private final class CaptureActionsBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String,
                      accepted: Bool, note: String?) async throws {}
}

@MainActor
private final class CaptureActionsPermission: ScarecrowMacMicrophonePermissionProviding {
    var recordingPermission: ScarecrowMacMicrophonePermissionState = .allowed
    func requestRecordingPermission() async -> Bool { true }
}
