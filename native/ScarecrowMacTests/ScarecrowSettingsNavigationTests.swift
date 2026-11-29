import AppKit
import SwiftUI
import XCTest
@_spi(Testing) import ScarecrowShared
@testable import ScarecrowMac

/// Headless Settings navigation: one persistent task selector, one pane, and
/// state that survives task changes. No window is ordered on screen.
@MainActor
final class ScarecrowSettingsNavigationTests: XCTestCase {
    private typealias AX = ScarecrowHostingAccessibility

    override func setUp() async throws {
        // The headless xctest process owns no app test host; create the shared
        // NSApplication before the accessibility helpers touch NSApp.
        _ = NSApplication.shared
        try await super.setUp()
    }

    private struct Mounted {
        let root: ScarecrowMacContentView
        let host: NSView
        let window: NSWindow
        let defaults: UserDefaults
        let suite: String
        let directory: URL
        let model: ScarecrowLocalRecorderViewModel
        let voices: ScarecrowSettingsVoiceModels
    }

    private func mount(
        defaults supplied: UserDefaults? = nil,
        suite suppliedSuite: String? = nil,
        width: CGFloat = 720,
        height: CGFloat = 620,
        textSize: ScarecrowMacTextSize = .defaultChoice,
        section: ScarecrowSettingsSection? = nil,
        microphone: ScarecrowMacMicrophonePermissionState = .allowed,
        bridge: SettingsNavigationBridge = SettingsNavigationBridge()
    ) throws -> Mounted {
        let suite = suppliedSuite ?? "ScarecrowSettingsNavigation.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(supplied ?? UserDefaults(suiteName: suite))
        defaults.set(textSize.rawValue, forKey: ScarecrowMacTextSize.userDefaultsKey)
        if let section {
            defaults.set(section.rawValue, forKey: ScarecrowSettingsSection.storageKey)
        }
        let scratch = FileManager.default.temporaryDirectory
        let directory = scratch.appendingPathComponent(suite, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let permission = CaptureFakePermission()
        permission.recordingPermission = microphone
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge, microphonePermission: permission)
        model.connectionState = .connected
        // The synthetic task tree exposes both Voices and People; management
        // stays unavailable so the separate reference-management lane is not
        // exercised here.
        model.capabilities = [
            ScarecrowMacSettingsSibling.voices.requiredCapability,
            ScarecrowPeopleCapability.name,
        ]
        let nearby = ScarecrowMacNearbyViewModel(
            keychain: ScarecrowNearbyKeychain(
                service: suite, defaults: defaults, useVolatileStore: true),
            recordingsDirectory: directory)
        let voices = ScarecrowSettingsVoiceModels(bridge: bridge)
        let root = ScarecrowMacContentView(
            model: model,
            recordingsDirectory: directory,
            componentClient: ScarecrowComponentClient { role, completion in
                completion(.success(.init(
                    role: role, state: .unknown, observedAt: Date(),
                    source: "synthetic settings navigation")))
                return {}
            },
            componentDraftStorage: defaults,
            nearbyModel: nearby,
            initialDestination: .settings,
            settingsVoiceModels: voices)
        let host = NSHostingView(rootView: AnyView(root.defaultAppStorage(defaults)))
        host.frame = NSRect(x: 0, y: 0, width: width, height: height)
        host.appearance = NSAppearance(named: .darkAqua)
        let window = NSWindow(
            contentRect: host.bounds, styleMask: [.borderless],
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
        return Mounted(
            root: root, host: host, window: window, defaults: defaults,
            suite: suite, directory: directory, model: model, voices: voices)
    }

    private func press(
        _ section: ScarecrowSettingsSection, in host: NSView,
        file: StaticString = #filePath, line: UInt = #line
    ) async throws {
        let found = await AX.element(section.navigationIdentifier, in: host)
        let element = try XCTUnwrap(
            found, "Missing Settings task \(section.title)", file: file, line: line)
        XCTAssertTrue(AX.performPress(element) ?? false,
                      "The \(section.title) task did not press", file: file, line: line)
        await AX.drain(host)
    }

    private func export(_ host: NSView, _ name: String) throws {
        host.layoutSubtreeIfNeeded()
        host.window?.displayIfNeeded()
        let bitmap = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
        host.effectiveAppearance.performAsCurrentDrawingAppearance {
            host.cacheDisplay(in: host.bounds, to: bitmap)
        }
        guard let directory = ProcessInfo.processInfo.environment["SCARECROW_SETTINGS_RENDER_DIR"] else {
            return
        }
        let data = try XCTUnwrap(bitmap.representation(using: .png, properties: [:]))
        try data.write(to: URL(fileURLWithPath: directory)
            .appendingPathComponent("settings.\(name).png"))
    }

    private func scrollViews(in host: NSView) -> [NSScrollView] {
        ([host] + host.subviews.flatMap(descendants))
            .compactMap { $0 as? NSScrollView }
    }

    private func descendants(_ view: NSView) -> [NSView] {
        [view] + view.subviews.flatMap(descendants)
    }

    func testTaskCatalogKeepsEveryDestinationAndOneDefault() {
        XCTAssertEqual(ScarecrowSettingsSection.allCases.map(\.title), [
            "Appearance", "Recording defaults", "Models", "Voices & People",
            "Device & transfer", "Recordings", "Access",
        ])
        XCTAssertEqual(ScarecrowSettingsSection.defaultSection, .appearance)
        XCTAssertEqual(ScarecrowSettingsSection.resolve("not-a-task"), .appearance)
        XCTAssertEqual(ScarecrowSettingsSection.resolve("models"), .models)
        XCTAssertEqual(
            Set(ScarecrowSettingsSection.allCases.map(\.contentIdentifier)).count,
            ScarecrowSettingsSection.allCases.count)
        XCTAssertEqual(
            Set(ScarecrowSettingsSection.allCases.map(\.navigationIdentifier)).count,
            ScarecrowSettingsSection.allCases.count)
        XCTAssertEqual(
            ScarecrowSettingsSection.deviceAndTransfer.contentIdentifier,
            "scarecrow.settings.deviceAndTransfer")
        XCTAssertEqual(
            ScarecrowSettingsSection.voicesAndPeople.contentIdentifier,
            ScarecrowMacSettingsSibling.voices.pageIdentifier)
    }

    func testOnlySelectedTaskPaneIsComposedAndEveryTaskReachesItsCard() async throws {
        AX.enable(for: self)
        let mounted = try mount(width: 720, height: 820)
        await AX.drain(mounted.host)

        let appearance = await AX.element("scarecrow.settings.appearance", in: mounted.host)
        XCTAssertNotNil(appearance)
        for section in ScarecrowSettingsSection.allCases {
            try await press(section, in: mounted.host)
            let card = await AX.element(section.contentIdentifier, in: mounted.host)
            XCTAssertNotNil(card, "\(section.title) did not compose its card")
            for other in ScarecrowSettingsSection.allCases where other != section {
                let stale = await AX.element(
                    other.contentIdentifier, in: mounted.host, timeout: 0.05)
                XCTAssertNil(
                    stale, "\(other.title) stayed mounted while \(section.title) was selected")
            }
            XCTAssertNotNil(
                AX.mountedScrollView(
                    in: mounted.host, identifier: ScarecrowDesign.Destination.settings.pageIdentifier),
                "The selected task must keep the one Settings content pane")
            XCTAssertEqual(
                scrollViews(in: mounted.host).filter {
                    $0.accessibilityIdentifier()
                        == ScarecrowDesign.Destination.settings.pageIdentifier
                }.count,
                1)
            try export(mounted.host, "task.\(section.rawValue)")
        }
    }

    func testDeniedMicrophoneIsVisibleBeforeOpeningAccess() async throws {
        AX.enable(for: self)
        let mounted = try mount(width: 1400, height: 740, microphone: .denied)
        await AX.drain(mounted.host)
        let control = await AX.element(ScarecrowSettingsSection.access.navigationIdentifier, in: mounted.host)
        let access = try XCTUnwrap(control)
        XCTAssertEqual(AX.value(access, "accessibilityLabel") as? String, "Access · Microphone denied")
        try await press(.access, in: mounted.host)
        let remedy = await AX.element("scarecrow.settings.microphonePermission-settings", in: mounted.host)
        let remedyControl = try XCTUnwrap(remedy)
        let duplicateStatus = await AX.element("scarecrow.recorderStatus", in: mounted.host, timeout: 0.2)
        XCTAssertNil(duplicateStatus, "The permission row already explains this blocker")
        let categoryFrame = try XCTUnwrap(AX.frame(of: access, in: mounted.host))
        let controlFrame = try XCTUnwrap(AX.frame(of: remedyControl, in: mounted.host))
        XCTAssertLessThan(categoryFrame.maxX, controlFrame.minX, "Wide windows put categories beside the form")
        try export(mounted.host, "wide.access")
    }

    func testSelectionPersistsAcrossRemountAndRelaunchDefaults() async throws {
        AX.enable(for: self)
        let first = try mount(height: 820)
        let defaults = first.defaults
        let suite = first.suite
        await AX.drain(first.host)
        let firstAppearance = await AX.element("scarecrow.settings.appearance", in: first.host)
        XCTAssertNotNil(firstAppearance)
        XCTAssertNil(defaults.string(forKey: ScarecrowSettingsSection.storageKey),
                     "The default task must not write a stored selection by itself")

        try await press(.recordings, in: first.host)
        let firstRecordings = await AX.element("scarecrow.settings.recordings", in: first.host)
        XCTAssertNotNil(firstRecordings)
        XCTAssertEqual(
            defaults.string(forKey: ScarecrowSettingsSection.storageKey),
            ScarecrowSettingsSection.recordings.rawValue)

        let second = try mount(defaults: defaults, suite: suite, height: 820)
        await AX.drain(second.host)
        let resumed = await AX.element("scarecrow.settings.recordings", in: second.host)
        XCTAssertNotNil(resumed, "A remount must resume the persisted Settings task")
        let staleAppearance = await AX.element(
            "scarecrow.settings.appearance", in: second.host, timeout: 0.2)
        XCTAssertNil(staleAppearance)

        // A fresh root with the same defaults is the relaunch shape.
        let relaunched = try mount(
            defaults: defaults, suite: suite, height: 820,
            bridge: SettingsNavigationBridge())
        await AX.drain(relaunched.host)
        let relaunchedRecordings = await AX.element(
            "scarecrow.settings.recordings", in: relaunched.host)
        XCTAssertNotNil(relaunchedRecordings, "A relaunch must resume the persisted Settings task")
    }

    func testVoiceDraftStateSurvivesTaskChangesAndLeavingSettings() async throws {
        AX.enable(for: self)
        let bridge = SettingsNavigationBridge()
        let personID = "person-synthetic"
        bridge.people = [SettingsNavigationBridge.person(id: personID, name: "Synthetic Speaker")]
        let fieldID = ScarecrowPeopleID.aliases(personID)
        let mounted = try mount(
            width: 720, height: 900, section: .voicesAndPeople, bridge: bridge)
        await AX.drain(mounted.host)
        let nameElement = await AX.scrollUntilElement(
            fieldID, in: mounted.host, scrollViewIdentifier: ScarecrowDesign.Destination.settings.pageIdentifier)
        let name = try XCTUnwrap(nameElement)
        XCTAssertTrue(AX.setValue("Draft Alias", on: name, in: mounted.host))
        await AX.drain(mounted.host)
        XCTAssertEqual(mounted.voices.people.aliasDrafts[personID],
                       "Draft Alias")

        try await press(.appearance, in: mounted.host)
        let removedName = await AX.element(
            fieldID, in: mounted.host, timeout: 0.2)
        XCTAssertNil(removedName)
        let captureElement = await AX.element("scarecrow.nav.capture", in: mounted.host)
        let capture = try XCTUnwrap(captureElement)
        XCTAssertTrue(AX.performPress(capture) ?? false)
        await AX.drain(mounted.host)
        let settingsElement = await AX.element("scarecrow.nav.settings", in: mounted.host)
        let settings = try XCTUnwrap(settingsElement)
        XCTAssertTrue(AX.performPress(settings) ?? false)
        await AX.drain(mounted.host)
        try await press(.voicesAndPeople, in: mounted.host)
        XCTAssertEqual(mounted.voices.people.aliasDrafts[personID],
                       "Draft Alias",
                       "Leaving Settings must not discard an unsaved alias")
        let restoredName = await AX.scrollUntilElement(
            fieldID, in: mounted.host, scrollViewIdentifier: ScarecrowDesign.Destination.settings.pageIdentifier)
        XCTAssertNotNil(restoredName)
    }

    func testMicrophoneDefaultOffersSavedPeopleAndStillAcceptsOtherNames() async throws {
        AX.enable(for: self)
        let bridge = SettingsNavigationBridge()
        bridge.people = [SettingsNavigationBridge.person(id: "one", name: "Morgan")]
        let mounted = try mount(height: 1000, section: .recordingDefaults, bridge: bridge)
        await AX.drain(mounted.host)
        let options = await AX.element("scarecrow.settings.recordingDefaults.savedPeople", in: mounted.host)
        XCTAssertNotNil(options)
        let field = await AX.element("scarecrow.settings.recordingDefaults.micIdentity", in: mounted.host)
        XCTAssertTrue(AX.setValue("Another speaker", on: try XCTUnwrap(field), in: mounted.host))
        await AX.drain(mounted.host)
        let unsaved = await AX.element("scarecrow.settings.recordingDefaults.micDraftStatus", in: mounted.host)
        XCTAssertNotNil(unsaved, "Typing a name keeps it as an editable draft")
    }

    func testVoicesAndPeopleEmptySummaryNeverContradictsListedPeople() async throws {
        AX.enable(for: self)
        let withPeople = SettingsNavigationBridge()
        withPeople.voiceNames = [:]
        withPeople.people = [SettingsNavigationBridge.person(
            id: "person-synthetic", name: "Synthetic Person")]
        let populated = try mount(section: .voicesAndPeople, bridge: withPeople)
        await AX.drain(populated.host)
        let personRow = await AX.element(
            ScarecrowPeopleID.personRow("person-synthetic"), in: populated.host)
        XCTAssertNotNil(personRow, "The synthetic person must render")
        let contradiction = await AX.element(
            "scarecrow.voices.empty", in: populated.host, timeout: 0.2)
        XCTAssertNil(contradiction, "A listed person contradicts a 'No saved voices yet' summary")
        let importContradiction = await AX.element(
            "scarecrow.voices.import.empty", in: populated.host, timeout: 0.2)
        XCTAssertNil(importContradiction)

        let empty = SettingsNavigationBridge()
        empty.voiceNames = [:]
        let emptyMount = try mount(section: .voicesAndPeople, bridge: empty)
        await AX.drain(emptyMount.host)
        let emptySummary = await AX.element("scarecrow.voices.empty", in: emptyMount.host)
        XCTAssertNotNil(emptySummary, "An actually empty Voices section keeps its empty summary")
    }

    func testSettingsUsesOneScrollViewAndModelsReadinessIsInline() async throws {
        AX.enable(for: self)
        let mounted = try mount(width: 720, height: 620, section: .models)
        await AX.drain(mounted.host)
        let modelsCard = await AX.element("scarecrow.settings.models", in: mounted.host)
        XCTAssertNotNil(modelsCard)

        let scrolls = scrollViews(in: mounted.host)
        XCTAssertEqual(
            scrolls.filter {
                $0.accessibilityIdentifier()
                    == ScarecrowDesign.Destination.settings.pageIdentifier
            }.count,
            1)
        XCTAssertFalse(
            scrolls.contains { $0.accessibilityIdentifier() == "models.readiness.scroll" },
            "Models must not nest its own fixed readiness scroll in Settings")

        let page = try XCTUnwrap(
            AX.mountedScrollView(
                in: mounted.host,
                identifier: ScarecrowDesign.Destination.settings.pageIdentifier))
        let document = try XCTUnwrap(page.documentView)
        let fields = descendants(mounted.host).compactMap { $0 as? NSTextField }
        for role in ScarecrowComponentRole.allCases {
            let action = try XCTUnwrap(fields.first {
                $0.accessibilityIdentifier() == "component-action-\(role.rawValue)"
            }, "Missing inline readiness row for \(role.rawValue)")
            let inDocument = document.convert(action.convert(action.bounds, to: nil), from: nil)
            XCTAssertTrue(document.bounds.contains(inDocument),
                          "\(role.rawValue) readiness is clipped outside the Settings document")
        }
        XCTAssertGreaterThan(
            document.bounds.height, mounted.host.bounds.height,
            "The readiness rows must extend the one page instead of a fixed inner viewport")
        try export(mounted.host, "models.inline")
    }

    func testNavigationWrapsWithinNarrowWidthsAndLargeTextWithCompactTargets() async throws {
        AX.enable(for: self)
        for choice in [ScarecrowMacTextSize.standard, .extraLarge] {
            for width in [320, 480, 656, 1040] {
                let host = NSHostingView(rootView: ScarecrowSettingsSectionNavigation(
                    selection: .constant(.appearance))
                    .environment(\.scarecrowTextScale, choice.scaleFactor))
                host.frame = NSRect(x: 0, y: 0, width: width, height: 600)
                host.appearance = NSAppearance(named: .darkAqua)
                let window = NSWindow(
                    contentRect: host.bounds, styleMask: [.borderless],
                    backing: .buffered, defer: false)
                window.isReleasedWhenClosed = false
                window.contentView = host
                addTeardownBlock { @MainActor in
                    window.contentView = nil
                    window.close()
                }
                await AX.drain(host)

                var frames: [CGRect] = []
                for section in ScarecrowSettingsSection.allCases {
                    let found = await AX.element(section.navigationIdentifier, in: host)
                    let element = try XCTUnwrap(
                        found, "\(section.title) missing at \(choice.title), \(width)pt")
                    let frame = try XCTUnwrap(
                        AX.frame(of: element, in: host),
                        "\(section.title) has no frame at \(choice.title), \(width)pt")
                    XCTAssertTrue(
                        host.bounds.insetBy(dx: -0.5, dy: -0.5).contains(frame),
                        "\(section.title) \(frame) leaves the host at \(choice.title), \(width)pt")
                    XCTAssertGreaterThanOrEqual(
                        frame.height, ScarecrowDesign.Metrics.minimumHitTarget - 0.5,
                        "\(section.title) has a compact target at \(choice.title), \(width)pt")
                    frames.append(frame)
                }
                for first in frames.indices {
                    for second in frames.indices where second > first {
                        XCTAssertFalse(
                            frames[first].intersects(frames[second]),
                            "Task buttons overlap at \(choice.title), \(width)pt")
                    }
                }
                try export(host, "navigation.\(choice.rawValue).\(Int(width))")
            }
        }
    }

    func testRenderedSettingsShowsTaskNavigationAndTheSelectedCard() async throws {
        let mounted = try mount(width: 720, height: 820)
        await AX.drain(mounted.host)
        let rendered = try ScarecrowRenderedText.read(
            mounted.host,
            customWords: ScarecrowSettingsSection.allCases.map(\.title) + ["Text size"])
        XCTAssertTrue(
            rendered.localizedCaseInsensitiveContains("Appearance"),
            "Rendered Settings must show the task selector; OCR: \(rendered)")
        XCTAssertTrue(
            rendered.localizedCaseInsensitiveContains("Text size"),
            "Rendered Settings must show the default Appearance card; OCR: \(rendered)")
        try export(mounted.host, "rendered.appearance")
    }
}

@MainActor
private final class SettingsNavigationBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var voiceNames: [String: String] = ["Synthetic Speaker": "Synthetic Speaker"]
    var people: [[String: Any]] = []
    var calls: [String] = []

    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(
        _ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?
    ) async throws {}

    func sendDocumentCommand(
        name: String, payload: [String: Any], requestID: String
    ) async throws -> ScarecrowRecordingDocumentResponse {
        calls.append(name)
        let action = payload["action"] as? String ?? ""
        let body: [String: Any]
        switch action {
        case "library":
            body = [
                "schema": "voice_library_v1", "enabled": true, "revision": 1,
                "remember_on": true, "names": voiceNames,
                "colors": [String: String](), "references": [String: Any](),
                "removed": [String: Any](),
            ]
        case "people_list":
            body = ["schema": "people_list_v1", "revision": 1, "people": people]
        default:
            return .init(
                requestID: requestID, command: name, ok: false, state: "idle",
                errorCode: "unavailable", error: "synthetic settings bridge")
        }
        return .init(
            requestID: requestID, command: name, ok: true, state: "idle", payload: body)
    }

    static func person(id: String, name: String) -> [String: Any] {
        [
            "person_id": id, "preferred_name": name, "aliases": [],
            "member_identities": ["known:\(name)"], "reference_count": 0,
            "suggestions_enabled": true, "can_undo": false, "revision": 1,
        ]
    }
}
