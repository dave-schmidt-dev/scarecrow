import AppKit
import Foundation
@_spi(Testing) import ScarecrowShared
@testable import ScarecrowMac
import SwiftUI
import XCTest

@MainActor
final class ScarecrowRecordingContextTests: XCTestCase {
    private var windows: [NSWindow] = []
    private var directories: [URL] = []
    private var suites: [(String, UserDefaults)] = []

    override func tearDown() {
        for window in windows {
            window.contentView = nil
            window.close()
        }
        windows.removeAll()
        for (suite, defaults) in suites {
            ScarecrowTestSuite.remove(defaults, suite: suite)
        }
        suites.removeAll()
        for directory in directories {
            try? FileManager.default.removeItem(at: directory)
        }
        directories.removeAll()
        super.tearDown()
    }

    func testIdleContextStagesAndClearsMeetingTypeWithoutSavingNotes() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let fixture = try makeFixture(state: .idle, defaultType: .classSession)
        XCTAssertTrue(fixture.model.canStageMeetingType)
        XCTAssertNil(fixture.model.stagedMeetingType)
        XCTAssertEqual(fixture.model.nextMeetingType, .classSession)
        XCTAssertEqual(fixture.model.defaultMeetingType, .classSession)
        XCTAssertTrue(fixture.bridge.calls.isEmpty)
        let host = mount(fixture.root, defaults: fixture.defaults)
        await ScarecrowHostingAccessibility.drain(host)
        try await assertOrderedFixtureReady(in: host)

        let didPressContext = try await press("annotation-context", in: host)
        let workCandidate = await ScarecrowHostingAccessibility.element(
            "scarecrow.annotation-pane.meetingType.work", in: host)
        if let reason = ScarecrowHostingAccessibility.headlessPopoverLimitation(
            missingControl: workCandidate == nil,
            actionSucceeded: didPressContext,
            in: host,
            action: "Idle Context AXPress") {
            throw XCTSkip(reason)
        }
        let work = try XCTUnwrap(workCandidate,
                                 "Missing mounted accessibility element scarecrow.annotation-pane.meetingType.work")
        XCTAssertTrue(ScarecrowHostingAccessibility.isEnabled(work) ?? false)
        XCTAssertTrue(ScarecrowHostingAccessibility.performPress(work) ?? false)
        await ScarecrowHostingAccessibility.drain(host)
        XCTAssertEqual(fixture.model.stagedMeetingType, .work)
        XCTAssertEqual(fixture.model.nextMeetingType, .work)
        XCTAssertEqual(fixture.model.defaultMeetingType, .classSession)
        XCTAssertEqual(fixture.defaults.string(forKey: ScarecrowRecordingDefaults.meetingTypeKey), "class")
        let mountedControls = ScarecrowHostingAccessibility.elements(in: host)
        XCTAssertFalse(mountedControls.contains {
            ScarecrowHostingAccessibility.value($0, "accessibilityIdentifier") as? String
                == "scarecrow.annotation-pane.save"
        }, "The idle Context picker must not expose annotation Save")
        XCTAssertFalse(mountedControls.contains {
            ScarecrowHostingAccessibility.value($0, "accessibilityIdentifier") as? String
                == "scarecrow.annotation-pane.editor"
        }, "Idle Context must not expose a note editor")

        XCTAssertTrue(fixture.bridge.calls.isEmpty, "An idle Context note must not write through the bridge")

