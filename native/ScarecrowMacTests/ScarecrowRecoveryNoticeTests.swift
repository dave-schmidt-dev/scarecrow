import Foundation
import Combine
import XCTest
import ScarecrowShared
@testable import ScarecrowMac

@MainActor
final class ScarecrowRecoveryNoticeTests: XCTestCase {
    func testPendingLegacyAdmissionPublishesImmediatelyAndBlocksCompetingActionsUntilAck() async {
        let bridge = RecoveryNoticeBridge()
        bridge.holdRecovery = true
        defer { bridge.finishRecovery() }
        let dispatched = expectation(description: "Actual bridge entered recovery validation")
        bridge.onRecoveryDispatched = { dispatched.fulfill() }
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge, microphonePermission: RecoveryNoticePermission())
        model.connectionState = .connected
        model.runtimeState = .idle
        model.legacyRecoveryNotice = .init(count: 2, message: "Review interrupted recordings")
        model.errorMessage = model.legacyRecoveryNotice?.message
        XCTAssertTrue(model.canStart)
        XCTAssertTrue(model.canChangeRecordingsDirectory)
        var publication: [Bool] = []
        let published = model.$isCheckingLegacyRecording.sink { publication.append($0) }
        defer { published.cancel() }
        let digest = String(repeating: "a", count: 64)
        model.reprocessLegacyRecording(sessionID: "2026-10-08_12-00-00", markerDigest: digest)
        XCTAssertEqual(publication, [false, true], "Publish before the bridge Task can run")
        XCTAssertTrue(model.isCheckingLegacyRecording)
        XCTAssertFalse(model.canStart)
        XCTAssertFalse(model.canChangeRecordingsDirectory)
        model.reprocessLegacyRecording(sessionID: "duplicate", markerDigest: digest)
        model.recoverProcessing(sessionID: "competing-native-recovery")
        model.start()
        await model.reconfigure(recordingsDirectory: URL(fileURLWithPath: "/synthetic/blocked"))
        await fulfillment(of: [dispatched], timeout: 2)
        let heartbeat = Task { @MainActor in model.isCheckingLegacyRecording }
        let remainsResponsive = await heartbeat.value
        XCTAssertTrue(remainsResponsive, "Main actor responds while validation is held")
        XCTAssertEqual(bridge.commands.count, 1)
        XCTAssertEqual(bridge.commands.first?.name, "recover")
        XCTAssertEqual(bridge.commands.first?.payload, [
            "session_dir": "2026-10-08_12-00-00", "action": "reprocess_legacy",
            "expected_marker_digest": digest,
        ])
        XCTAssertTrue(bridge.reconfigurations.isEmpty)
        XCTAssertFalse(model.isRequestingMicrophonePermission)
        XCTAssertEqual(model.runtimeState, .idle, "Pending admission does not fabricate Processing")
        let completed = expectation(description: "Acknowledgement clears pending admission")
        let completion = model.$isCheckingLegacyRecording.dropFirst().sink { if !$0 { completed.fulfill() } }
        defer { completion.cancel() }
        bridge.finishRecovery()
        await fulfillment(of: [completed], timeout: 2)
        XCTAssertFalse(model.isCheckingLegacyRecording)
        XCTAssertNil(model.legacyRecoveryNotice)
        XCTAssertNil(model.errorMessage)
        XCTAssertEqual(model.processingProgress, "Reprocessing started with a new decision flow")
        XCTAssertTrue(model.canStart)
        XCTAssertTrue(model.canChangeRecordingsDirectory)
        model.apply(event: .init(name: "status", state: .processing, text: "Actual processing",
            source: nil, micLevel: nil, systemLevel: nil, elapsed: nil, decision: nil))
        XCTAssertEqual(model.runtimeState, .processing)
        XCTAssertFalse(model.canStart)
        XCTAssertFalse(model.canChangeRecordingsDirectory)
    }

    func testPendingLegacyAdmissionFailureClearsPendingAndKeepsRecoveryNotice() async {
        let bridge = RecoveryNoticeBridge()
        bridge.holdRecovery = true
        defer { bridge.finishRecovery() }
        let dispatched = expectation(description: "Validation entered before refusal")
        bridge.onRecoveryDispatched = { dispatched.fulfill() }
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge, microphonePermission: RecoveryNoticePermission())
        model.connectionState = .connected
        model.runtimeState = .idle
        let notice = ScarecrowLegacyRecoveryNotice(count: 1, message: "Still needs review")
        model.legacyRecoveryNotice = notice
        model.reprocessLegacyRecording(sessionID: "2026-10-08_12-00-00",
            markerDigest: String(repeating: "b", count: 64))
        XCTAssertTrue(model.isCheckingLegacyRecording)
        await fulfillment(of: [dispatched], timeout: 2)
        let completed = expectation(description: "Refusal clears pending admission")
        let completion = model.$isCheckingLegacyRecording.dropFirst().sink { if !$0 { completed.fulfill() } }
        defer { completion.cancel() }
        bridge.finishRecovery(error: ScarecrowBridgeClientError.commandFailed("Synthetic validation refusal"))
        await fulfillment(of: [completed], timeout: 2)
        XCTAssertFalse(model.isCheckingLegacyRecording)
        XCTAssertEqual(model.legacyRecoveryNotice, notice)
        XCTAssertEqual(model.errorMessage, "Synthetic validation refusal")
        XCTAssertNil(model.processingProgress)
        XCTAssertEqual(bridge.commands.count, 1)
        XCTAssertTrue(model.canStart)
        XCTAssertTrue(model.canChangeRecordingsDirectory)
    }

    func testLegacyRecoveryNoticeIsTypedAndModelKeepsItsCountAndText() throws {
        let frame = Data(#"{"type":"event","event":"warning","state":"idle","payload":{"text":"Two interrupted recordings need review.","recovery_kind":"legacy","recovery_count":2}}"#.utf8)
        let event = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(frame))
        XCTAssertEqual(event.recoveryKind, "legacy")
        XCTAssertEqual(event.recoveryCount, 2)
        XCTAssertEqual(event.text, "Two interrupted recordings need review.")

        let model = ScarecrowLocalRecorderViewModel(
            bridge: RecoveryNoticeBridge(), microphonePermission: RecoveryNoticePermission())
        model.apply(event: event)
        XCTAssertEqual(
            model.legacyRecoveryNotice,
            .init(count: 2, message: "Two interrupted recordings need review."))
    }

    func testMalformedAndUnrelatedWarningsDoNotCreateRecoveryNotice() throws {
        let frames = [
            #"{"type":"event","event":"warning","payload":{"text":"old","recovery_kind":"legacy","recovery_count":true}}"#,
            #"{"type":"event","event":"warning","payload":{"text":"other","recovery_kind":"native","recovery_count":3}}"#,
            #"{"type":"event","event":"warning","payload":{"text":"zero","recovery_kind":"legacy","recovery_count":0}}"#,
            #"{"type":"event","event":"warning","payload":{"text":"negative","recovery_kind":"legacy","recovery_count":-1}}"#,
            #"{"type":"event","event":"warning","payload":{"text":"string","recovery_kind":"legacy","recovery_count":"3"}}"#,
            #"{"type":"event","event":"warning","payload":{"text":"fraction","recovery_kind":"legacy","recovery_count":3.5}}"#,
            #"{"type":"event","event":"warning","payload":{"text":"malformed","recovery_kind":"legacy","recovery_count":"three"}}"#,
        ]
        let model = ScarecrowLocalRecorderViewModel(
            bridge: RecoveryNoticeBridge(), microphonePermission: RecoveryNoticePermission())
        for frame in frames {
            let event = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(frame.utf8)))
            XCTAssertNil(event.recoveryCount)
            model.apply(event: event)
            XCTAssertNil(model.legacyRecoveryNotice)
        }
    }

    func testLegacyReprocessSendsExactDigestOnlyWhenRuntimeIsNotBusy() async {
        let bridge = RecoveryNoticeBridge()
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge, microphonePermission: RecoveryNoticePermission())
        let digest = String(repeating: "a", count: 64)

        for busyState in [ScarecrowBridgeRuntimeState.recording, .paused, .processing] {
            model.runtimeState = busyState
            model.reprocessLegacyRecording(sessionID: "2026-10-08_12-00-00", markerDigest: digest)
        }
        XCTAssertTrue(bridge.commands.isEmpty)

        model.runtimeState = .idle
        model.reprocessLegacyRecording(sessionID: "2026-10-08_12-00-00", markerDigest: digest)
        for _ in 0..<100 where bridge.commands.isEmpty {
            try? await Task.sleep(for: .milliseconds(10))
        }
        XCTAssertEqual(bridge.commands.count, 1)
        XCTAssertEqual(bridge.commands[0].name, "recover")
        XCTAssertEqual(bridge.commands[0].payload, [
            "session_dir": "2026-10-08_12-00-00",
            "action": "reprocess_legacy",
            "expected_marker_digest": digest,
        ])
    }
}

