import AppKit
import SwiftUI
import XCTest
@testable import ScarecrowMac

@MainActor
private final class AgendaRenderBridge: ScarecrowBridgeServing {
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
        ScarecrowRecordingDocumentResponse(
            requestID: requestID,
            command: name,
            ok: true,
            state: "recording",
            payloadData: Data()
        )
    }
}

private final class AgendaRenderPermission: ScarecrowMacMicrophonePermissionProviding {
    var recordingPermission: ScarecrowMacMicrophonePermissionState { .allowed }
    func requestRecordingPermission() async -> Bool { true }
}

@MainActor
private struct AgendaPanelHostFixture: View {
    @ObservedObject var model: ScarecrowLocalRecorderViewModel
    let width: CGFloat
    let collapsed: Bool
    var trailingPaneRawValue: Binding<String>? = nil
    @FocusState private var focusTarget: ScarecrowMacContentView.CaptureFocusTarget?

    var body: some View {
        ScarecrowLiveSummaryPanel(
            model: model,
            width: width,
            isCollapsed: collapsed,
            maximumWidth: 520,
            storedWidth: .constant(Double(width)),
            captureFocusTarget: $focusTarget,
            trailingPaneRawValue: trailingPaneRawValue,
            onToggle: {}
        )
        .background(Color.scarecrowBackground)
    }
}

@MainActor
final class ScarecrowAgendaPanelRenderTests: XCTestCase {
    private func makeModel(
        recording: Bool = true,
        sessionID: String? = "sess_render"
    ) -> ScarecrowLocalRecorderViewModel {
        let model = ScarecrowLocalRecorderViewModel(
            bridge: AgendaRenderBridge(),
            microphonePermission: AgendaRenderPermission(),
            agendaStagingDirectory: nil
        )
        model.connectionState = .connected
        if recording {
            model.runtimeState = .recording
            if let sessionID { model.annotationSessionID = sessionID }
        }
        return model
    }

    private func mount<V: View>(
        _ view: V,
        width: CGFloat = 320,
        height: CGFloat = 520
    ) -> (host: NSHostingView<AnyView>, window: NSWindow) {
        let host = NSHostingView(rootView: AnyView(view))
        host.frame = NSRect(x: 0, y: 0, width: width, height: height)
        host.appearance = NSAppearance(named: .darkAqua)
        let window = NSWindow(
            contentRect: host.bounds,
            styleMask: [.borderless],
            backing: .buffered,
            defer: false
        )
        window.isReleasedWhenClosed = false
        window.contentView = host
        return (host, window)
    }

    private func requireElement(
        _ identifier: String,
        in host: NSView,
        timeout: TimeInterval = 5
    ) async throws -> NSObject {
        let found = await ScarecrowHostingAccessibility.element(identifier, in: host, timeout: timeout)
        return try XCTUnwrap(found, "\(identifier) must be in the accessibility tree")
    }

    private func makeAgendaState(
        sessionID: String = "sess_render",
        coverage: String = "on",
        horizonElapsed: Double = 140,
        currentItemID: String? = "item_1",
        items: [[String: Any]]
    ) throws -> ScarecrowAgendaState {
        let payload: [String: Any] = [
            "session_id": sessionID,
            "schema": 1,
            "revision": 2,
            "planned_end": 1800.0,
            "coverage": coverage,
            "horizon_elapsed": horizonElapsed,
            "current_item_id": currentItemID as Any? ?? NSNull(),
            "items": items,
            "wrap_up": [
                "reasons_fired": [] as [String],
                "uncovered": [] as [String],
                "horizon_lag_seconds": 0.0,
            ],
        ]
        return try XCTUnwrap(ScarecrowAgendaState.decode(payload))
    }

    func testAgendaHeaderShowsSwitchHidesUpdatedLabelAndHasNoSecondAgendaTitle() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let model = makeModel()
        model.liveSummary = ScarecrowLiveSummary(
            sessionID: "sess_render",
            revision: 2,
            updatedAt: Date().addingTimeInterval(-30),
            overview: "Synthetic summary"
        )
        let (host, window) = mount(
            AgendaPanelHostFixture(
                model: model,
                width: 320,
                collapsed: false,
                trailingPaneRawValue: .constant(ScarecrowTrailingPane.agenda.rawValue)
            )
        )
        defer { window.contentView = nil; window.close(); model.disconnect() }
        await ScarecrowHostingAccessibility.drain(host)

