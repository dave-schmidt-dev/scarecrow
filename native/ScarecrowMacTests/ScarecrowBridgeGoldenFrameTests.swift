import Foundation
import XCTest
@testable import ScarecrowMac

/// One request/reply pair from `tests/fixtures/bridge/<name>.json`.
private struct GoldenExchange {
    let request: [String: Any]
    let reply: [String: Any]
}

/// Golden bridge frames shared with `tests/test_native_bridge_golden_frames.py`.
///
/// Requests are Swift-owned: production encoders must write them exactly. Replies are what a
/// real Python worker returned for those requests (`scripts/regenerate_bridge_golden_frames.py`).
/// Neither suite fakes the other side, so an envelope or reply drift fails both.
private enum GoldenFrames {
    static let epoch = "0123456789abcdef0123456789abcdef"

    static var directory: URL {
        URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().appendingPathComponent("tests/fixtures/bridge")
    }

    static func exchanges(_ name: String) throws -> [GoldenExchange] {
        let data = try Data(contentsOf: directory.appendingPathComponent("\(name).json"))
        let fixture = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
        XCTAssertEqual(recordingWireInteger(fixture["schema"]), 1)
        return try XCTUnwrap(fixture["exchanges"] as? [[String: Any]]).map {
            GoldenExchange(request: try XCTUnwrap($0["request"] as? [String: Any]),
                           reply: try XCTUnwrap($0["reply"] as? [String: Any]))
        }
    }

    /// Canonical text, because `NSNumber(true).isEqual(NSNumber(1))` would hide a bool/int drift.
    static func canonical(_ object: Any) throws -> String {
        String(decoding: try JSONSerialization.data(withJSONObject: object, options: [.sortedKeys, .withoutEscapingSlashes]),
               as: UTF8.self)
    }

    /// The negotiation production derives from the golden `hello_ack`.
    static func negotiation() throws -> (version: Int, epoch: String) {
        let ack = try JSONSerialization.data(withJSONObject: try exchanges("hello")[0].reply)
        return try XCTUnwrap(ScarecrowBridgeFrameParser.documentNegotiation(from: ack))
    }

    /// Asserts an encoded frame equals the golden request. A production caller's generated
    /// request ID (and a component generation) is pinned to the fixture value first.
    static func assertEncoded(_ frame: Data, equals expected: [String: Any], pinsGeneratedIDs: Bool = false,
                              file: StaticString = #filePath, line: UInt = #line) throws {
        XCTAssertEqual(frame.last, 0x0A, "frames are newline-terminated", file: file, line: line)
        var actual = try XCTUnwrap(JSONSerialization.jsonObject(with: frame) as? [String: Any], file: file, line: line)
        if pinsGeneratedIDs {
            let generated = try XCTUnwrap(actual["request_id"] as? String, file: file, line: line)
            XCTAssertNotNil(UUID(uuidString: generated), file: file, line: line)
            actual["request_id"] = expected["request_id"]
            if var payload = actual["payload"] as? [String: Any], payload["generation"] != nil,
               let golden = (expected["payload"] as? [String: Any])?["generation"] {
                XCTAssertNotNil(recordingWireInteger(payload["generation"]), file: file, line: line)
                payload["generation"] = golden
                actual["payload"] = payload
            }
        }
        XCTAssertEqual(try canonical(actual), try canonical(expected),
                       "Swift's encoder drifted from the golden request the Python worker accepts", file: file, line: line)
    }

    /// The golden reply as wire bytes, answering a production caller's generated request ID.
    static func replyData(_ reply: [String: Any], requestID: String? = nil, generation: Int? = nil) throws -> Data {
        var frame = reply
        if let requestID {
            frame["request_id"] = requestID
            if var payload = frame["payload"] as? [String: Any], payload["request_id"] != nil {
                payload["request_id"] = requestID
                if let generation { payload["generation"] = generation }
                frame["payload"] = payload
            }
        }
        return try JSONSerialization.data(withJSONObject: frame)
    }