@MainActor
private final class RecoveryNoticeBridge: ScarecrowBridgeServing {
    struct Command { let name: String; let payload: [String: String] }
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    private(set) var commands: [Command] = []
    private(set) var reconfigurations: [URL] = []
    var holdRecovery = false
    var onRecoveryDispatched: (() -> Void)?
    private var heldRecovery: CheckedContinuation<Void, Error>?

    func finishRecovery(error: Error? = nil) {
        holdRecovery = false
        guard let held = heldRecovery else { return }
        heldRecovery = nil
        if let error { held.resume(throwing: error) }
        else { held.resume() }
    }

    func connect() async {}
    func disconnect() {}
    func reconfigure(recordingsDirectory: URL) async { reconfigurations.append(recordingsDirectory) }
    func send(command: String, payload: [String: String]) async throws {
        commands.append(.init(name: command, payload: payload))
        if command == "recover", holdRecovery {
            try await withCheckedThrowingContinuation { heldRecovery = $0; onRecoveryDispatched?() }
        }
    }
    func sendDecision(
        _ request: ScarecrowBridgeDecisionRequest, value: String,
        accepted: Bool, note: String?
    ) async throws {}
    func subscribeDocumentEvents(
        _ handler: @escaping @Sendable (ScarecrowRecordingDocumentResponse) -> Void
    ) -> ScarecrowBridgeCancellable { ScarecrowBridgeAnyCancellable {} }
    func sendDocumentCommand(
        name: String, payload: [String: Any], requestID: String
    ) async throws -> ScarecrowRecordingDocumentResponse {
        throw ScarecrowBridgeClientError.commandFailed("unused test document command")
    }
}

@MainActor
private final class RecoveryNoticePermission: ScarecrowMacMicrophonePermissionProviding {
    var recordingPermission: ScarecrowMacMicrophonePermissionState { .allowed }
    func requestRecordingPermission() async -> Bool { false }
}
