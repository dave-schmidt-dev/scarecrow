import AppKit
import SwiftUI
import XCTest
@testable import ScarecrowMac

/// Headless layout check of the Voices card (never ordered on screen).
@MainActor
final class ScarecrowVoicesRenderTests: XCTestCase {
    private typealias AX = ScarecrowHostingAccessibility
    private var windows: [NSWindow] = []

    override func tearDown() {
        for window in windows {
            window.contentView = nil
            window.close()
        }
        windows.removeAll()
        super.tearDown()
    }

    private func mount(
        bridge: VoicesBridge,
        capabilities: Set<String>
    ) async -> NSHostingView<AnyView> {
        let host = NSHostingView(rootView: AnyView(
            ScarecrowVoicesSettingsHost(bridge: bridge, capabilities: capabilities)))
        host.frame = NSRect(x: 0, y: 0, width: 720, height: 900)
        host.appearance = NSAppearance(named: .darkAqua)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless],
                              backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        windows.append(window)
        await AX.drain(host)
        return host
    }

    private func identifiers(in host: NSView) -> Set<String> {
        Set(AX.elements(in: host).compactMap {
            AX.value($0, "accessibilityIdentifier") as? String
        })
    }

    func testUnavailableCardRendersAtNormalAndNarrowWidths() throws {
        for width in [720, 380] {
            let view = ScarecrowVoicesSettingsHost(bridge: UnavailableBridge(), capabilities: [])
            let host = NSHostingView(rootView: view)
            host.frame = NSRect(x: 0, y: 0, width: width, height: 200)
            host.appearance = NSAppearance(named: .darkAqua)
            host.layoutSubtreeIfNeeded()
            XCTAssertGreaterThan(host.fittingSize.height, 0)
            XCTAssertLessThanOrEqual(host.fittingSize.width, CGFloat(width) + 1)
        }
    }

    func testMissingInputsHideActionsAndManagedPeopleOwnsTheNameField() async throws {
        _ = NSApplication.shared
        AX.enable(for: self)

        let legacy = await mount(
            bridge: VoicesBridge(),
            capabilities: [ScarecrowMacSettingsSibling.voices.requiredCapability])
        let legacyIDs = identifiers(in: legacy)
        XCTAssertTrue(legacyIDs.contains(ScarecrowVoicesID.name("S1")),
                      "The older capability keeps its editable voice name")
        XCTAssertTrue(legacyIDs.contains(ScarecrowVoicesID.color("S1")))
        XCTAssertTrue(legacyIDs.contains(ScarecrowVoicesID.reassign("S1")))
        XCTAssertFalse(legacyIDs.contains(ScarecrowVoicesID.play("S1")),
                       "Playback is omitted without a verified audio receipt")
        XCTAssertFalse(legacyIDs.contains(ScarecrowVoicesID.load("S1")),
                       "Audio loading is omitted without a recording source")
        XCTAssertFalse(legacyIDs.contains(ScarecrowVoicesID.importPreview),
                       "Import is omitted without historical names")
        XCTAssertTrue(legacyIDs.contains("scarecrow.voices.S1.audioUnavailable"),
                      "One message explains that the recording source is missing")
        XCTAssertFalse(legacyIDs.contains("scarecrow.voices.S1.loadReason"))
        XCTAssertFalse(legacyIDs.contains("scarecrow.voices.S1.playReason"),
                       "Missing audio does not produce duplicate availability messages")

        let foundNameField = await AX.element(ScarecrowVoicesID.name("S1"), in: legacy)
        let nameField = try XCTUnwrap(foundNameField)
        XCTAssertTrue(AX.setValue("Ada draft", on: nameField, in: legacy))
        await AX.drain(legacy)
        XCTAssertTrue(identifiers(in: legacy).contains("scarecrow.voices.S1.unsaved"),
                      "An edited legacy name shows an unsaved marker")

        let managedBridge = VoicesBridge()
        managedBridge.peopleRows = [[
            "person_id": "person-ada", "preferred_name": "Ada", "aliases": [],
            "member_identities": ["S1"], "reference_count": 1,
            "suggestions_enabled": true, "can_undo": false, "revision": 1,
        ]]
        let managed = await mount(
            bridge: managedBridge,
            capabilities: [ScarecrowMacSettingsSibling.voices.requiredCapability,
                           ScarecrowPeopleCapability.name])
        let managedIDs = identifiers(in: managed)
        XCTAssertTrue(managedIDs.contains(ScarecrowPeopleID.preferredName("person-ada")),
                      "The managed People editor owns the person's name")
        XCTAssertFalse(managedIDs.contains(ScarecrowVoicesID.name("S1")),
                       "Managed People does not show a second editable name")
        XCTAssertTrue(managedIDs.contains(ScarecrowVoicesID.color("S1")),
                      "Voice color remains available")
        XCTAssertTrue(managedIDs.contains(ScarecrowVoicesID.reassign("S1")),
                      "Reference movement remains available")
    }

    func testMergePreviewShowsNameAndBothReferenceCountsAtNormalAndNarrowWidths() async throws {
        let client = ScarecrowVoiceClient(transport: PeopleMergeRenderBridge())
        let model = ScarecrowPeopleViewModel(client: client)
        await model.refresh()
        model.selectedSourcePersonID = "person-sam"
        model.selectedTargetPersonID = "person-avery"
        await model.requestMergePreview()
        XCTAssertNotNil(model.mergePreview)

        for width in [720, 380] {
            let height = 1400
            let view = ScrollView {
                ScarecrowPeopleSectionView(model: model)
                    .padding(12)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
            .frame(width: CGFloat(width), height: CGFloat(height))
            .environment(\.colorScheme, .dark)
            let host = NSHostingView(rootView: view)
            host.frame = NSRect(x: 0, y: 0, width: width, height: height)
            host.appearance = NSAppearance(named: .darkAqua)
            host.layoutSubtreeIfNeeded()

            let text = try ScarecrowRenderedText.read(host)
            XCTAssertTrue(text.contains("Avery Chen"), "the chosen name must stay visible at width \(width)")
            XCTAssertTrue(text.contains("Sam Patel"), "the previous name must stay visible at width \(width)")
            XCTAssertTrue(text.contains("4 references"), "source reference count must stay visible at width \(width)")
            XCTAssertTrue(text.contains("3 references"), "target reference count must stay visible at width \(width)")
            XCTAssertTrue(text.contains("active"), "the first reference status must render at width \(width); OCR: \(text)")
            XCTAssertTrue(text.contains("pending"), "the second reference status must render at width \(width); OCR: \(text)")
            XCTAssertTrue(text.contains("Combined References: 7"))
        }
    }
}

