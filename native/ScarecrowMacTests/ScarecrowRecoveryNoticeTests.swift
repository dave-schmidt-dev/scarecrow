import AppKit
import Foundation
import Combine
import SwiftUI
import XCTest
@_spi(Testing) import ScarecrowShared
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
        model.setRecorderNotice(.legacyRecovery(model.legacyRecoveryNotice!))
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

    func testRecoveryAcknowledgementUsesAdmittedOwnerAfterProjectionChanges() async {
        for laterIndependentError in [false, true] {
            let bridge = RecoveryNoticeBridge()
            bridge.holdRecovery = true
            let dispatched = expectation(description: "Recovery request admitted")
            bridge.onRecoveryDispatched = { dispatched.fulfill() }
            let model = ScarecrowLocalRecorderViewModel(
                bridge: bridge, microphonePermission: RecoveryNoticePermission())
            model.connectionState = .connected
            model.runtimeState = .idle
            let admitted = ScarecrowLegacyRecoveryNotice(count: 2, message: "Review interrupted recordings")
            model.legacyRecoveryNotice = admitted
            model.setRecorderNotice(.legacyRecovery(admitted))
            model.reprocessLegacyRecording(sessionID: "2026-10-08_12-00-00",
                markerDigest: String(repeating: "a", count: 64))
            await fulfillment(of: [dispatched], timeout: 2)
            model.legacyRecoveryNotice = .init(count: 1, message: "One recording remains")
            if laterIndependentError {
                // Identical copy is deliberately not the same semantic owner.
                model.errorMessage = admitted.message
            }
            let completed = expectation(description: "Recovery acknowledgement settled")
            let publication = model.$isCheckingLegacyRecording.dropFirst().sink {
                if !$0 { completed.fulfill() }
            }
            bridge.finishRecovery()
            await fulfillment(of: [completed], timeout: 2)
            publication.cancel()
            XCTAssertNil(model.legacyRecoveryNotice)
            XCTAssertEqual(model.errorMessage, laterIndependentError ? admitted.message : nil)
            XCTAssertNil(model.recorderNotice)
        }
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

    /// The refused reprocess the Recordings journey used to prove: exactly one command, sent only
    /// after the explicit reprocess call, and a refusal the user can read on Capture beside the
    /// notice that still offers review.
    func testRefusedLegacyReprocessRendersItsErrorAndSentExactlyOneCommand() async throws {
        let bridge = RecoveryNoticeBridge()
        bridge.holdRecovery = true
        defer { bridge.finishRecovery() }
        let dispatched = expectation(description: "Validation entered before refusal")
        bridge.onRecoveryDispatched = { dispatched.fulfill() }
        let model = ScarecrowLocalRecorderViewModel(
            bridge: bridge, microphonePermission: RecoveryNoticePermission())
        model.connectionState = .connected
        model.runtimeState = .idle
        let mounted = try mountRoot(model)
        let frame = Data(#"{"type":"event","event":"warning","state":"idle","payload":{"text":"1 interrupted legacy recording needs review.","recovery_kind":"legacy","recovery_count":1}}"#.utf8)
        model.apply(event: try XCTUnwrap(ScarecrowBridgeFrameParser.parse(frame)))
        await drain(mounted)
        let noticeText = try ScarecrowRenderedText.read(mounted)
        XCTAssertTrue(noticeText.contains("1 interrupted legacy recording needs review"), noticeText)
        XCTAssertTrue(bridge.commands.isEmpty, "Showing the notice must not send a command")

        let digest = String(repeating: "c", count: 64)
        model.reprocessLegacyRecording(sessionID: "2026-10-08_12-00-04", markerDigest: digest)
        await fulfillment(of: [dispatched], timeout: 2)
        XCTAssertEqual(bridge.commands.count, 1)
        let refusal = "Synthetic legacy reprocessing refusal; original recovery files were retained."
        let completed = expectation(description: "Refusal clears pending admission")
        let completion = model.$isCheckingLegacyRecording.dropFirst().sink { if !$0 { completed.fulfill() } }
        defer { completion.cancel() }
        bridge.finishRecovery(error: ScarecrowBridgeClientError.commandFailed(refusal))
        await fulfillment(of: [completed], timeout: 2)
        await drain(mounted)

        var rendered = ""
        for _ in 0..<40 where !Self.squashed(rendered).contains(Self.squashed(refusal)) {
            rendered = try ScarecrowRenderedText.read(mounted)
            await drain(mounted)
        }
        XCTAssertTrue(Self.squashed(rendered).contains(Self.squashed(refusal)),
                      "The refusal must be readable on Capture: \(rendered)")
        XCTAssertTrue(rendered.contains("interrupted legacy recording"), "The review notice must remain: \(rendered)")
        XCTAssertEqual(model.errorMessage, refusal)
        XCTAssertEqual(model.legacyRecoveryNotice?.count, 1)
        XCTAssertEqual(bridge.commands.count, 1, "A refusal must not trigger a second command")
        XCTAssertEqual(bridge.commands.first?.name, "recover")
        XCTAssertEqual(bridge.commands.first?.payload, [
            "session_dir": "2026-10-08_12-00-04", "action": "reprocess_legacy",
            "expected_marker_digest": digest,
        ])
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
        XCTAssertEqual(model.recorderNotice, .legacyRecovery(
            .init(count: 2, message: "Two interrupted recordings need review.")))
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

extension ScarecrowRecoveryNoticeTests {
    /// OCR may re-break a wrapped line, so compare letters and digits only.
    fileprivate static func squashed(_ text: String) -> String {
        text.lowercased().filter { $0.isLetter || $0.isNumber }
    }

    /// Audit R13: a capture stranded mid-recording raises the Capture banner and
    /// is listed under Needs recovery, where Recover salvages it.
    func testInterruptedNativeRecordingsRaiseTheCatalogNoticeAndRecoveryFilter() {
        func row(_ name: String, _ state: ScarecrowMacRecordingRow.ProcessingState,
                 _ disposition: ScarecrowMacRecordingRow.RecoveryDisposition) -> ScarecrowMacRecordingRow {
            .init(id: name, canonicalDirectoryName: name, recordedAt: Date(timeIntervalSince1970: 0),
                  source: .local, byteCount: nil, location: .mac, transferBadge: nil,
                  enabledActions: [], audioURL: URL(fileURLWithPath: "/synthetic/\(name)/audio.wav"),
                  processingState: state, recoveryDisposition: disposition)
        }
        let stranded = row("2026-10-16_11-03-44", .interruptedRecordingManual, .nativeResume)
        let resumable = row("2026-10-17_16-30-19", .interruptedRecording, .nativeResume)
        let summarizing = row("2026-10-17_09-00-00", .interrupted, .nativeResume)
        let legacy = row("2026-10-01_09-00-00", .interrupted, .legacyReprocess(markerDigest: "d"))
        let complete = row("2026-10-18_09-00-00", .complete, .none)

        XCTAssertNil(ScarecrowLegacyRecoveryNotice.catalogNotice(for: [complete, summarizing]))
        XCTAssertEqual(
            ScarecrowLegacyRecoveryNotice.catalogNotice(for: [stranded, complete]),
            .init(count: 1, message: "1 recording was interrupted before it finished. Open Recordings and choose Recover to process it."))
        let mixed = ScarecrowLegacyRecoveryNotice.catalogNotice(for: [stranded, resumable, legacy])
        XCTAssertEqual(mixed?.count, 3)
        XCTAssertTrue(mixed?.message.hasPrefix("2 recordings were interrupted before they finished.") == true)
        XCTAssertTrue(mixed?.message.contains("1 interrupted legacy recording needs review.") == true)
        XCTAssertEqual(
            ScarecrowLegacyRecoveryNotice.catalogNotice(for: [legacy])?.message,
            "1 interrupted legacy recording needs review. Open Recordings to review available recovery options.")

        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: root) }
        let library = ScarecrowMacRecordingsViewModel(
            recordingsDirectory: root,
            initialRows: [stranded, resumable, summarizing, legacy, complete])
        library.filter = .recovery
        XCTAssertEqual(Set(library.visibleRows.map(\.id)), [stranded.id, resumable.id, legacy.id])
    }

    fileprivate func mountRoot(_ model: ScarecrowLocalRecorderViewModel) throws -> NSView {
        let suite = "ScarecrowRecoveryNotice.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(suite, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        let nearby = ScarecrowMacNearbyViewModel(keychain: ScarecrowNearbyKeychain(
            service: suite, defaults: defaults, useVolatileStore: true), recordingsDirectory: directory)
        let root = ScarecrowMacContentView(model: model, recordingsDirectory: directory,
            componentClient: ScarecrowComponentClient { role, completion in
                completion(.success(.init(role: role, state: .unknown, observedAt: Date(), source: "synthetic recovery")))
                return {}
            }, componentDraftStorage: defaults, nearbyModel: nearby, initialDestination: .capture)
        let host = NSHostingView(rootView: AnyView(root.defaultAppStorage(defaults)))
        host.frame = NSRect(x: 0, y: 0, width: 1280, height: 800)
        host.appearance = NSAppearance(named: .darkAqua)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        addTeardownBlock { @MainActor in
            window.contentView = nil
            window.close()
            model.disconnect()
            ScarecrowTestSuite.remove(defaults, suite: suite)
            try? FileManager.default.removeItem(at: directory)
        }
        return host
    }

    /// SwiftUI needs AppKit run-loop turns, not just Task yields, to apply model changes.
    fileprivate func drain(_ host: NSView) async {
        let deadline = Date().addingTimeInterval(0.25)
        repeat {
            turn(host)
            try? await Task.sleep(for: .milliseconds(5))
        } while Date() < deadline
        host.layoutSubtreeIfNeeded()
    }

    private func turn(_ host: NSView) {
        host.layoutSubtreeIfNeeded()
        host.window?.displayIfNeeded()
        _ = RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.005))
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
