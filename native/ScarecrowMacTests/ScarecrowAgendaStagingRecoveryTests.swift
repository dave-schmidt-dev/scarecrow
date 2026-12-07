import Foundation
import XCTest
@testable import ScarecrowMac

/// Regression coverage for staged-agenda flush, stale recovery, and offline edits.
@MainActor
final class ScarecrowAgendaStagingRecoveryTests: XCTestCase {
    private func makeStagingDir() throws -> URL {
        let url = FileManager.default.temporaryDirectory
            .appendingPathComponent("scarecrow-agenda-staging-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        addTeardownBlock { try? FileManager.default.removeItem(at: url) }
        return url
    }

    private func capabilitiesEvent() -> ScarecrowBridgeEvent {
        ScarecrowBridgeEvent(
            name: "capabilities", state: nil, text: nil, source: nil, micLevel: nil, systemLevel: nil,
            elapsed: nil, decision: nil, capabilities: [ScarecrowBridgeFrameParser.agendaCapability]
        )
    }

    /// Builds a model; `leaseActive` holds the Start lease so the staged flush waits for the test.
    private func makeModel(
        bridge: AgendaTestBridge, stagingDirectory: URL? = nil, sessionID: String, leaseActive: Bool = false
    ) -> ScarecrowLocalRecorderViewModel {
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge, microphonePermission: CaptureFakePermission(), agendaStagingDirectory: stagingDirectory
        )
        model.agendaBusyRetryDelay = .milliseconds(1)
        model.connectionState = .connected
        model.runtimeState = .recording
        model.annotationSessionID = sessionID
        model.startLifecycleLeaseActive = leaseActive
        model.apply(event: capabilitiesEvent())
        return model
    }

    /// A model with `staged_1` persisted before Start, then relaunched into a recording.
    private func makeStagedModel(
        bridge: AgendaTestBridge, dir: URL, sessionID: String, leaseActive: Bool
    ) -> ScarecrowLocalRecorderViewModel {
        let seed = ScarecrowLocalRecorderViewModel(
            bridge: AgendaTestBridge(), microphonePermission: CaptureFakePermission(), agendaStagingDirectory: dir
        )
        XCTAssertNotNil(seed.addAgendaItem("Staged topic", priority: false, id: "staged_1"))
        return makeModel(bridge: bridge, stagingDirectory: dir, sessionID: sessionID, leaseActive: leaseActive)
    }

    private func item(_ id: String, _ text: String, priority: Bool = false) -> [String: Any] {
        ["id": id, "text": text, "priority": priority, "manual": NSNull(), "state": "not_started",
         "seconds": 0.0, "cited_count": 0, "evidence": [] as [Any]]
    }

    private func payload(sessionID: String, revision: Int, items: [[String: Any]]) -> [String: Any] {
        [
            "session_id": sessionID, "schema": 1, "revision": revision, "planned_end": NSNull(),
            "coverage": "off", "horizon_elapsed": 0.0, "current_item_id": NSNull(), "items": items,
            "wrap_up": ["reasons_fired": [] as [String], "uncovered": [] as [String], "horizon_lag_seconds": 0.0],
        ]
    }

    private func reply(_ call: AgendaTestBridge.DocumentCall, ok: Bool = true, code: String? = nil,
                       payload: [String: Any] = [:]) -> ScarecrowRecordingDocumentResponse {
        ScarecrowRecordingDocumentResponse(
            requestID: call.requestID, command: call.name, ok: ok, state: "recording",
            payload: payload, errorCode: code, error: code
        )
    }