    /// Serves one fixture's exchanges, in order, to a production document caller.
    @MainActor
    static func documentSender(_ exchanges: [GoldenExchange], served: GoldenCounter)
        -> @MainActor (String, [String: Any], String) async throws -> ScarecrowRecordingDocumentResponse {
        let negotiation = try? negotiation()
        return { name, payload, requestID in
            let index = served.count
            served.count += 1
            guard index < exchanges.count else { throw ScarecrowBridgeClientError.invalidFrame }
            let exchange = exchanges[index]
            try assertEncoded(ScarecrowBridgeFrameParser.documentCommand(name, payload: payload, requestID: requestID,
                                                                         negotiation: negotiation),
                              equals: exchange.request, pinsGeneratedIDs: true)
            return try XCTUnwrap(ScarecrowBridgeFrameParser.parseDocumentResponse(
                replyData(exchange.reply, requestID: requestID)))
        }
    }
}

@MainActor
private final class GoldenCounter {
    var count = 0
}

/// A recorder bridge whose document replies come only from golden frames.
@MainActor
private final class GoldenDocumentBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    let served = GoldenCounter()
    private let sender: @MainActor (String, [String: Any], String) async throws -> ScarecrowRecordingDocumentResponse

    init(_ exchanges: [GoldenExchange]) {
        sender = GoldenFrames.documentSender(exchanges, served: served)
    }

    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {}
    func sendDocumentCommand(name: String, payload: [String: Any], requestID: String) async throws
        -> ScarecrowRecordingDocumentResponse {
        try await sender(name, payload, requestID)
    }
}

/// A component transport that encodes exactly as `ScarecrowBridgeComponentTransportState.send` does.
@MainActor
private final class GoldenComponentBridge: ScarecrowBridgeServing, ScarecrowComponentCommandServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    private let exchange: GoldenExchange
    var sent = 0

    init(_ exchange: GoldenExchange) { self.exchange = exchange }

    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(_ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?) async throws {}

    func sendComponentCommand(name: String, payload: [String: Any], requestID: String,
                              timeout: TimeInterval) async throws -> ScarecrowRecordingDocumentResponse {
        sent += 1
        try GoldenFrames.assertEncoded(ScarecrowBridgeFrameParser.documentCommand(name, payload: payload, requestID: requestID),
                                       equals: exchange.request, pinsGeneratedIDs: true)
        let generation = try XCTUnwrap(recordingWireInteger(payload["generation"]))
        return try XCTUnwrap(ScarecrowBridgeFrameParser.parseDocumentResponse(
            GoldenFrames.replyData(exchange.reply, requestID: requestID, generation: generation)))
    }

    func subscribeComponentConnectionStates(_ handler: @escaping @MainActor (ScarecrowBridgeConnectionState) -> Void)
        -> ScarecrowBridgeCancellable {
        handler(.connected)
        return ScarecrowBridgeAnyCancellable {}
    }
}

