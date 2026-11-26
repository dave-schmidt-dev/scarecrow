import AppKit
import Foundation
@testable import ScarecrowMac
import SwiftUI
import XCTest

@MainActor
final class ScarecrowRecordingDefaultsSettingsTests: XCTestCase {
    private var windows: [NSWindow] = []
    private var suites: [String] = []

    override func tearDown() {
        for window in windows {
            window.contentView = nil
            window.close()
        }
        windows.removeAll()
        for suite in suites {
            ScarecrowTestSuite.remove(UserDefaults.standard, suite: suite)
        }
        suites.removeAll()
        super.tearDown()
    }

    func testSettingsCardContainsControlsAtSupportedWidthsAndKeepsMicEditorFixed() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        for width in [380, 660] {
            let (model, _) = try modelWithDefaults(micNames: ["Morgan"], meetingType: .classSession)
            let host = mount(model, width: width)
            await ScarecrowHostingAccessibility.drain(host)

            _ = try await element("scarecrow.settings.recordingDefaults.mic.1", in: host)
            _ = try await element("scarecrow.settings.recordingDefaults.addMic", in: host)
            _ = try await element("scarecrow.settings.recordingDefaults.meetingType.class", in: host)
            let visibleText = ScarecrowHostingAccessibility.text(in: host)
            // Explanations live in info popovers, not as caption text.
            XCTAssertFalse(visibleText.contains(ScarecrowSettingsHelp.micTieBreak))
            XCTAssertFalse(visibleText.contains(ScarecrowSettingsHelp.micIdentity))
            XCTAssertTrue(visibleText.contains("Class prioritizes tests, homework, terms, and study resources."))
            XCTAssertFalse(visibleText.contains(ScarecrowParticipantRow.sidesHelp))
            let expectedControls = Set([
                "micIdentity", "micIdentity.info", "micTieBreak.info",
                "mic.1", "addMic", "removeMic.1", "saveMic", "clearMic",
                "meetingType.general", "meetingType.class", "meetingType.work", "saveMeetingType",
            ].map { "scarecrow.settings.recordingDefaults.\($0)" })
            let controls = ScarecrowHostingAccessibility.elements(in: host).filter { element in
                guard let identifier = ScarecrowHostingAccessibility.value(
                    element, "accessibilityIdentifier") as? String else { return false }
                return expectedControls.contains(identifier)
            }
            let actualControls = Set(controls.compactMap {
                ScarecrowHostingAccessibility.value($0, "accessibilityIdentifier") as? String
            })
            XCTAssertEqual(actualControls, expectedControls,
                           "Every mounted interactive mic and meeting-type control must be measured")
            XCTAssertFalse(ScarecrowHostingAccessibility.elements(in: host).contains {
                (ScarecrowHostingAccessibility.value($0, "accessibilityIdentifier") as? String)?
                    .hasPrefix("scarecrow.participants.side.") == true
            })

            for control in controls {
                let identifier = ScarecrowHostingAccessibility.value(control, "accessibilityIdentifier") as? String
                    ?? "recording default control"
                let rect = try XCTUnwrap(
                    ScarecrowHostingAccessibility.frame(of: control, in: host), identifier)
                XCTAssertGreaterThanOrEqual(rect.minX, -1, identifier)
                XCTAssertLessThanOrEqual(rect.maxX, CGFloat(width) + 1, identifier)
                XCTAssertGreaterThan(rect.height, 16, identifier)
            }
        }
    }

    func testAutomaticReportPickerLoadsAvailableTemplates() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let (model, defaults) = try modelWithDefaults()
        let store = ScarecrowRecordingDefaults(defaults: defaults)
        store.saveAutomaticReports(true)
        let host = mount(model, width: 660)

        await ScarecrowHostingAccessibility.drain(host)
        let pickerID = "scarecrow.settings.recordingDefaults.automaticReportTemplate"
        let mountedElements = ScarecrowHostingAccessibility.elements(in: host)
        let identifiers = mountedElements.compactMap {
            ScarecrowHostingAccessibility.value($0, "accessibilityIdentifier") as? String
        }
        XCTAssertTrue(identifiers.contains(pickerID),
                      "Missing " + pickerID + "; rendered identifiers: " + String(describing: identifiers)
                        + "; text: " + ScarecrowHostingAccessibility.text(in: host))
        XCTAssertEqual(store.automaticReportTemplate, "meeting-report")
        XCTAssertTrue(ScarecrowHostingAccessibility.text(in: host).contains("Meeting Report"))
    }

    func testMicDraftRequiresSaveClearRemovesPreferenceAndMeetingTypePersists() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let (model, defaults) = try modelWithDefaults(micNames: ["Morgan"], meetingType: .classSession)
        let store = ScarecrowRecordingDefaults(defaults: defaults)
        let host = mount(model, width: 380)
        await ScarecrowHostingAccessibility.drain(host)

        let nameField = try await element("scarecrow.settings.recordingDefaults.mic.1", in: host)
        try await setValue("Avery", for: "scarecrow.settings.recordingDefaults.mic.1", in: host)
        XCTAssertEqual(store.micSpeakers, ["Morgan"], "Typing must not persist a mic default")
        let micSaveEnabled = try await isEnabled("scarecrow.settings.recordingDefaults.saveMic", in: host)
        XCTAssertTrue(micSaveEnabled)
        XCTAssertEqual(ScarecrowHostingAccessibility.value(nameField, "accessibilityValue") as? String, "Avery")

        try await press("scarecrow.settings.recordingDefaults.meetingType.work", in: host)
        XCTAssertEqual(model.defaultMeetingType, .classSession)
        XCTAssertEqual(defaults.string(forKey: ScarecrowRecordingDefaults.meetingTypeKey), "class")
        let meetingSaveEnabled = try await isEnabled("scarecrow.settings.recordingDefaults.saveMeetingType", in: host)
        XCTAssertTrue(meetingSaveEnabled)
        try await press("scarecrow.settings.recordingDefaults.saveMeetingType", in: host)
        XCTAssertEqual(model.defaultMeetingType, .work)
        XCTAssertEqual(defaults.string(forKey: ScarecrowRecordingDefaults.meetingTypeKey), "work")

        try await press("scarecrow.settings.recordingDefaults.saveMic", in: host)
        await ScarecrowHostingAccessibility.drain(host)
        XCTAssertEqual(model.defaultMicSpeakers, ["Avery"])
        XCTAssertEqual(store.micSpeakers, ["Avery"])

        try await press("scarecrow.settings.recordingDefaults.clearMic", in: host)
        await ScarecrowHostingAccessibility.drain(host)
        XCTAssertTrue(model.defaultMicSpeakers.isEmpty)
        XCTAssertTrue(store.micSpeakers.isEmpty)
        XCTAssertNil(defaults.object(forKey: ScarecrowRecordingDefaults.micSpeakersKey))
        let clearedField = try await element("scarecrow.settings.recordingDefaults.mic.1", in: host)
        XCTAssertEqual(ScarecrowHostingAccessibility.value(clearedField, "accessibilityValue") as? String, "")
    }

    func testOneSaveStoresBothMicrophoneDefaultsAndClearRemovesBoth() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let (model, defaults) = try modelWithDefaults()
        let store = ScarecrowRecordingDefaults(defaults: defaults)
        let host = mount(model, width: 380)
        await ScarecrowHostingAccessibility.drain(host)
        XCTAssertFalse(ScarecrowHostingAccessibility.elements(in: host).contains {
            (ScarecrowHostingAccessibility.value($0, "accessibilityIdentifier") as? String)
                == "scarecrow.settings.recordingDefaults.saveMicIdentity"
        }, "The microphone section has a single Save button")

        try await setValue("Dave", for: "scarecrow.settings.recordingDefaults.micIdentity", in: host)
        try await setValue("Avery", for: "scarecrow.settings.recordingDefaults.mic.1", in: host)
        XCTAssertNil(store.micSpeakerDefaultIdentity, "Typing must not persist")
        try await press("scarecrow.settings.recordingDefaults.saveMic", in: host)
        await ScarecrowHostingAccessibility.drain(host)
        XCTAssertEqual(store.micSpeakerDefaultIdentity, "Dave")
        XCTAssertEqual(store.micSpeakers, ["Avery"])
        XCTAssertEqual(model.defaultMicSpeakerIdentity, "Dave")
        let saveEnabled = try await isEnabled("scarecrow.settings.recordingDefaults.saveMic", in: host)
        XCTAssertFalse(saveEnabled)

        try await press("scarecrow.settings.recordingDefaults.clearMic", in: host)
        await ScarecrowHostingAccessibility.drain(host)
        XCTAssertNil(store.micSpeakerDefaultIdentity)
        XCTAssertTrue(store.micSpeakers.isEmpty)
        let field = try await element("scarecrow.settings.recordingDefaults.micIdentity", in: host)
        XCTAssertEqual(ScarecrowHostingAccessibility.value(field, "accessibilityValue") as? String, "")
    }

    func testAutomaticTitlesToggleDefaultsOnPersistsAndReflectsStoredOff() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let id = "scarecrow.settings.recordingDefaults.automaticTitles"
        let (model, defaults) = try modelWithDefaults()
        XCTAssertNil(defaults.object(forKey: ScarecrowRecordingDefaults.automaticTitlesKey))
        var host = mount(model, width: 380)
        await ScarecrowHostingAccessibility.drain(host)
        var toggle = try await element(id, in: host)
        XCTAssertEqual(axText(toggle), "1")
        _ = try await element("\(id).info", in: host)
        XCTAssertFalse(ScarecrowHostingAccessibility.text(in: host).contains(ScarecrowSettingsHelp.automaticTitles))

        try await press(id, in: host)
        await ScarecrowHostingAccessibility.drain(host)
        XCTAssertFalse(ScarecrowRecordingDefaults(defaults: defaults).automaticTitles)

        host = mount(model, width: 380)
        await ScarecrowHostingAccessibility.drain(host)
        toggle = try await element(id, in: host)
        XCTAssertEqual(axText(toggle), "0")
    }

    func testMicSaveFailureKeepsDraftAndShowsError() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let bridge = CaptureFakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: CaptureFakePermission(),
            recordingDefaults: nil
        )
        let host = mount(model, width: 380)
        await ScarecrowHostingAccessibility.drain(host)
        try await setValue("Uncommitted name", for: "scarecrow.settings.recordingDefaults.mic.1", in: host)

        try await press("scarecrow.settings.recordingDefaults.saveMic", in: host)
        await ScarecrowHostingAccessibility.drain(host)
        let nameField = try await element("scarecrow.settings.recordingDefaults.mic.1", in: host)
        XCTAssertEqual(ScarecrowHostingAccessibility.value(nameField, "accessibilityValue") as? String,
                       "Uncommitted name")
        XCTAssertTrue(ScarecrowHostingAccessibility.text(in: host)
            .contains("Recording defaults are unavailable in this test or preview."))
        XCTAssertTrue(model.defaultMicSpeakers.isEmpty)
        XCTAssertTrue(bridge.calls.isEmpty)
    }

    func testSettingsDraftsRestoreAcrossSupportedSwiftUISceneRemounts() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        guard try await supportsSceneStorageRemount() else {
            throw XCTSkip("This detached NSHostingView fixture has no SwiftUI App-scene SceneStorage lifecycle")
        }

        let bridge = CaptureFakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: CaptureFakePermission(),
            recordingDefaults: nil
        )
        let host = mount(model, width: 380)
        await ScarecrowHostingAccessibility.drain(host)
        try await setValue("Uncommitted name", for: "scarecrow.settings.recordingDefaults.mic.1", in: host)
        try await press("scarecrow.settings.recordingDefaults.meetingType.work", in: host)
        try await press("scarecrow.settings.recordingDefaults.saveMic", in: host)
        await ScarecrowHostingAccessibility.drain(host)
        XCTAssertTrue(ScarecrowHostingAccessibility.text(in: host)
            .contains("Recording defaults are unavailable in this test or preview."))

        host.rootView = AnyView(EmptyView())
        await ScarecrowHostingAccessibility.drain(host)
        host.rootView = AnyView(ScarecrowRecordingDefaultsSettingsCard(model: model))
        await ScarecrowHostingAccessibility.drain(host)

        let nameField = try await element("scarecrow.settings.recordingDefaults.mic.1", in: host)
        XCTAssertEqual(ScarecrowHostingAccessibility.value(nameField, "accessibilityValue") as? String,
                       "Uncommitted name", "A supported Settings remount must preserve the mic draft")
        XCTAssertTrue(ScarecrowHostingAccessibility.text(in: host)
            .contains("Recording defaults are unavailable in this test or preview."))
        let meetingSaveEnabled = try await isEnabled("scarecrow.settings.recordingDefaults.saveMeetingType", in: host)
        XCTAssertTrue(meetingSaveEnabled, "A supported Settings remount must preserve the meeting-type draft")
        XCTAssertTrue(model.defaultMicSpeakers.isEmpty)
        XCTAssertTrue(bridge.calls.isEmpty)
    }

    private struct SceneStorageProbe: View {
        @SceneStorage("scarecrow.fixture.sceneStorage.probe") private var value = ""
        let identifier: String

        init(key: String, identifier: String) {
            self.identifier = identifier
            _value = SceneStorage(wrappedValue: "", key)
        }

        var body: some View {
            TextField("Scene storage probe", text: $value)
                .accessibilityIdentifier(identifier)
        }
    }

    private func supportsSceneStorageRemount() async throws -> Bool {
        let identifier = "scarecrow.fixture.sceneStorage.probe"
        let key = "scarecrow.fixture.sceneStorage.\(UUID().uuidString)"
        let host = mount(AnyView(SceneStorageProbe(key: key, identifier: identifier)), width: 320)
        await ScarecrowHostingAccessibility.drain(host)
        let probe = try await element(identifier, in: host)
        guard ScarecrowHostingAccessibility.setValue("restored", on: probe, in: host) else { return false }
        await ScarecrowHostingAccessibility.drain(host)
        host.rootView = AnyView(EmptyView())
        await ScarecrowHostingAccessibility.drain(host)
        host.rootView = AnyView(SceneStorageProbe(key: key, identifier: identifier))
        await ScarecrowHostingAccessibility.drain(host)
        let restored = try await element(identifier, in: host)
        return ScarecrowHostingAccessibility.value(restored, "accessibilityValue") as? String == "restored"
    }

    private func modelWithDefaults(
        micNames: [String] = [],
        meetingType: ScarecrowMeetingType = .general
    ) throws -> (ScarecrowLocalRecorderViewModel, UserDefaults) {
        let suite = "ScarecrowRecordingDefaultsSettings.\(UUID().uuidString)"
        suites.append(suite)
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        let store = ScarecrowRecordingDefaults(defaults: defaults)
        try store.saveMicSpeakers(micNames)
        store.saveMeetingType(meetingType)
        let model = ScarecrowLocalRecorderViewModel(
            bridge: FakeBridge(),
            microphonePermission: CaptureFakePermission(),
            recordingDefaults: defaults
        )
        return (model, defaults)
    }

    private func mount(_ model: ScarecrowLocalRecorderViewModel, width: Int) -> NSHostingView<AnyView> {
        mount(AnyView(ScarecrowRecordingDefaultsSettingsCard(model: model)), width: width)
    }

    private func mount(_ content: AnyView, width: Int) -> NSHostingView<AnyView> {
        let host = NSHostingView(rootView: content)
        host.frame = NSRect(x: 0, y: 0, width: width, height: 900)
        host.appearance = NSAppearance(named: .darkAqua)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        windows.append(window)
        host.layoutSubtreeIfNeeded()
        return host
    }

    private func element(_ identifier: String, in host: NSView) async throws -> NSObject {
        let found = await ScarecrowHostingAccessibility.element(identifier, in: host)
        let inventory = found == nil && identifier == "scarecrow.settings.recordingDefaults.mic.1"
            ? "\n\(axInventory(in: host))"
            : ""
        return try XCTUnwrap(found, "Missing mounted accessibility element \(identifier)\(inventory)")
    }

    private func axInventory(in host: NSView) -> String {
        let entries = ScarecrowHostingAccessibility.elements(in: host).compactMap { element -> String? in
            let identifier = ScarecrowHostingAccessibility.value(element, "accessibilityIdentifier") as? String
            let text = ["accessibilityLabel", "accessibilityTitle", "accessibilityValue"].compactMap {
                ScarecrowHostingAccessibility.value(element, $0) as? String
            }.filter { !$0.isEmpty }.joined(separator: " | ")
            guard identifier != nil || !text.isEmpty else { return nil }
            return "\(identifier ?? "<no identifier>"): \(text)"
        }
        let listing = entries.prefix(64).map { String($0.prefix(160)) }.joined(separator: "\n  ")
        let omitted = entries.count > 64 ? "\n  ... \(entries.count - 64) more entries omitted" : ""
        return "Synthetic mounted AX inventory (\(entries.count) entries; max 64 x 160 chars):\n  \(listing)\(omitted)"
    }

    private func press(_ identifier: String, in host: NSView) async throws {
        let control = try await element(identifier, in: host)
        XCTAssertTrue(ScarecrowHostingAccessibility.performPress(control) ?? false,
                      "Mounted accessibility element does not accept a native press: \(identifier)")
    }

    private func setValue(_ value: String, for identifier: String, in host: NSView) async throws {
        let field = try await element(identifier, in: host)
        XCTAssertTrue(ScarecrowHostingAccessibility.setValue(value, on: field, in: host),
                      "Mounted editor does not expose its native AppKit text control: \(identifier)")
        await ScarecrowHostingAccessibility.drain(host)
        XCTAssertEqual(ScarecrowHostingAccessibility.value(field, "accessibilityValue") as? String, value)
    }

    private func axText(_ control: NSObject) -> String {
        ScarecrowHostingAccessibility.value(control, "accessibilityValue").map { "\($0)" } ?? ""
    }

    private func isEnabled(_ identifier: String, in host: NSView) async throws -> Bool {
        let control = try await element(identifier, in: host)
        return try XCTUnwrap(ScarecrowHostingAccessibility.isEnabled(control),
                             "Mounted accessibility enabled state missing: \(identifier)")
    }
}
