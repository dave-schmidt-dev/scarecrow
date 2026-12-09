import Foundation
import XCTest
@testable import ScarecrowMac

@MainActor
final class AgendaTestBridge: ScarecrowBridgeServing {
    struct DocumentCall {
        let name: String
        let payload: [String: Any]
        let requestID: String
    }

    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    var documentCalls: [DocumentCall] = []
    var handlers: [@MainActor (DocumentCall) async throws -> ScarecrowRecordingDocumentResponse] = []

    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {}

    func sendDocumentCommand(
        name: String,
        payload: [String: Any],
        requestID: String
    ) async throws -> ScarecrowRecordingDocumentResponse {
        let call = DocumentCall(name: name, payload: payload, requestID: requestID)
        documentCalls.append(call)
        if !handlers.isEmpty {
            let handler = handlers.removeFirst()
            return try await handler(call)
        }
        return ScarecrowRecordingDocumentResponse(
            requestID: requestID, command: name, ok: true, state: "recording",
            payloadData: Data(), errorCode: nil, error: nil
        )
    }
}

@MainActor
final class ScarecrowAgendaModelTests: XCTestCase {
    private func makeStagingDir() throws -> URL {
        let url = FileManager.default.temporaryDirectory
            .appendingPathComponent("scarecrow-agenda-test-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        addTeardownBlock { try? FileManager.default.removeItem(at: url) }
        return url
    }

    private func makeModel(
        bridge: AgendaTestBridge = AgendaTestBridge(),
        stagingDirectory: URL? = nil,
        connected: Bool = true,
        recording: Bool = true,
        sessionID: String? = "sess_1",
        capabilities: Set<String> = [ScarecrowBridgeFrameParser.agendaCapability]
    ) -> ScarecrowLocalRecorderViewModel {
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge, microphonePermission: CaptureFakePermission(), agendaStagingDirectory: stagingDirectory
        )
        model.agendaBusyRetryDelay = .milliseconds(1)
        if connected { model.connectionState = .connected }
        if recording { model.runtimeState = .recording }
        if let sessionID { model.annotationSessionID = sessionID }
        if !capabilities.isEmpty {
            model.apply(event: ScarecrowBridgeEvent(
                name: "capabilities", state: nil, text: nil, source: nil,
                micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil, capabilities: capabilities
            ))
        }
        return model
    }

    private func sampleEventPayload(
        sessionID: String = "sess_1",
        revision: Int = 1,
        items: [[String: Any]]? = nil,
        coverage: String = "off",
        horizonElapsed: Double = 0,
        currentItemID: String? = nil,
        reasonsFired: [String] = [],
        uncovered: [String] = []
    ) -> [String: Any] {
        let resolvedItems = items ?? [[
            "id": "item_1", "text": "Synthetic topic one", "priority": true,
            "manual": NSNull(), "state": "not_started",
            "seconds": 0.0, "cited_count": 0, "evidence": [] as [Any],
        ]]
        return [
            "session_id": sessionID, "schema": 1, "revision": revision, "planned_end": 1800.0,
            "coverage": coverage, "horizon_elapsed": horizonElapsed,
            "current_item_id": currentItemID as Any? ?? NSNull(),
            "items": resolvedItems,
            "wrap_up": ["reasons_fired": reasonsFired, "uncovered": uncovered, "horizon_lag_seconds": 0.0],
        ]
    }

    private func settleInitialSnapshot(_ bridge: AgendaTestBridge) async throws {
        try await waitUntil { bridge.documentCalls.contains { $0.name == "agenda_snapshot" } }
        bridge.documentCalls.removeAll()
    }

    // MARK: - Decode & Caps