/// Regression for 2026-10-17: Swift's envelope keys leaked into strict Python payloads, which
/// disabled Start and broke Reports, Trash and live participant metadata while both suites,
/// each faking the other side, stayed green.
@MainActor
final class ScarecrowBridgeGoldenFrameTests: XCTestCase {
    private func captureSnapshot(_ reply: [String: Any]) throws -> ScarecrowCaptureSnapshot {
        let event = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(try GoldenFrames.replyData(reply)))
        XCTAssertEqual(event.success, true)
        let snapshot = try XCTUnwrap(event.captureSnapshot)
        XCTAssertEqual(try ScarecrowCaptureWire.snapshot(from: reply), snapshot)
        return snapshot
    }

    func testHelloEncoderAndAcknowledgementMatchGoldenFrames() throws {
        let exchange = try GoldenFrames.exchanges("hello")[0]
        try GoldenFrames.assertEncoded(ScarecrowBridgeFrameParser.hello(), equals: exchange.request)
        let ack = try GoldenFrames.replyData(exchange.reply)
        XCTAssertTrue(ScarecrowBridgeFrameParser.validatesHelloAcknowledgement(ack))
        let negotiation = try XCTUnwrap(ScarecrowBridgeFrameParser.documentNegotiation(from: ack))
        XCTAssertEqual(negotiation.version, 4)
        XCTAssertEqual(negotiation.epoch, GoldenFrames.epoch)
        let capabilities = ScarecrowBridgeFrameParser.capabilities(fromHelloAcknowledgement: ack)
        XCTAssertTrue(capabilities.isSuperset(of: ["capture_snapshot", "capture_preferences_update",
                                                   "capture_routing_details_v1", "recording_documents",
                                                   "component_settings_v1",
                                                   ScarecrowBridgeTranscriptionModelClient.capability,
                                                   ScarecrowBridgeFrameParser.agendaCapability]), "\(capabilities)")
    }

    func testCaptureSnapshotEncoderAndReplyMatchGoldenFrames() throws {
        let exchange = try GoldenFrames.exchanges("capture_snapshot")[0]
        let requestID = try XCTUnwrap(exchange.request["request_id"] as? String)
        try GoldenFrames.assertEncoded(ScarecrowBridgeFrameParser.command(
            "capture_snapshot", payload: ["routing_details_version": "1"], requestID: requestID), equals: exchange.request)
        let snapshot = try captureSnapshot(exchange.reply)
        XCTAssertEqual(snapshot.routingDetailsVersion, 1)
        XCTAssertEqual(snapshot.preferences?.schemaVersion, 1)
        XCTAssertEqual(snapshot.preferences?.revision, 0)
        XCTAssertEqual(snapshot.preferences?.routingMode, .all)
        XCTAssertEqual(snapshot.preferences?.micGain, .normal)
        XCTAssertEqual(snapshot.routing?.state, "unsupported")
        XCTAssertEqual(snapshot.recording, false)
    }

    func testCapturePreferencesUpdateEncoderAndReplyMatchGoldenFrames() throws {
        let cold = try captureSnapshot(try GoldenFrames.exchanges("capture_snapshot")[0].reply)
        let revision = try XCTUnwrap(cold.preferences?.revision)
        let exchange = try GoldenFrames.exchanges("capture_preferences_update")[0]
        let requestID = try XCTUnwrap(exchange.request["request_id"] as? String)
        // drainCaptureCommand: the edit's payload at the snapshot revision, plus routing details.
        let payload = try ScarecrowCapturePreferenceEdit(micGain: .high).payload(expectedRevision: revision)
            .merging(["routing_details_version": "1"]) { _, value in value }
        try GoldenFrames.assertEncoded(ScarecrowBridgeFrameParser.command(
            "capture_preferences_update", payload: payload, requestID: requestID), equals: exchange.request)
        let snapshot = try captureSnapshot(exchange.reply)
        XCTAssertEqual(snapshot.routingDetailsVersion, 1)
        XCTAssertEqual(snapshot.preferences?.revision, revision + 1)
        XCTAssertEqual(snapshot.preferences?.micGain, .high)
        XCTAssertEqual(snapshot.gain?.mic?.desired, 2.0)
        XCTAssertEqual(snapshot.routing?.state, "unsupported")
    }

    func testReportTemplatesLoadThroughReportsModelFromGoldenFrames() async throws {
        let served = GoldenCounter()
        let model = ScarecrowRecordingReportViewModel(
            root: FileManager.default.temporaryDirectory,
            send: GoldenFrames.documentSender(try GoldenFrames.exchanges("recording_report_templates"), served: served))
        await model.loadTemplates()
        XCTAssertEqual(served.count, 1)
        XCTAssertNil(model.errorMessage)
        XCTAssertEqual(model.templates.map(\.id), ["meeting-report", "brief-recap", "decisions-actions", "external-call"])
        XCTAssertEqual(model.templates.first?.label, "Meeting Report")
    }

    func testTrashRecoveryRefreshThroughTrashServiceFromGoldenFrames() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("golden-trash-\(UUID().uuidString)")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: false)
        addTeardownBlock { try? FileManager.default.removeItem(at: root) }
        let served = GoldenCounter()
        let trash = ScarecrowRecordingTrash(
            root: root, load: { _ in throw ScarecrowBridgeClientError.invalidFrame },
            send: GoldenFrames.documentSender(try GoldenFrames.exchanges("recording_trash_status"), served: served))
        await trash.refreshRecovery()
        XCTAssertEqual(served.count, 1)
        XCTAssertNil(trash.errorMessage)
        XCTAssertTrue(trash.recovery.isEmpty)
    }

    func testLiveParticipantMetadataSaveThroughRecorderModelFromGoldenFrames() async throws {
        let exchanges = try GoldenFrames.exchanges("live_speaker_op_participant_metadata")
        let bridge = GoldenDocumentBridge(exchanges)
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge, microphonePermission: CaptureFakePermission())
        addTeardownBlock { @MainActor in model.disconnect() }
        model.connectionState = .connected
        model.runtimeState = .recording
        model.annotationSessionID = "golden"
        var alice = ScarecrowParticipantRow(name: "Alice", side: .mic)
        alice.organization = "Example"
        alice.organizationRole = .internal
        // Pinned so the request is reproducible; a new row would otherwise mint a random UUID.
        alice.participantID = UUID(uuidString: "00000000-0000-4000-8000-0000000000A1")

        let saved = await model.saveParticipantMetadata(ScarecrowParticipantRows(rows: [alice]))

        XCTAssertTrue(saved, model.errorMessage ?? "")
        XCTAssertNil(model.errorMessage)
        XCTAssertEqual(bridge.served.count, 2)
        let reply = try XCTUnwrap(ScarecrowBridgeFrameParser.parseDocumentResponse(
            try GoldenFrames.replyData(exchanges[1].reply)))
        let metadata = try XCTUnwrap((reply.payloadDictionary["participant_metadata"] as? [String: Any])
            .flatMap(ScarecrowParticipantMetadataEnvelope.decode))
        XCTAssertEqual(metadata.participants.map(\.organization), ["Example"])
        XCTAssertEqual(metadata.participants.map(\.memberID), ["ls:1"])
        XCTAssertEqual(metadata.participants.first?.participantID, alice.participantID)
    }

    func testRecallOrganizationThroughRecorderModelFromGoldenFrames() async throws {
        let bridge = GoldenDocumentBridge(try GoldenFrames.exchanges("live_speaker_op_recall_organization"))
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge, microphonePermission: CaptureFakePermission())
        addTeardownBlock { @MainActor in model.disconnect() }
        let recalled = await model.recallOrganization(for: "Bob", timeout: .seconds(2))
        XCTAssertEqual(recalled, ScarecrowRecalledOrganization(organization: "Example", role: .external))
        XCTAssertEqual(bridge.served.count, 1)
    }

    // MARK: Recording documents (read, edit, undo), synthetic two-speaker recording `golden_recording`.

    private static let documentID = "golden_recording"
    private static let documentSHA = "813cde2dbf541848fbcfbffd98ffe8d3e140c4821998216bf948e154b2fdc453"
    private static let line0Digest = "22745d4fddb41467632738e0ed8e6f6d7bd22e24f4b51106c910f4f18ec1a472"
    private static let line3Digest = "9a6deb967acc951bcaaa3a3666a965c1b1dfb8614d7bfbb9441701abeaa751b0"

    /// The production document client over a bridge that serves only golden frames. Every
    /// request it encodes is compared to the golden request; `mutationID`s are passed explicitly.
    private func documentClient(_ name: String) throws -> (ScarecrowRecordingDocumentClient, GoldenDocumentBridge) {
        let bridge = GoldenDocumentBridge(try GoldenFrames.exchanges(name))
        let client = ScarecrowRecordingDocumentClient(bridge: bridge, recordingsDirectory: FileManager.default.temporaryDirectory)
        return (client, bridge)
    }

    func testRecordingDocumentReadThroughClientFromGoldenFrames() async throws {
        let (client, bridge) = try documentClient("recording_document_read")
        let document = try await client.loadDocument(sessionID: Self.documentID)
        XCTAssertEqual(bridge.served.count, 1)
        XCTAssertEqual(document.sessionID, Self.documentID)
        XCTAssertEqual(document.sourceSHA256, Self.documentSHA)
        XCTAssertEqual(document.revision, 0)
        XCTAssertFalse(document.isReadOnly)
        XCTAssertFalse(document.hasMore)
        XCTAssertEqual(document.entries.map(\.id), ["line_0", "line_1", "line_2", "line_3"])
        XCTAssertEqual(document.entries.map(\.speaker), ["Alice", "Bob", "Alice", "Bob"])
        XCTAssertEqual(document.entries.map(\.source), ["mic", "sys", "mic", "sys"])
        XCTAssertEqual(document.entries.first?.text, "Welcome to the review.")
        XCTAssertEqual(document.entries.first?.sourceDigest, Self.line0Digest)
        XCTAssertEqual(document.entries[3].sourceDigest, Self.line3Digest)
        XCTAssertTrue(document.entries.allSatisfy { !$0.isModified && !$0.isDeleted })
        XCTAssertTrue(document.history.isEmpty)
        XCTAssertTrue(document.receipts.isEmpty)
    }

    func testRecordingEditsThroughClientFromGoldenFrames() async throws {
        let (client, bridge) = try documentClient("recording_edit")
        let sha = Self.documentSHA
        let text = ScarecrowRecordingEntryEdit(entryID: "line_0", expectedDigest: Self.line0Digest,
                                               text: "Welcome to the quarterly review.")
        let removal = ScarecrowRecordingEntryEdit(entryID: "line_3", expectedDigest: Self.line3Digest,
                                                  text: "Budget looks fine to me.", isDeleted: true)
        let note = ScarecrowRecordingEntryEdit(entryID: "note_golden", text: "Follow up on budget.", entryType: "note",
                                               elapsed: 12.0, timestamp: "2026-10-01T10:00:12Z", source: "mic",
                                               speaker: "Alice")
        // The speaker change on a sidecar note: recording_edit ignores `speaker` on transcript lines.
        let reassign = ScarecrowRecordingEntryEdit(entryID: "note_golden", expectedDigest: "",
                                                   text: "Follow up on budget.", entryType: "note", speaker: "Bob")
        var receipts: [ScarecrowRecordingMutationReceipt] = []
        for (index, edit) in [text, removal, note, reassign].enumerated() {
            let receipt = try await client.applyEdits(
                sessionID: Self.documentID, mutationID: "golden-edit-\(index + 1)", expectedRevision: index,
                expectedSourceSHA256: sha, edits: [edit])
            XCTAssertEqual(receipt.revision, index + 1)
            XCTAssertEqual(receipt.sourceSHA256, sha)
            XCTAssertTrue(receipt.ok)
            receipts.append(receipt)
        }
        XCTAssertEqual(receipts.map(\.mutationID), ["golden-edit-1", "golden-edit-2", "golden-edit-3", "golden-edit-4"])
        XCTAssertEqual(Set(receipts.compactMap(\.requestDigest)).count, 4)

        let document = try await client.loadDocument(sessionID: Self.documentID)
        XCTAssertEqual(bridge.served.count, 5)
        XCTAssertEqual(document.revision, 4)
        XCTAssertEqual(document.sourceSHA256, sha)
        XCTAssertEqual(document.entries.map(\.id), ["line_0", "line_1", "line_2", "line_3", "note_golden"])
        XCTAssertEqual(document.entries[0].text, "Welcome to the quarterly review.")
        XCTAssertEqual(document.entries[0].originalText, "Welcome to the review.")
        XCTAssertTrue(document.entries[0].isModified)
        XCTAssertTrue(document.entries[3].isDeleted)
        XCTAssertFalse(document.entries[1].isDeleted)
        XCTAssertTrue(document.entries[4].isSidecarAddition)
        XCTAssertEqual(document.entries[4].speaker, "Bob")
        XCTAssertEqual(document.entries[4].text, "Follow up on budget.")
        XCTAssertEqual(document.history.map(\.revision), [1, 2, 3, 4])
        XCTAssertEqual(document.receipts.map(\.mutationID), receipts.map(\.mutationID))
    }

    func testRecordingUndoThroughClientFromGoldenFrames() async throws {
        let (client, bridge) = try documentClient("recording_undo")
        let sha = Self.documentSHA
        let edit = try await client.applyEdits(
            sessionID: Self.documentID, mutationID: "golden-undo-edit", expectedRevision: 0, expectedSourceSHA256: sha,
            edits: [ScarecrowRecordingEntryEdit(entryID: "line_0", expectedDigest: Self.line0Digest,
                                                text: "Welcome to the quarterly review.")])
        XCTAssertEqual(edit.revision, 1)
        let undo = try await client.undo(sessionID: Self.documentID, mutationID: "golden-undo-1", expectedRevision: 1,
                                         expectedSourceSHA256: sha)
        XCTAssertEqual(undo.revision, 2)
        XCTAssertEqual(undo.mutationID, "golden-undo-1")
        XCTAssertNotEqual(undo.requestDigest, edit.requestDigest)

        let document = try await client.loadDocument(sessionID: Self.documentID)
        XCTAssertEqual(bridge.served.count, 3)
        XCTAssertEqual(document.revision, 2)
        XCTAssertEqual(document.entries[0].text, "Welcome to the review.")
        XCTAssertFalse(document.entries[0].isModified)
        XCTAssertEqual(document.history.map(\.action), ["edit", "undo"])
        XCTAssertEqual(document.history.map(\.revision), [1, 2])
    }

    func testComponentStatusThroughObservationClientFromGoldenFrames() async throws {
        let bridge = GoldenComponentBridge(try GoldenFrames.exchanges("component_status")[0])
        let client = ScarecrowBridgeComponentObservationClient(bridge: bridge)
        var results: [ScarecrowComponentRole: Result<ScarecrowComponentObservation, Error>] = [:]
        for role in ScarecrowComponentRole.allCases {
            _ = client.observe(role) { results[role] = $0 }
        }
        for _ in 0..<500 where results.count < ScarecrowComponentRole.allCases.count { await Task.yield() }
        XCTAssertEqual(bridge.sent, 1)
        XCTAssertEqual(results.count, ScarecrowComponentRole.allCases.count)
        for role in ScarecrowComponentRole.allCases {
            guard case .success(let observation) = results[role] else {
                XCTFail("\(role): \(String(describing: results[role]))")
                continue
            }
            XCTAssertEqual(observation.role, role)
            XCTAssertEqual(observation.state, .unknown)
        }
    }

    func testAgendaSetThroughRecorderModelFromGoldenFrames() async throws {
        let exchanges = try GoldenFrames.exchanges("agenda_set")
        let bridge = GoldenDocumentBridge(exchanges)
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: CaptureFakePermission(),
            agendaStagingDirectory: nil
        )
        addTeardownBlock { @MainActor in model.disconnect() }
        XCTAssertNotNil(model.addAgendaItem("Confirm release milestones", priority: true, id: "item_1"))
        let second = model.addAgendaItem("Review open action items", priority: false, id: "item_2")
        XCTAssertNotNil(second)
        XCTAssertTrue(model.setAgendaItemManualMark(id: "item_2", manual: .open))
        XCTAssertTrue(model.setAgendaPlannedEnd(1800.0))

        model.connectionState = .connected
        model.runtimeState = .recording
        model.annotationSessionID = "<session_dir>"
        model.apply(event: ScarecrowBridgeEvent(
            name: "capabilities", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            capabilities: [ScarecrowBridgeFrameParser.agendaCapability]
        ))

        for _ in 0..<100 where bridge.served.count < 1 || model.hasPendingAgendaMutation {
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertEqual(bridge.served.count, 1)
        XCTAssertNil(model.agendaNotice)
        XCTAssertEqual(model.agenda?.revision, 1)
        XCTAssertEqual(model.agenda?.items.map(\.id), ["item_1", "item_2"])
        XCTAssertEqual(model.agenda?.items.last?.manual, .open)
        XCTAssertEqual(model.agenda?.plannedEnd, 1800.0)
        XCTAssertEqual(model.agenda?.wrapUp.uncovered, ["item_1"])
    }

    func testAgendaSnapshotThroughRecorderModelFromGoldenFrames() async throws {
        let exchanges = try GoldenFrames.exchanges("agenda_snapshot")
        let bridge = GoldenDocumentBridge(exchanges)
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge,
            microphonePermission: CaptureFakePermission(),
            agendaStagingDirectory: nil
        )
        addTeardownBlock { @MainActor in model.disconnect() }
        model.connectionState = .connected
        model.runtimeState = .recording
        model.annotationSessionID = "<session_dir>"
        model.apply(event: ScarecrowBridgeEvent(
            name: "capabilities", state: nil, text: nil, source: nil,
            micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil,
            capabilities: [ScarecrowBridgeFrameParser.agendaCapability]
        ))

        for _ in 0..<100 where bridge.served.count < 1 {
            try await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertEqual(bridge.served.count, 1)
        let reply = try XCTUnwrap(ScarecrowBridgeFrameParser.parseDocumentResponse(
            try GoldenFrames.replyData(exchanges[0].reply)))
        XCTAssertTrue(reply.ok)
        XCTAssertEqual(recordingWireInteger(reply.payloadDictionary["revision"]), 0)
    }

    /// The state frames task 1.4 wrote (`tests/fixtures/bridge_state/state_frames.json`): an
    /// event, a meter and a response that share one counter.
    private func stateFrames() throws -> [Data] {
        let url = GoldenFrames.directory.deletingLastPathComponent()
            .appendingPathComponent("bridge_state/state_frames.json")
        let fixture = try XCTUnwrap(JSONSerialization.jsonObject(with: Data(contentsOf: url)) as? [String: Any])
        return try XCTUnwrap(fixture["frames"] as? [[String: Any]]).map { try JSONSerialization.data(withJSONObject: $0) }
    }

    func testStateFramesDecodeSequenceAndFenceOneCounter() throws {
        let events = try stateFrames().map { try XCTUnwrap(ScarecrowBridgeFrameParser.parse($0)) }
        XCTAssertEqual(events.map(\.sequence), [1, 2, nil])
        XCTAssertEqual(events.map(\.stateSequence), [nil, nil, 2])
        let event = events[0], meter = events[1], reply = events[2]

        var fence = ScarecrowRuntimeStateFence()
        XCTAssertEqual(fence.admit(event), .processing)
        XCTAssertNil(fence.admit(event), "an event applies only above the last applied")
        XCTAssertNil(fence.admit(meter), "a meter never carries state")
        XCTAssertEqual(fence.lastApplied, 1)
        XCTAssertEqual(fence.admit(reply), .processing, "a response applies at or above the last applied")
        XCTAssertEqual(fence.lastApplied, 2)
        XCTAssertEqual(fence.admit(reply), .processing, "equal is accepted for a response")
        XCTAssertNil(fence.admit(event), "an event at or below the response's counter is stale")
    }

    func testUppercaseRequestIDUpdateAppliesThroughTheModel() throws {
        let bridge = FakeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge, microphonePermission: FakeMicrophonePermission(granted: true))
        bridge.emitConnection(.connected)
        let frames = try stateFrames()
        bridge.emit(try XCTUnwrap(ScarecrowBridgeFrameParser.parse(frames[0])))
        XCTAssertEqual(model.runtimeState, .processing)

        // Swift's `UUID().uuidString` is uppercase; the reply must still parse and apply.
        let requestID = UUID().uuidString
        XCTAssertEqual(requestID, requestID.uppercased())
        var reply = try XCTUnwrap(JSONSerialization.jsonObject(with: frames[2]) as? [String: Any])
        reply["request_id"] = requestID
        reply["protocol"] = ScarecrowBridgeFrameParser.protocolName
        reply["state"] = "paused"
        reply["state_sequence"] = 3
        let data = try JSONSerialization.data(withJSONObject: reply)
        XCTAssertEqual(try ScarecrowBridgeFrameParser.response(from: data)?.requestID, requestID)
        bridge.emit(try XCTUnwrap(ScarecrowBridgeFrameParser.parse(data)))
        XCTAssertEqual(model.runtimeState, .paused)
    }
}