@MainActor
private final class PeopleMergeRenderBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?

    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(
        _ request: ScarecrowBridgeDecisionRequest,
        value: String,
        accepted: Bool,
        note: String?
    ) async throws {}

    func sendDocumentCommand(
        name: String,
        payload: [String: Any],
        requestID: String
    ) async throws -> ScarecrowRecordingDocumentResponse {
        let action = payload["action"] as? String
        let response: [String: Any]
        if action == "people_list" {
            response = [
                "schema": "people_list_v1",
                "revision": 1,
                "people": [
                    person("person-sam", "Sam Patel", ["known:Sam Patel"], 4),
                    person("person-avery", "Avery Chen", ["known:Avery Chen"], 3),
                ],
            ]
        } else if action == "people_preview" {
            response = [
                "schema": "people_preview_v1",
                "source_person_id": "person-sam",
                "target_person_id": "person-avery",
                "proposed_preferred_name": "Avery Chen",
                "proposed_aliases": ["Sam Patel"],
                "proposed_member_identities": ["known:Sam Patel", "known:Avery Chen"],
                "proposed_reference_count": 7,
                "proposed_suggestions_enabled": true,
                "source_summary": [
                    "preferred_name": "Sam Patel",
                    "member_identities": ["known:Sam Patel"],
                    "reference_count": 4,
                    "suggestions_enabled": true,
                    "references": [[
                        "source": "known_speakers",
                        "member_id": "Sam Patel",
                        "status": "pending",
                        "reference_id": "ref-sam",
                        "reference_count": 4,
                    ]],
                ],
                "target_summary": [
                    "preferred_name": "Avery Chen",
                    "member_identities": ["known:Avery Chen"],
                    "reference_count": 3,
                    "suggestions_enabled": true,
                    "references": [[
                        "source": "voice_references",
                        "member_id": "Avery Chen",
                        "status": "active",
                        "reference_id": "ref-avery",
                        "reference_count": 3,
                    ]],
                ],
                "preview_digest": String(repeating: "a", count: 64),
            ]
        } else {
            return .init(
                requestID: requestID,
                command: name,
                ok: false,
                state: "idle",
                errorCode: "unavailable",
                error: "unsupported synthetic preview action"
            )
        }
        let data = try JSONSerialization.data(withJSONObject: response)
        return .init(requestID: requestID, command: name, ok: true, state: "idle", payloadData: data)
    }

    private func person(_ id: String, _ name: String, _ members: [String], _ references: Int) -> [String: Any] {
        [
            "person_id": id,
            "preferred_name": name,
            "aliases": [],
            "member_identities": members,
            "reference_count": references,
            "suggestions_enabled": true,
            "can_undo": false,
            "revision": 1,
        ]
    }
}

@MainActor
private final class UnavailableBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {}
    func sendDocumentCommand(name: String, payload: [String: Any], requestID: String) async throws -> ScarecrowRecordingDocumentResponse {
        .init(requestID: requestID, command: name, ok: false, state: "idle", errorCode: "unavailable", error: "unavailable")
    }
}