        try await press("scarecrow.annotation-pane.meetingType.useDefault", in: host)
        await ScarecrowHostingAccessibility.drain(host)
        XCTAssertNil(fixture.model.stagedMeetingType)
        XCTAssertEqual(fixture.model.nextMeetingType, .classSession)
        XCTAssertEqual(fixture.model.defaultMeetingType, .classSession)
        XCTAssertTrue(fixture.bridge.calls.isEmpty)
    }

    func testActiveContextTypeIsReadOnlyAndExistingNoteSaveStillWorks() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let fixture = try makeFixture(state: .recording, defaultType: .work)
        fixture.model.recordingMeetingType = .classSession
        XCTAssertFalse(fixture.model.canStageMeetingType)
        XCTAssertEqual(fixture.model.recordingMeetingType, .classSession)
        XCTAssertEqual(fixture.model.defaultMeetingType, .work)
        XCTAssertEqual(fixture.model.runtimeState, .recording)
        XCTAssertTrue(fixture.model.canAnnotate)
        XCTAssertTrue(fixture.root.canEditAnnotation(.context))
        let host = mount(fixture.root, defaults: fixture.defaults)
        await ScarecrowHostingAccessibility.drain(host)
        try await assertOrderedFixtureReady(in: host)
        let didPressContext = try await press("annotation-context", in: host)
        let classChoiceCandidate = await ScarecrowHostingAccessibility.element(
            "scarecrow.annotation-pane.meetingType.class", in: host)
        if let reason = ScarecrowHostingAccessibility.headlessPopoverLimitation(
            missingControl: classChoiceCandidate == nil,
            actionSucceeded: didPressContext,
            in: host,
            action: "Active Context AXPress") {
            throw XCTSkip(reason)
        }
        let classChoice = try XCTUnwrap(classChoiceCandidate,
                                        "Missing mounted accessibility element scarecrow.annotation-pane.meetingType.class")
        XCTAssertFalse(ScarecrowHostingAccessibility.isEnabled(classChoice) ?? true)
        ScarecrowHostingAccessibility.recordAnnotationPopoverSnapshot(
            "before disabled class choice press", in: host, testCase: self
        )
        XCTAssertFalse(ScarecrowHostingAccessibility.performPress(classChoice) ?? false)
        await ScarecrowHostingAccessibility.drain(host)
        ScarecrowHostingAccessibility.recordAnnotationPopoverSnapshot(
            "after disabled class choice press", in: host, testCase: self
        )
        XCTAssertEqual(fixture.model.recordingMeetingType, .classSession)
        XCTAssertEqual(fixture.model.defaultMeetingType, .work)
        XCTAssertEqual(fixture.model.runtimeState, .recording,
                       "Active Context Save lookup requires the recording runtime")
        XCTAssertTrue(fixture.model.canAnnotate,
                      "Active Context Save lookup requires annotation permission")
        XCTAssertTrue(fixture.root.canEditAnnotation(.context),
                      "Active Context Save lookup requires the existing Context route to be editable")
        let saveEnabled = try await isEnabled("scarecrow.annotation-pane.save", in: host)
        XCTAssertTrue(saveEnabled)

        try await setValue("Current meeting background", for: "scarecrow.annotation-pane.editor", in: host)
        try await press("scarecrow.annotation-pane.save", in: host)
        await fixture.bridge.dispatched(0)
        XCTAssertEqual(fixture.bridge.calls[0].name, "context")
        XCTAssertEqual(fixture.bridge.calls[0].payload["text"], "Current meeting background")
        fixture.bridge.finish(0)
        await fixture.bridge.completed(0)
    }

    private struct Fixture {
        let model: ScarecrowLocalRecorderViewModel
        let bridge: CaptureFakeBridge
        let defaults: UserDefaults
        let root: ScarecrowMacContentView
    }

    private func makeFixture(
        state: ScarecrowBridgeRuntimeState,
        defaultType: ScarecrowMeetingType
    ) throws -> Fixture {
        let suite = "ScarecrowRecordingContext.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        suites.append((suite, defaults))
        ScarecrowRecordingDefaults(defaults: defaults).saveMeetingType(defaultType)
        let directory = FileManager.default.temporaryDirectory
            .appendingPathComponent(suite, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        directories.append(directory)

        let bridge = CaptureFakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: CaptureFakePermission(),
            recordingDefaults: defaults
        )
        model.runtimeState = state
        model.connectionState = .connected
        let keychain = ScarecrowNearbyKeychain(
            service: suite, defaults: defaults, useVolatileStore: true
        )
        let root = ScarecrowMacContentView(
            model: model,
            recordingsDirectory: directory,
            componentClient: ScarecrowComponentClient { role, completion in
                completion(.success(.init(
                    role: role, state: .unknown, observedAt: Date(), source: "synthetic context fixture"
                )))
                return {}
            },
            componentDraftStorage: defaults,
            nearbyModel: ScarecrowMacNearbyViewModel(keychain: keychain, recordingsDirectory: directory),
            recordingsModel: ScarecrowMacRecordingsViewModel(recordingsDirectory: directory),
            initialDestination: .capture
        )
        return Fixture(model: model, bridge: bridge, defaults: defaults, root: root)
    }

    private func mount(
        _ root: ScarecrowMacContentView,
        defaults: UserDefaults
    ) -> NSHostingView<AnyView> {
        let ordered = ScarecrowHostingAccessibility.orderedRootFixturesEnabled
        let host = NSHostingView(rootView: AnyView(root.defaultAppStorage(defaults)))
        host.frame = NSRect(x: 0, y: 0, width: ordered ? 1280 : 420, height: ordered ? 800 : 720)
        host.appearance = NSAppearance(named: .darkAqua)
        let styleMask: NSWindow.StyleMask = ordered ? [.titled, .closable] : [.borderless]
        let window = NSWindow(contentRect: host.bounds, styleMask: styleMask, backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        windows.append(window)
        host.layoutSubtreeIfNeeded()
        if ordered {
            XCTAssertTrue(window.canBecomeKey, "The ordered Context fixture window must accept key status")
            ScarecrowHostingAccessibility.orderRootFixture(
                window, title: "Scarecrow Synthetic Qualification — Recording Context \(UUID().uuidString)"
            )
        }
        return host
    }

    private func assertOrderedFixtureReady(in host: NSView) async throws {
        guard ScarecrowHostingAccessibility.orderedRootFixturesEnabled else { return }
        let window = try XCTUnwrap(host.window)
        let ready = await ScarecrowHostingAccessibility.waitForOrderedRootFixtureReadiness(window)
        XCTAssertTrue(ready, "The ordered Context fixture did not become active and key before timeout")
        XCTAssertTrue(NSApp.isActive, "The ordered Context fixture app must be active")
        XCTAssertTrue(window.isVisible, "The ordered Context fixture window must be visible")
        XCTAssertTrue(window.isKeyWindow, "The ordered Context fixture window must be key")
    }

    private func element(_ identifier: String, in host: NSView) async throws -> NSObject {
        let found: NSObject?
        if identifier == "scarecrow.annotation-pane.editor" {
            let deadline = Date().addingTimeInterval(5)
            var textArea: NSObject?
            repeat {
                textArea = ScarecrowHostingAccessibility.elements(in: host).first { element in
                    ScarecrowHostingAccessibility.value(element, "accessibilityIdentifier") as? String
                        == identifier
                        && ScarecrowHostingAccessibility.value(element, "accessibilityRole") as? String
                            == "AXTextArea"
                }
                if textArea != nil { break }
                await ScarecrowHostingAccessibility.drain(host, duration: 0.05)
            } while Date() < deadline
            found = textArea
        } else {
            found = await ScarecrowHostingAccessibility.element(identifier, in: host)
        }
        let evidence = identifier == "scarecrow.annotation-pane.save" && found == nil
            ? " Mounted AX IDs/frames (bounded): \(mountedAXInventory(in: host))"
            : ""
        return try XCTUnwrap(found, "Missing mounted accessibility element \(identifier).\(evidence)")
    }

    private func mountedAXInventory(in host: NSView) -> String {
        ScarecrowHostingAccessibility.annotationPaneAccessibilityEvidence(in: host)
    }

    @discardableResult
    private func press(_ identifier: String, in host: NSView) async throws -> Bool {
        let control = try await element(identifier, in: host)
        let didPress = ScarecrowHostingAccessibility.performPress(control) ?? false
        XCTAssertTrue(didPress,
                      "Mounted accessibility element does not accept a native press: \(identifier)")
        await ScarecrowHostingAccessibility.drain(host)
        return didPress
    }

    private func setValue(_ value: String, for identifier: String, in host: NSView) async throws {
        let field = try await element(identifier, in: host)
        XCTAssertTrue(ScarecrowHostingAccessibility.setValue(value, on: field, in: host),
                      "Mounted editor does not expose its native AppKit text control: \(identifier)")
        await ScarecrowHostingAccessibility.drain(host)
        XCTAssertEqual(ScarecrowHostingAccessibility.value(field, "accessibilityValue") as? String, value)
    }

    private func isEnabled(_ identifier: String, in host: NSView) async throws -> Bool {
        let control = try await element(identifier, in: host)
        return try XCTUnwrap(ScarecrowHostingAccessibility.isEnabled(control),
                             "Mounted accessibility enabled state missing: \(identifier)")
    }
}