    func testDecodeEventV1FixturePreservesOrderAndFields() throws {
        let fixtureURL = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
            .appendingPathComponent("tests/fixtures/agenda/event_v1.json")
        let state = try XCTUnwrap(ScarecrowAgendaState.decode(try Data(contentsOf: fixtureURL)))

        XCTAssertEqual(state.sessionID, "/tmp/scarecrow-synthetic/2026-12-07_09-00-00")
        XCTAssertEqual(state.schema, 1)
        XCTAssertEqual(state.revision, 3)
        XCTAssertEqual(state.plannedEnd, 1800.0)
        XCTAssertEqual(state.coverage, .off)
        XCTAssertEqual(state.horizonElapsed, 140.0)
        XCTAssertEqual(state.currentItemID, "item_2")
        XCTAssertEqual(state.items.map(\.id), ["item_1", "item_2", "item_3", "item_4"])
        XCTAssertEqual(state.items[0].priority, true)
        XCTAssertNil(state.items[0].manual)
        XCTAssertEqual(state.items[2].manual, .done)
        XCTAssertEqual(state.items[3].manual, .open)
        XCTAssertEqual(state.coverage(for: "item_1").state, .discussed)
        XCTAssertEqual(state.coverage(for: "item_1").citedCount, 6)
        XCTAssertEqual(state.coverage(for: "item_1").evidence.count, 5)
        XCTAssertEqual(state.coverage(for: "item_2").state, .mentioned)
        XCTAssertEqual(state.coverage(for: "item_2").seconds, 6.5)
        XCTAssertEqual(state.wrapUp.reasonsFired, ["lead_window"])
        XCTAssertEqual(state.wrapUp.uncovered, ["item_2"])
        XCTAssertEqual(state.wrapUp.horizonLagSeconds, 15.0)
    }