        _ = try await requireElement("scarecrow.trailingPane.summary", in: host)
        _ = try await requireElement("scarecrow.trailingPane.agenda", in: host)

        let strings = ScarecrowCaptureAXText.strings(in: host)
        XCTAssertEqual(strings.filter { $0 == "Agenda" }.count, 1, "Switch label only; no second Agenda title")
        XCTAssertFalse(strings.contains { $0.contains("Updated") })

        let toggle = try await requireElement("scarecrow.liveSummary.toggle", in: host)
        XCTAssertEqual(
            ScarecrowHostingAccessibility.value(toggle, "accessibilityLabel") as? String,
            "Hide agenda"
        )

        let (collapsedHost, collapsedWindow) = mount(
            AgendaPanelHostFixture(
                model: model,
                width: ScarecrowMacContentView.liveSummaryRailWidth,
                collapsed: true,
                trailingPaneRawValue: .constant(ScarecrowTrailingPane.agenda.rawValue)
            ),
            width: ScarecrowMacContentView.liveSummaryRailWidth
        )
        defer { collapsedWindow.contentView = nil; collapsedWindow.close() }
        await ScarecrowHostingAccessibility.drain(collapsedHost)

        let collapsedToggle = try await requireElement("scarecrow.liveSummary.toggle", in: collapsedHost)
        XCTAssertEqual(
            ScarecrowHostingAccessibility.value(collapsedToggle, "accessibilityLabel") as? String,
            "Show agenda"
        )
    }

    func testTrailingPaneSelectionPersistsUnderScarecrowMacTrailingPaneAcrossRecreation() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let suite = "ScarecrowAgendaPane.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer { ScarecrowTestSuite.remove(defaults, suite: suite) }

        let model = makeModel()
        let first = mount(
            AgendaPanelHostFixture(model: model, width: 320, collapsed: false)
                .defaultAppStorage(defaults)
        )
        await ScarecrowHostingAccessibility.drain(first.host)

        let agendaButton = try await requireElement("scarecrow.trailingPane.agenda", in: first.host)
        XCTAssertEqual(ScarecrowHostingAccessibility.performPress(agendaButton), true)
        await ScarecrowHostingAccessibility.drain(first.host)
        XCTAssertEqual(defaults.string(forKey: ScarecrowTrailingPane.storageKey), "agenda")
        first.window.contentView = nil
        first.window.close()

        let recreated = mount(
            AgendaPanelHostFixture(model: model, width: 320, collapsed: false)
                .defaultAppStorage(defaults)
        )
        defer { recreated.window.contentView = nil; recreated.window.close(); model.disconnect() }
        await ScarecrowHostingAccessibility.drain(recreated.host)

        _ = try await requireElement("scarecrow.agenda.addField", in: recreated.host)
    }

    func testDiscussedPriorityRowWith240SecondsRendersStateIconPriorityAndAboutFourMin() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let model = makeModel()
        let liveUpdate = try ScarecrowLiveUpdate.decode([
            "kind": "delta",
            "recording_id": "rec-agenda",
            "address": "sess_render",
            "seq": 1,
            "generation": 0,
            "count": 1,
            "prefix_digest": "p1",
            "base_count": 0,
            "base_prefix_digest": "p0",
            "status": "accepted",
            "suppressed": [] as [Any],
            "delta": [
                "base_projection_digest": NSNull(),
                "projection_digest": "d1",
                "changed": [[
                    "entry_id": "e002",
                    "entry_type": "transcript",
                    "text": "Synthetic matched line from transcript",
                    "source": "mic",
                    "elapsed": 20.0,
                    "is_deleted": false,
                ]],
                "removed": [] as [String],
                "truncated": false,
            ] as [String: Any],
        ])
        model.apply(event: ScarecrowBridgeEvent(
            name: "recording_live", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil, liveUpdate: liveUpdate
        ))

        model.applyAgenda(try makeAgendaState(
            coverage: "on",
            horizonElapsed: 140,
            currentItemID: "item_1",
            items: [[
                "id": "item_1",
                "text": "Synthetic budget review",
                "priority": true,
                "manual": NSNull(),
                "state": "discussed",
                "seconds": 240.0,
                "cited_count": 2,
                "evidence": [
                    ["entry_id": "e002", "elapsed": 20.0],
                    ["entry_id": "e999", "elapsed": 75.0],
                ],
            ]]
        ))

        let (host, window) = mount(
            ScarecrowAgendaPanel(model: model)
                .background(Color.scarecrowSurface)
        )
        defer { window.contentView = nil; window.close(); model.disconnect() }
        await ScarecrowHostingAccessibility.drain(host)

        let stateControl = try await requireElement("scarecrow.agenda.row.item_1.state", in: host)
        XCTAssertEqual(
            ScarecrowHostingAccessibility.value(stateControl, "accessibilityLabel") as? String,
            "Discussed"
        )
        let priority = try await requireElement("scarecrow.agenda.row.item_1.priority", in: host)
        XCTAssertEqual(
            ScarecrowHostingAccessibility.value(priority, "accessibilityValue") as? String,
            "On"
        )

        let strings = ScarecrowCaptureAXText.strings(in: host)
        XCTAssertTrue(strings.contains("about 4 min"), "Expected 'about 4 min' in \(strings)")
        XCTAssertTrue(strings.contains("Checked through 2:20"), "Expected 'Checked through 2:20' in \(strings)")

        let toggle = try await requireElement("scarecrow.agenda.row.item_1.evidenceToggle", in: host)
        XCTAssertEqual(ScarecrowHostingAccessibility.performPress(toggle), true)
        await ScarecrowHostingAccessibility.drain(host)

        let expandedStrings = ScarecrowCaptureAXText.strings(in: host).joined(separator: " ")
        XCTAssertTrue(expandedStrings.contains("0:20"))
        XCTAssertTrue(expandedStrings.contains("Synthetic matched line from transcript"))
        XCTAssertTrue(expandedStrings.contains("1:15"))
    }

    func testCoverageOffAndUnavailableShowCheckboxOnlyAndHideTimesAndFooter() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        for mode in ["off", "unavailable"] {
            let model = makeModel()
            model.applyAgenda(try makeAgendaState(
                coverage: mode,
                horizonElapsed: 140,
                currentItemID: "item_1",
                items: [[
                    "id": "item_1",
                    "text": "Synthetic topic for \(mode)",
                    "priority": true,
                    "manual": NSNull(),
                    "state": "discussed",
                    "seconds": 240.0,
                    "cited_count": 1,
                    "evidence": [["entry_id": "e002", "elapsed": 20.0]],
                ]]
            ))

            let (host, window) = mount(
                ScarecrowAgendaPanel(model: model)
                    .background(Color.scarecrowSurface)
            )
            defer { window.contentView = nil; window.close(); model.disconnect() }
            await ScarecrowHostingAccessibility.drain(host)

            _ = try await requireElement("scarecrow.agenda.row.item_1.checkbox", in: host)
            let stateElement = await ScarecrowHostingAccessibility.element(
                "scarecrow.agenda.row.item_1.state", in: host, timeout: 0.2
            )
            XCTAssertNil(stateElement)
            let evidenceToggle = await ScarecrowHostingAccessibility.element(
                "scarecrow.agenda.row.item_1.evidenceToggle", in: host, timeout: 0.2
            )
            XCTAssertNil(evidenceToggle)
            let footer = await ScarecrowHostingAccessibility.element(
                "scarecrow.agenda.footer", in: host, timeout: 0.2
            )
            XCTAssertNil(footer)

            let strings = ScarecrowCaptureAXText.strings(in: host).joined(separator: " ")
            XCTAssertFalse(strings.contains("about 4 min"))
            XCTAssertFalse(strings.contains("Checked through"))
        }
    }

    func testMinimum260PointWidthContainsAddFieldAndRowPriorityToggleWithinBounds() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let model = makeModel()
        model.applyAgenda(try makeAgendaState(
            coverage: "on",
            horizonElapsed: 95,
            currentItemID: "item_1",
            items: [[
                "id": "item_1",
                "text": "Synthetic minimum width topic",
                "priority": false,
                "manual": NSNull(),
                "state": "mentioned",
                "seconds": 90.0,
                "cited_count": 1,
                "evidence": [],
            ]]
        ))

        let width = ScarecrowMacContentView.liveSummaryMinimumWidth
        let (host, window) = mount(
            AgendaPanelHostFixture(
                model: model,
                width: width,
                collapsed: false,
                trailingPaneRawValue: .constant(ScarecrowTrailingPane.agenda.rawValue)
            ),
            width: width
        )
        defer { window.contentView = nil; window.close(); model.disconnect() }
        await ScarecrowHostingAccessibility.drain(host)

        let bitmap = try XCTUnwrap(host.bitmapImageRepForCachingDisplay(in: host.bounds))
        host.cacheDisplay(in: host.bounds, to: bitmap)
        if let png = bitmap.representation(using: .png, properties: [:]) {
            let attachment = XCTAttachment(data: png, uniformTypeIdentifier: "public.png")
            attachment.name = "agenda-panel-260pt"
            attachment.lifetime = .keepAlways
            add(attachment)
        }

        let addField = try await requireElement("scarecrow.agenda.addField", in: host)
        let addFrame = try XCTUnwrap(ScarecrowHostingAccessibility.frame(of: addField, in: host))
        XCTAssertGreaterThan(addFrame.width, 40)
        XCTAssertGreaterThanOrEqual(addFrame.minX, -1)
        XCTAssertLessThanOrEqual(addFrame.maxX, width + 1)

        let priority = try await requireElement("scarecrow.agenda.row.item_1.priority", in: host)
        let priorityFrame = try XCTUnwrap(ScarecrowHostingAccessibility.frame(of: priority, in: host))
        XCTAssertGreaterThan(priorityFrame.width, 16)
        XCTAssertGreaterThanOrEqual(priorityFrame.minX, -1)
        XCTAssertLessThanOrEqual(priorityFrame.maxX, width + 1)
    }

    func testPreStartStagedEditingRemoveUndoAndEndsAtPopover() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let model = makeModel(recording: false, sessionID: nil)
        XCTAssertTrue(model.canEditAgenda)
        XCTAssertNotNil(model.addAgendaItem("Staged topic", priority: false, id: "s1"))

        let (host, window) = mount(
            ScarecrowAgendaPanel(model: model)
                .background(Color.scarecrowSurface)
        )
        defer { window.contentView = nil; window.close(); model.disconnect() }
        await ScarecrowHostingAccessibility.drain(host)

        _ = try await requireElement("scarecrow.agenda.row.s1", in: host)

        XCTAssertTrue(model.removeAgendaItem(id: "s1"))
        await ScarecrowHostingAccessibility.drain(host)

        let undoButton = try await requireElement("scarecrow.agenda.undoRemove", in: host)
        XCTAssertEqual(ScarecrowHostingAccessibility.performPress(undoButton), true)
        await ScarecrowHostingAccessibility.drain(host)
        XCTAssertEqual(model.agenda?.items.map(\.id), ["s1"])

        let popover = mount(
            ScarecrowAgendaEndsAtPopover(model: model, isPresented: .constant(true)),
            width: 260,
            height: 220
        )
        defer { popover.window.contentView = nil; popover.window.close() }
        await ScarecrowHostingAccessibility.drain(popover.host)

        let saveButton = try await requireElement("scarecrow.agenda.endsAt.save", in: popover.host)
        XCTAssertEqual(ScarecrowHostingAccessibility.performPress(saveButton), true)
        await ScarecrowHostingAccessibility.drain(popover.host)
        XCTAssertNotNil(model.agenda?.plannedEnd)

        let clearButton = try await requireElement("scarecrow.agenda.endsAt.clear", in: popover.host)
        XCTAssertEqual(ScarecrowHostingAccessibility.performPress(clearButton), true)
        await ScarecrowHostingAccessibility.drain(popover.host)
        XCTAssertNil(model.agenda?.plannedEnd)
    }
}