    private func waitUntil(_ condition: @escaping () -> Bool) async throws {
        for _ in 0..<300 {
            if condition() { return }
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTFail("Timed out waiting for condition")
    }

    private func sentIDs(_ call: AgendaTestBridge.DocumentCall) -> [String] {
        let items = (call.payload["document"] as? [String: Any])?["items"] as? [[String: Any]] ?? []
        return items.compactMap { $0["id"] as? String }
    }

    private func agendaEvent(_ state: ScarecrowAgendaState?) -> ScarecrowBridgeEvent {
        ScarecrowBridgeEvent(
            name: "agenda", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil, agenda: state)
    }

    // (a) stale flush: server agenda wins, staged file removed, no error.
    func testStaleFlushAdoptsServerAgendaAndDeletesStagedFile() async throws {
        let dir = try makeStagingDir()
        let bridge = AgendaTestBridge()
        var modelRef: ScarecrowLocalRecorderViewModel?
        bridge.handlers = [
            { [self] call in reply(call, ok: false, code: "stale") },
            { [self] call in
                let state = ScarecrowAgendaState.decode(payload(
                    sessionID: "sess_a", revision: 2, items: [item("remote_1", "Remote topic")]))
                modelRef?.apply(event: agendaEvent(state))
                return reply(call, payload: ["ok": true, "revision": 2])
            },
        ]
        let model = makeStagedModel(bridge: bridge, dir: dir, sessionID: "sess_a", leaseActive: false)
        modelRef = model
        let fileURL = try XCTUnwrap(model.stagedAgendaFileURL)
        try await waitUntil { bridge.documentCalls.count == 2 && model.agenda?.items.map(\.id) == ["remote_1"] }

        XCTAssertEqual(bridge.documentCalls.map(\.name), ["agenda_set", "agenda_snapshot"])
        XCTAssertEqual(bridge.documentCalls[0].payload["expected_revision"] as? Int, 0)
        XCTAssertEqual(model.agendaServerState?.revision, 2)
        XCTAssertNil(model.stagedAgenda)
        XCTAssertFalse(FileManager.default.fileExists(atPath: fileURL.path))
        XCTAssertNil(model.agendaNotice)
        XCTAssertFalse(model.hasPendingAgendaMutation)
    }

    // Terminal non-stale flush failure tells the owner and keeps the items visible.
    func testTerminalFlushFailureSetsNoticeAndKeepsStagedItemsVisible() async throws {
        let dir = try makeStagingDir()
        let bridge = AgendaTestBridge()
        bridge.handlers = [{ [self] call in reply(call, ok: false, code: "internal") }]
        let model = makeStagedModel(bridge: bridge, dir: dir, sessionID: "sess_f", leaseActive: false)
        try await waitUntil { model.stagedAgendaFlushFailed }
        XCTAssertEqual(model.agendaNotice, ScarecrowLocalRecorderViewModel.agendaFlushFailedCopy)
        XCTAssertEqual(model.agenda?.items.map(\.id), ["staged_1"])
        XCTAssertTrue(FileManager.default.fileExists(atPath: try XCTUnwrap(model.stagedAgendaFileURL).path))
    }

    // (b) an edit before the staged flush must not replace the staged items.
    func testEditBeforeStagedFlushSendsStagedItemsPlusEdit() async throws {
        let dir = try makeStagingDir()
        let bridge = AgendaTestBridge()
        let model = makeStagedModel(bridge: bridge, dir: dir, sessionID: "sess_b", leaseActive: true)
        XCTAssertNotNil(model.addAgendaItem("Edit topic", id: "edit_1"))
        try await Task.sleep(for: .milliseconds(80))
        XCTAssertTrue(bridge.documentCalls.filter { $0.name == "agenda_set" }.isEmpty, "drain must wait for the flush")

        model.startLifecycleLeaseActive = false
        model.flushStagedAgenda()
        try await waitUntil { !model.hasPendingAgendaMutation && model.stagedAgenda == nil }

        let sets = bridge.documentCalls.filter { $0.name == "agenda_set" }
        XCTAssertEqual(sets.count, 1)
        XCTAssertEqual(sentIDs(sets[0]), ["staged_1", "edit_1"])
        XCTAssertEqual(model.agenda?.items.map(\.id), ["staged_1", "edit_1"])
        XCTAssertFalse(FileManager.default.fileExists(atPath: try XCTUnwrap(model.stagedAgendaFileURL).path))
    }

    // (b, in flight) an edit made while the flush awaits its ack is sent after it on top of staged items.
    func testEditDuringStagedFlushIsSentAfterAckOnTopOfStagedItems() async throws {
        let dir = try makeStagingDir()
        let bridge = AgendaTestBridge()
        var gate: CheckedContinuation<ScarecrowRecordingDocumentResponse, Never>?
        bridge.handlers = [{ _ in await withCheckedContinuation { gate = $0 } }]
        let model = makeStagedModel(bridge: bridge, dir: dir, sessionID: "sess_g", leaseActive: false)
        try await waitUntil { gate != nil }
        XCTAssertNotNil(model.addAgendaItem("Late edit", id: "late_1"))
        gate?.resume(returning: reply(
            AgendaTestBridge.DocumentCall(name: "agenda_set", payload: [:], requestID: "f"),
            payload: payload(sessionID: "sess_g", revision: 1, items: [item("staged_1", "Staged topic")])))
        try await waitUntil { bridge.documentCalls.count == 2 && !model.hasPendingAgendaMutation }
        XCTAssertEqual(bridge.documentCalls[1].payload["expected_revision"] as? Int, 1)
        XCTAssertEqual(sentIDs(bridge.documentCalls[1]), ["staged_1", "late_1"])
        XCTAssertEqual(model.agenda?.items.map(\.id), ["staged_1", "late_1"])
    }

    // (c) an edit made while disconnected during recording is sent after reconnect and survives.
    func testOfflineEditDuringRecordingIsSentAfterReconnect() async throws {
        let bridge = AgendaTestBridge()
        var modelRef: ScarecrowLocalRecorderViewModel?
        let model = makeModel(bridge: bridge, sessionID: "sess_c")
        modelRef = model
        try await waitUntil { bridge.documentCalls.contains { $0.name == "agenda_snapshot" } }
        bridge.documentCalls.removeAll()
        model.applyAgenda(try XCTUnwrap(ScarecrowAgendaState.decode(
            payload(sessionID: "sess_c", revision: 1, items: [item("item_1", "Server topic")]))))

        model.apply(connection: .disconnected)
        XCTAssertNotNil(model.addAgendaItem("Offline topic", id: "off_1"))
        XCTAssertEqual(model.pendingAgendaMutations.count, 1)
        XCTAssertTrue(bridge.documentCalls.isEmpty)

        bridge.handlers = [
            { [self] call in
                let state = ScarecrowAgendaState.decode(payload(
                    sessionID: "sess_c", revision: 1, items: [item("item_1", "Server topic")]))
                modelRef?.apply(event: agendaEvent(state))
                return reply(call, payload: ["ok": true, "revision": 1])
            },
            { [self] call in
                let ids = sentIDs(call)
                return reply(call, payload: payload(
                    sessionID: "sess_c", revision: 2, items: ids.map { item($0, $0) }))
            },
        ]
        model.apply(connection: .connected)
        model.apply(event: capabilitiesEvent())
        try await waitUntil { bridge.documentCalls.count == 2 && !model.hasPendingAgendaMutation }

        XCTAssertEqual(bridge.documentCalls.map(\.name), ["agenda_snapshot", "agenda_set"])
        XCTAssertEqual(bridge.documentCalls[1].payload["expected_revision"] as? Int, 1)
        XCTAssertEqual(sentIDs(bridge.documentCalls[1]), ["item_1", "off_1"])
        XCTAssertEqual(model.agenda?.items.map(\.id), ["item_1", "off_1"])
        XCTAssertNil(model.agendaNotice)
    }

    // (d) a priority toggle captured in the flushed document is not applied a second time.
    func testPriorityToggleBeforeFlushIsNotInvertedAfterAck() async throws {
        let dir = try makeStagingDir()
        let bridge = AgendaTestBridge()
        let model = makeStagedModel(bridge: bridge, dir: dir, sessionID: "sess_d", leaseActive: true)
        XCTAssertTrue(model.toggleAgendaItemPriority(id: "staged_1"))
        XCTAssertEqual(model.agenda?.items.first?.priority, true)

        model.startLifecycleLeaseActive = false
        model.flushStagedAgenda()
        try await waitUntil { !model.hasPendingAgendaMutation && model.stagedAgenda == nil }
        try await Task.sleep(for: .milliseconds(80))

        let sets = bridge.documentCalls.filter { $0.name == "agenda_set" }
        XCTAssertEqual(sets.count, 1, "the toggle rides in the flush and is not resent")
        let sent = ((sets[0].payload["document"] as? [String: Any])?["items"] as? [[String: Any]])?.first
        XCTAssertEqual(sent?["priority"] as? Bool, true)
        XCTAssertEqual(model.agenda?.items.first?.priority, true)
        XCTAssertEqual(model.agendaServerState?.items.first?.priority, true)
    }
}