    /// Every case in `tests/fixtures/agenda_uncovered_priority_cases.json` also runs through
    /// `agenda.uncovered_priority` in `tests/test_agenda_priority_fixture.py`.
    func testUncoveredPriorityMatchesTheSharedFixture() throws {
        let fixtureURL = URL(fileURLWithPath: #filePath)
            .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
            .appendingPathComponent("tests/fixtures/agenda_uncovered_priority_cases.json")
        let cases = try XCTUnwrap(
            JSONSerialization.jsonObject(with: Data(contentsOf: fixtureURL)) as? [[String: Any]])
        XCTAssertFalse(cases.isEmpty)
        for fixture in cases {
            let label = fixture["name"] as? String ?? "unnamed"
            let rawItems = try XCTUnwrap((fixture["document"] as? [String: Any])?["items"] as? [[String: Any]], label)
            let items = try rawItems.map { try XCTUnwrap(ScarecrowAgendaItem.decode($0), label) }
            var coverage: [String: ScarecrowAgendaItemCoverage] = [:]
            for (id, raw) in try XCTUnwrap(fixture["states"] as? [String: Any], label) {
                let name = (raw as? String) ?? (raw as? [String: Any])?["state"] as? String
                let state: ScarecrowAgendaItemState = name == "discussed" ? .discussed
                    : name == "mentioned" ? .mentioned : .notStarted
                coverage[id] = ScarecrowAgendaItemCoverage(state: state)
            }
            XCTAssertEqual(
                ScarecrowAgendaDocument(items: items).uncoveredPriorityIDs(itemCoverage: coverage),
                fixture["expected"] as? [String], label)
        }
    }

    func testDecodeRejectsCapViolationsAndInvalidTypes() {
        let base = sampleEventPayload()
        XCTAssertNotNil(ScarecrowAgendaState.decode(base))

        var tooManyItems = base
        tooManyItems["items"] = (0...ScarecrowAgendaState.maxItems).map { idx in
            [
                "id": "i\(idx)", "text": "Topic \(idx)", "priority": false, "manual": NSNull(),
                "state": "not_started", "seconds": 0.0, "cited_count": 0, "evidence": [] as [Any],
            ] as [String: Any]
        }
        XCTAssertNil(ScarecrowAgendaState.decode(tooManyItems))

        var overlongText = base
        overlongText["items"] = [[
            "id": "i1", "text": String(repeating: "x", count: ScarecrowAgendaState.maxTextCharacters + 1),
            "priority": false, "manual": NSNull(), "state": "not_started",
            "seconds": 0.0, "cited_count": 0, "evidence": [] as [Any],
        ]]
        XCTAssertNil(ScarecrowAgendaState.decode(overlongText))

        var overlongID = base
        overlongID["items"] = [[
            "id": String(repeating: "a", count: ScarecrowAgendaState.maxIDCharacters + 1),
            "text": "Valid", "priority": false, "manual": NSNull(),
            "state": "not_started", "seconds": 0.0, "cited_count": 0, "evidence": [] as [Any],
        ]]
        XCTAssertNil(ScarecrowAgendaState.decode(overlongID))

        var tooManyEvidence = base
        tooManyEvidence["items"] = [[
            "id": "i1", "text": "Valid", "priority": false, "manual": NSNull(),
            "state": "not_started", "seconds": 0.0, "cited_count": 6,
            "evidence": (0...ScarecrowAgendaState.maxEvidenceItems).map { ["entry_id": "e\($0)", "elapsed": Double($0)] },
        ]]
        XCTAssertNil(ScarecrowAgendaState.decode(tooManyEvidence))

        var tooManyReasons = base
        tooManyReasons["wrap_up"] = [
            "reasons_fired": (0...ScarecrowAgendaState.maxReasons).map { "r\($0)" },
            "uncovered": [] as [String], "horizon_lag_seconds": 0.0,
        ]
        XCTAssertNil(ScarecrowAgendaState.decode(tooManyReasons))

        var boolRevision = base
        boolRevision["revision"] = true
        XCTAssertNil(ScarecrowAgendaState.decode(boolRevision))

        var badSchema = base
        badSchema["schema"] = 2
        XCTAssertNil(ScarecrowAgendaState.decode(badSchema))

        var duplicateIDs = base
        let item = [
            "id": "dup", "text": "One", "priority": false, "manual": NSNull(),
            "state": "not_started", "seconds": 0.0, "cited_count": 0, "evidence": [] as [Any],
        ] as [String: Any]
        duplicateIDs["items"] = [item, item]
        XCTAssertNil(ScarecrowAgendaState.decode(duplicateIDs))
    }

    // MARK: - Session Scoping & Revisions

    func testSessionScopingDropsForeignEventsAndResetsRevisionAcrossSessions() throws {
        let model = makeModel(sessionID: "session_A")
        let rev7 = try XCTUnwrap(ScarecrowAgendaState.decode(sampleEventPayload(sessionID: "session_A", revision: 7)))
        model.applyAgenda(rev7)
        XCTAssertEqual(model.agenda?.revision, 7)

        let foreign = try XCTUnwrap(ScarecrowAgendaState.decode(sampleEventPayload(sessionID: "session_B", revision: 99)))
        model.applyAgenda(foreign)
        XCTAssertEqual(model.agenda?.sessionID, "session_A")
        XCTAssertEqual(model.agenda?.revision, 7)

        let olderSame = try XCTUnwrap(ScarecrowAgendaState.decode(
            sampleEventPayload(sessionID: "session_A", revision: 6, coverage: "on", horizonElapsed: 55)
        ))
        model.applyAgenda(olderSame)
        XCTAssertEqual(model.agenda, rev7)

        model.annotationSessionID = "session_B"
        let newSessionRev1 = try XCTUnwrap(ScarecrowAgendaState.decode(sampleEventPayload(sessionID: "session_B", revision: 1)))
        model.applyAgenda(newSessionRev1)
        XCTAssertEqual(model.agenda?.sessionID, "session_B")
        XCTAssertEqual(model.agenda?.revision, 1)
    }

    private func waitUntil(_ condition: @escaping () -> Bool) async throws {
        for _ in 0..<200 {
            if condition() { return }
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTFail("Timed out waiting for condition")
    }

    func testStartResetsPriorAgendaStateAndPendingMutations() async throws {
        let bridge = AgendaTestBridge()
        let model = makeModel(bridge: bridge, sessionID: "old_session")
        try await settleInitialSnapshot(bridge)

        var gate: CheckedContinuation<ScarecrowRecordingDocumentResponse, Never>?
        bridge.handlers = [{ _ in await withCheckedContinuation { gate = $0 } }]

        model.applyAgenda(try XCTUnwrap(ScarecrowAgendaState.decode(sampleEventPayload(sessionID: "old_session", revision: 4))))
        XCTAssertNotNil(model.addAgendaItem("Pending before start", id: "pending_1"))
        try await waitUntil { gate != nil }
        XCTAssertTrue(model.hasPendingAgendaMutation)

        model.runtimeState = .idle
        model.prepareAgendaForStart()
        XCTAssertNil(model.agenda)
        XCTAssertFalse(model.hasPendingAgendaMutation)

        gate?.resume(returning: ScarecrowRecordingDocumentResponse(
            requestID: "done", command: "agenda_set", ok: true, state: "idle", payloadData: Data()
        ))
        try await Task.sleep(for: .milliseconds(20))
        XCTAssertNil(model.agenda)
    }

    // MARK: - Pending Mutation & Coverage Merge

    func testPendingMutationPreservesLocalItemsWhileUpdatingCoverageAndWrapUp() async throws {
        let bridge = AgendaTestBridge()
        let model = makeModel(bridge: bridge, sessionID: "sess_1")
        try await settleInitialSnapshot(bridge)

        var gate: CheckedContinuation<ScarecrowRecordingDocumentResponse, Never>?
        bridge.handlers = [{ _ in await withCheckedContinuation { gate = $0 } }]

        model.applyAgenda(try XCTUnwrap(ScarecrowAgendaState.decode(sampleEventPayload(sessionID: "sess_1", revision: 1))))
        XCTAssertNotNil(model.addAgendaItem("Local new topic", priority: true, id: "item_local"))
        try await waitUntil { gate != nil }
        XCTAssertTrue(model.hasPendingAgendaMutation)
        let localItems = model.agenda?.items

        let incoming = try XCTUnwrap(ScarecrowAgendaState.decode(sampleEventPayload(
            sessionID: "sess_1", revision: 2,
            items: [[
                "id": "item_1", "text": "Synthetic topic one", "priority": true, "manual": NSNull(),
                "state": "discussed", "seconds": 32.0, "cited_count": 4,
                "evidence": [["entry_id": "e1", "elapsed": 12.0]],
            ]],
            coverage: "on", horizonElapsed: 88.0, currentItemID: "item_1",
            reasonsFired: ["lead_window"], uncovered: ["item_local"]
        )))
        model.applyAgenda(incoming)

        XCTAssertEqual(model.agenda?.items, localItems)
        XCTAssertEqual(model.agenda?.coverage, .on)
        XCTAssertEqual(model.agenda?.horizonElapsed, 88.0)
        XCTAssertEqual(model.agenda?.currentItemID, "item_1")
        XCTAssertEqual(model.agenda?.coverage(for: "item_1").state, .discussed)
        XCTAssertEqual(model.agenda?.wrapUp.reasonsFired, ["lead_window"])

        gate?.resume(returning: ScarecrowRecordingDocumentResponse(
            requestID: "r1", command: "agenda_set", ok: true, state: "recording", payloadData: Data()
        ))
        try await waitUntil { !model.hasPendingAgendaMutation }
    }

    // MARK: - Mutations & Undo

    func testAllMutationsAndSingleLevelRemoveUndo() {
        let model = makeModel(connected: false, recording: false, sessionID: nil)
        XCTAssertNotNil(model.addAgendaItem("First", priority: false, id: "a"))
        XCTAssertNotNil(model.addAgendaItem("Second", priority: true, id: "b"))
        XCTAssertNotNil(model.addAgendaItem("Third", priority: false, id: "c"))
        XCTAssertEqual(model.agenda?.items.map(\.id), ["a", "b", "c"])

        XCTAssertTrue(model.editAgendaItem(id: "b", text: "Second edited"))
        XCTAssertEqual(model.agenda?.items[1].text, "Second edited")
        XCTAssertTrue(model.toggleAgendaItemPriority(id: "a"))
        XCTAssertEqual(model.agenda?.items[0].priority, true)
        XCTAssertTrue(model.setAgendaItemManualMark(id: "c", manual: .done))
        XCTAssertEqual(model.agenda?.items[2].manual, .done)
        XCTAssertTrue(model.moveAgendaItem(id: "c", to: 0))
        XCTAssertEqual(model.agenda?.items.map(\.id), ["c", "a", "b"])
        XCTAssertTrue(model.setAgendaPlannedEnd(2400.0))
        XCTAssertEqual(model.agenda?.plannedEnd, 2400.0)

        XCTAssertTrue(model.removeAgendaItem(id: "a"))
        XCTAssertEqual(model.agenda?.items.map(\.id), ["c", "b"])
        XCTAssertTrue(model.canUndoAgendaRemoval)
        XCTAssertTrue(model.undoRemoveAgendaItem())
        XCTAssertEqual(model.agenda?.items.map(\.id), ["c", "a", "b"])
        XCTAssertFalse(model.canUndoAgendaRemoval)

        model.clearAgenda()
        XCTAssertNil(model.agenda)
    }

    func testMutationsDoNotSendWithoutAgendaV1Capability() async throws {
        let bridge = AgendaTestBridge()
        let model = makeModel(bridge: bridge, capabilities: [])
        XCTAssertNotNil(model.addAgendaItem("Local only", id: "local"))
        try await Task.sleep(for: .milliseconds(30))
        XCTAssertTrue(bridge.documentCalls.isEmpty)
        XCTAssertEqual(model.agenda?.items.map(\.id), ["local"])
    }

    // MARK: - Staged Persistence & Flush

    func testStagedAgendaPersists0600AndSurvivesRecreateUntilAcknowledged() async throws {
        let stagingDir = try makeStagingDir()
        let model1 = makeModel(stagingDirectory: stagingDir, connected: false, recording: false, sessionID: nil)
        XCTAssertNotNil(model1.addAgendaItem("Staged topic", priority: true, id: "staged_1"))
        let fileURL = try XCTUnwrap(model1.stagedAgendaFileURL)
        XCTAssertTrue(FileManager.default.fileExists(atPath: fileURL.path))
        let attrs = try FileManager.default.attributesOfItem(atPath: fileURL.path)
        XCTAssertEqual((attrs[.posixPermissions] as? Int).map { $0 & 0o777 }, 0o600)

        let bridge2 = AgendaTestBridge()
        var ackGate: CheckedContinuation<ScarecrowRecordingDocumentResponse, Never>?
        bridge2.handlers = [{ _ in await withCheckedContinuation { ackGate = $0 } }]
        let model2 = makeModel(
            bridge: bridge2, stagingDirectory: stagingDir, connected: false, recording: false, sessionID: nil
        )
        XCTAssertEqual(model2.stagedAgenda?.items.map(\.id), ["staged_1"])
        XCTAssertEqual(model2.agenda?.items.map(\.id), ["staged_1"])

        model2.connectionState = .connected
        model2.runtimeState = .recording
        model2.annotationSessionID = "sess_flush"
        model2.apply(event: ScarecrowBridgeEvent(
            name: "capabilities", state: nil, text: nil, source: nil, micLevel: nil, systemLevel: nil,
            elapsed: nil, decision: nil, capabilities: [ScarecrowBridgeFrameParser.agendaCapability]
        ))

        try await waitUntil { ackGate != nil }
        XCTAssertTrue(FileManager.default.fileExists(atPath: fileURL.path))
        ackGate?.resume(returning: ScarecrowRecordingDocumentResponse(
            requestID: "flush-1", command: "agenda_set", ok: true, state: "recording",
            payload: sampleEventPayload(sessionID: "sess_flush", revision: 1)
        ))
        try await waitUntil { !FileManager.default.fileExists(atPath: fileURL.path) }
        XCTAssertNil(model2.stagedAgenda)
    }

    func testStagedFlushRetriesBusyUpToThreeTimesAndSurfacesValidationError() async throws {
        let stagingDir = try makeStagingDir()
        let seed = makeModel(stagingDirectory: stagingDir, connected: false, recording: false, sessionID: nil)
        XCTAssertNotNil(seed.addAgendaItem("Busy retry topic", id: "busy_1"))

        let bridge = AgendaTestBridge()
        bridge.handlers = [
            { call in ScarecrowRecordingDocumentResponse(requestID: call.requestID, command: call.name, ok: false, state: "recording", errorCode: "busy", error: "busy") },
            { call in ScarecrowRecordingDocumentResponse(requestID: call.requestID, command: call.name, ok: false, state: "recording", errorCode: "busy", error: "busy") },
            { call in ScarecrowRecordingDocumentResponse(requestID: call.requestID, command: call.name, ok: false, state: "recording", errorCode: "busy", error: "busy") },
            { call in ScarecrowRecordingDocumentResponse(requestID: call.requestID, command: call.name, ok: false, state: "recording", errorCode: "document_validation", error: "corrupt") },
        ]
        let model = makeModel(bridge: bridge, stagingDirectory: stagingDir)
        try await waitUntil { bridge.documentCalls.count == 4 && !model.hasPendingAgendaMutation }
        XCTAssertEqual(model.agendaNotice, "Agenda file unreadable")
        XCTAssertTrue(FileManager.default.fileExists(atPath: try XCTUnwrap(model.stagedAgendaFileURL).path))
        XCTAssertEqual(model.agenda?.items.map(\.id), ["busy_1"])
    }

    // MARK: - Stale Recovery, Validation Errors & Snapshot Routing

    func testStaleReplyRequestsSnapshotAndReappliesAgendaSetOnce() async throws {
        let bridge = AgendaTestBridge()
        let model = makeModel(bridge: bridge, sessionID: "sess_stale")
        try await settleInitialSnapshot(bridge)
        model.applyAgenda(try XCTUnwrap(ScarecrowAgendaState.decode(sampleEventPayload(sessionID: "sess_stale", revision: 1))))

        bridge.handlers = [
            { call in ScarecrowRecordingDocumentResponse(requestID: call.requestID, command: "agenda_set", ok: false, state: "recording", errorCode: "stale", error: "stale") },
            { call in
                let latest = self.sampleEventPayload(sessionID: "sess_stale", revision: 2, items: [[
                    "id": "item_remote", "text": "Remote topic", "priority": false, "manual": NSNull(),
                    "state": "not_started", "seconds": 0.0, "cited_count": 0, "evidence": [] as [Any],
                ]])
                if let decoded = ScarecrowAgendaState.decode(latest) {
                    model.apply(event: ScarecrowBridgeEvent(
                        name: "agenda", state: nil, text: nil, source: nil,
                        micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil, agenda: decoded
                    ))
                }
                return ScarecrowRecordingDocumentResponse(
                    requestID: call.requestID, command: "agenda_snapshot", ok: true,
                    state: "recording", payload: ["ok": true, "revision": 2]
                )
            },
            { call in
                let doc = call.payload["document"] as? [String: Any] ?? [:]
                let merged = (doc["items"] as? [[String: Any]] ?? []).map { item -> [String: Any] in
                    var copy = item
                    copy["state"] = "not_started"; copy["seconds"] = 0.0; copy["cited_count"] = 0; copy["evidence"] = [] as [Any]
                    return copy
                }
                return ScarecrowRecordingDocumentResponse(
                    requestID: call.requestID, command: "agenda_set", ok: true, state: "recording",
                    payload: self.sampleEventPayload(sessionID: "sess_stale", revision: 3, items: merged)
                )
            },
        ]

        XCTAssertNotNil(model.addAgendaItem("Local topic", id: "item_local"))
        try await waitUntil { bridge.documentCalls.count == 3 && !model.hasPendingAgendaMutation }
        XCTAssertEqual(bridge.documentCalls.map(\.name), ["agenda_set", "agenda_snapshot", "agenda_set"])
        XCTAssertEqual(bridge.documentCalls[2].payload["expected_revision"] as? Int, 2)
        XCTAssertEqual(model.agenda?.items.map(\.id), ["item_remote", "item_local"])
        XCTAssertEqual(model.agenda?.revision, 3)
        XCTAssertNil(model.agendaNotice)
    }

    func testSecondStaleFailureAndLiveValidationErrorSurfaceNoticeWithoutLooping() async throws {
        let bridge = AgendaTestBridge()
        let model = makeModel(bridge: bridge, sessionID: "sess_err")
        try await settleInitialSnapshot(bridge)
        bridge.handlers = [
            { call in ScarecrowRecordingDocumentResponse(requestID: call.requestID, command: "agenda_set", ok: false, state: "recording", errorCode: "stale", error: "stale") },
            { call in ScarecrowRecordingDocumentResponse(requestID: call.requestID, command: "agenda_snapshot", ok: true, state: "recording", payload: ["ok": true, "revision": 1]) },
            { call in ScarecrowRecordingDocumentResponse(requestID: call.requestID, command: "agenda_set", ok: false, state: "recording", errorCode: "stale", error: "stale again") },
        ]
        XCTAssertNotNil(model.addAgendaItem("Conflict topic", id: "c1"))
        try await waitUntil { bridge.documentCalls.count == 3 && !model.hasPendingAgendaMutation }
        XCTAssertEqual(model.agendaNotice, ScarecrowLocalRecorderViewModel.agendaStaleConflictCopy)
        XCTAssertEqual(model.agenda?.items.map(\.id), ["c1"])

        bridge.handlers = [
            { call in ScarecrowRecordingDocumentResponse(requestID: call.requestID, command: "agenda_set", ok: false, state: "recording", errorCode: "document_validation", error: "unreadable") },
        ]
        XCTAssertNotNil(model.addAgendaItem("Validation topic", id: "v1"))
        try await waitUntil { bridge.documentCalls.count == 4 && !model.hasPendingAgendaMutation }
        XCTAssertEqual(model.agendaNotice, "Agenda file unreadable")
        XCTAssertEqual(model.agenda?.items.map(\.id), ["c1", "v1"])
    }

    func testResyncAndReconnectRequestAgendaSnapshot() async throws {
        let bridge = AgendaTestBridge()
        let model = makeModel(bridge: bridge, sessionID: "sess_resync")
        try await waitUntil { bridge.documentCalls.map(\.name) == ["agenda_snapshot"] }

        let resync = try ScarecrowLiveUpdate.decode([
            "kind": "resync", "recording_id": "live-1", "address": "live-1", "seq": 1,
            "generation": 0, "count": 0, "prefix_digest": "p", "projection_digest": "d", "reason": "reconnect",
        ])
        model.apply(event: ScarecrowBridgeEvent(
            name: "recording_live", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil, liveUpdate: resync
        ))
        try await waitUntil { bridge.documentCalls.filter { $0.name == "agenda_snapshot" }.count == 2 }

        model.apply(connection: .disconnected)
        model.apply(connection: .connected)
        model.apply(event: ScarecrowBridgeEvent(
            name: "capabilities", state: nil, text: nil, source: nil, micLevel: nil, systemLevel: nil,
            elapsed: nil, decision: nil, capabilities: [ScarecrowBridgeFrameParser.agendaCapability]
        ))
        try await waitUntil { bridge.documentCalls.filter { $0.name == "agenda_snapshot" }.count == 3 }
        XCTAssertEqual(bridge.documentCalls.filter { $0.name == "agenda_snapshot" }.count, 3)
    }
}
