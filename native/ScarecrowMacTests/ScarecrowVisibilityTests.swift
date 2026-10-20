import AppKit
import Foundation
import ScarecrowShared
import XCTest
@testable import ScarecrowMac

/// The capture screen always says why Start can't run and how to fix it, a
/// pending Start reads as Starting…, failures land on their fix, and the Help
/// menu's diagnostics carry no private text.
@MainActor
final class ScarecrowVisibilityTests: XCTestCase {
    // MARK: - Start readiness

    func testStartIsEitherEnabledOrExplainedInEveryIdleState() {
        let connections: [ScarecrowBridgeConnectionState] = [
            .disconnected, .connecting, .restarting(attempt: 1, maximum: 3),
            .degraded(.init(phase: .restartExhausted, errorKind: .heartbeatTimeout, elapsedMilliseconds: 0)), .connected,
        ]
        for connection in connections {
            for runtime in [ScarecrowBridgeRuntimeState.idle, .stopped, .discarded, .error] {
                for permission in [ScarecrowMacMicrophonePermissionState.allowed, .denied] {
                    let model = Self.model(permission: permission)
                    model.apply(connection: connection)
                    model.applyRuntimeState(runtime)
                    XCTAssertTrue(model.canStart || model.startBlockedReason != nil,
                                  "\(connection) \(runtime) \(permission) disables Start silently")
                    if !model.canStart {
                        XCTAssertNotEqual(model.startHint, "Press Start to capture this Mac.")
                    }
                }
            }
        }
    }

    func testEachBlockedReasonNamesItsFix() {
        let model = Self.model()
        model.apply(connection: .disconnected)
        XCTAssertEqual(model.startBlockedReason, .init("The recorder isn’t connected.", remedy: .retryRecorder))
        XCTAssertEqual(model.startHint, "Select Retry, then press Start.")

        model.apply(connection: .degraded(.init(
            phase: .heartbeat, errorKind: .heartbeatTimeout, elapsedMilliseconds: 9)))
        XCTAssertEqual(model.startBlockedReason, .init("The recorder stopped responding.", remedy: .retryRecorder))

        model.apply(connection: .connecting)
        XCTAssertEqual(model.startBlockedReason, .init("Connecting to the recorder…"))
        XCTAssertEqual(model.startHint, "Start will be available shortly.")

        model.apply(connection: .connected)
        model.applyRuntimeState(.idle)
        XCTAssertNil(model.startBlockedReason)
        XCTAssertTrue(model.canStart)
        XCTAssertEqual(model.startHint, "Press Start to capture this Mac.")

        model.applyRuntimeState(.error)
        XCTAssertEqual(model.startBlockedReason?.remedy, .restartRecorder)
        XCTAssertFalse(model.canStart)

        model.applyRuntimeState(.recording)
        XCTAssertNil(model.startBlockedReason, "A live recording owns the screen; nothing is blocked")
    }

    func testDeniedMicrophoneDisablesStartUntilAccessIsBack() {
        let model = Self.model(permission: .denied)
        model.apply(connection: .connected)
        model.applyRuntimeState(.idle)
        XCTAssertFalse(model.canStart, "Start would fail without the microphone")
        XCTAssertEqual(model.startBlockedReason?.remedy, .openMicrophoneSettings)
        XCTAssertEqual(model.startHint, "Select Open Microphone Settings, then press Start.")
        model.start()
        XCTAssertFalse(model.isStarting)
        // Returning to Scarecrow re-reads the permission; granted access re-enables Start.
        model.microphonePermissionState = .allowed
        XCTAssertTrue(model.canStart)
    }

    func testPendingStartIsNotReportedAsBlocked() {
        let model = Self.model()
        model.apply(connection: .connected)
        model.applyRuntimeState(.idle)
        model.isStarting = true
        XCTAssertFalse(model.canStart)
        XCTAssertNil(model.startBlockedReason)
        XCTAssertEqual(model.startHint, "Your transcript will appear here.",
                       "The ring and capsule already say Starting…")
    }

    func testCaptionDefersToTheSurfaceThatAlreadySaysIt() {
        let model = Self.model(permission: .denied)
        model.apply(connection: .degraded(.init(
            phase: .disconnect, errorKind: .socketRefused, elapsedMilliseconds: 0)))
        XCTAssertNotNil(model.startBlockedReason)
        XCTAssertNil(model.startCaptionReason, "The recovery banner already explains a degraded recorder")

        model.apply(connection: .connecting)
        XCTAssertNil(model.startCaptionReason, "The progress capsule already says Connecting")

        model.apply(connection: .connected)
        model.applyRuntimeState(.idle)
        XCTAssertEqual(model.startCaptionReason?.remedy, .openMicrophoneSettings)
        model.showsMicrophoneDeniedNotice = true
        XCTAssertNil(model.startCaptionReason, "The microphone banner already explains it")
    }

    func testRemedyRunsItsFix() {
        let bridge = VisibilityBridge()
        let model = ScarecrowLocalRecorderViewModel(bridge: bridge)
        var opened = 0
        model.performStartRemedy(.openMicrophoneSettings) { opened += 1 }
        XCTAssertEqual(opened, 1)
        XCTAssertEqual(bridge.disconnectCount, 0)
        model.performStartRemedy(.restartRecorder) { opened += 1 }
        XCTAssertEqual(bridge.disconnectCount, 1, "Restart Recorder reconnects the bridge")
        XCTAssertEqual(opened, 1)
    }

    // MARK: - Microphone banner

    func testDeniedStartShowsTheBannerUntilDismissedOrGranted() async throws {
        let permission = FakeMicrophonePermission(state: .notRequested, requestedState: .denied)
        let model = ScarecrowLocalRecorderViewModel(bridge: VisibilityBridge(), microphonePermission: permission)
        model.apply(connection: .connected)
        model.applyRuntimeState(.idle)

        model.start()
        try await waitUntil { !model.isRequestingMicrophonePermission }
        XCTAssertTrue(model.showsMicrophoneDeniedNotice)
        XCTAssertEqual(model.errorMessage, ScarecrowLocalRecorderViewModel.microphoneDeniedCopy)

        model.dismissMicrophoneDeniedNotice()
        XCTAssertFalse(model.showsMicrophoneDeniedNotice)
        XCTAssertNil(model.errorMessage)

        model.start()
        XCTAssertFalse(model.isStarting, "Denied access disables Start; the caption carries the fix")
        XCTAssertFalse(model.showsMicrophoneDeniedNotice)
        XCTAssertEqual(model.startCaptionReason?.remedy, .openMicrophoneSettings)
        let granted = FakeMicrophonePermission(granted: true)
        let regranted = ScarecrowLocalRecorderViewModel(bridge: VisibilityBridge(), microphonePermission: granted)
        regranted.showsMicrophoneDeniedNotice = true
        regranted.setRecorderNotice(.microphoneDenied)
        regranted.refreshMicrophonePermission()
        XCTAssertFalse(regranted.showsMicrophoneDeniedNotice, "Returning with access granted retires the banner")
        XCTAssertNil(regranted.errorMessage)
    }

    func testMicrophoneRetirementPreservesLaterIndependentErrorWithIdenticalCopy() async throws {
        for grantAccess in [false, true] {
            let permission = MutableVisibilityPermission()
            let model = ScarecrowLocalRecorderViewModel(bridge: VisibilityBridge(), microphonePermission: permission)
            model.apply(connection: .connected)
            model.applyRuntimeState(.idle)
            model.start()
            try await waitUntil { !model.isRequestingMicrophonePermission }
            XCTAssertEqual(model.recorderNotice?.kind, .microphonePermissionDenied)
            let independentError = ScarecrowLocalRecorderViewModel.microphoneDeniedCopy
            model.errorMessage = independentError
            if grantAccess {
                permission.recordingPermission = .allowed
                model.refreshMicrophonePermission()
            } else {
                model.dismissMicrophoneDeniedNotice()
            }
            XCTAssertFalse(model.showsMicrophoneDeniedNotice)
            XCTAssertEqual(model.errorMessage, independentError)
            XCTAssertNil(model.recorderNotice)
        }
    }

    func testMicrophoneSettingsOpensThePrivacyPane() {
        var opened: [URL] = []
        var fellBack = 0
        XCTAssertTrue(ScarecrowMacSystemSettings.openMicrophonePrivacy(
            open: { opened.append($0); return true }, fallback: { fellBack += 1 }))
        XCTAssertEqual(opened.map(\.absoluteString),
                       ["x-apple.systempreferences:com.apple.preference.security?Privacy_Microphone"])
        XCTAssertEqual(fellBack, 0)

        XCTAssertFalse(ScarecrowMacSystemSettings.openMicrophonePrivacy(
            open: { _ in false }, fallback: { fellBack += 1 }))
        XCTAssertEqual(fellBack, 1, "A refused pane link still opens System Settings")
    }

    // MARK: - Starting ring

    func testRingReadsStartingWhileStartIsPending() {
        typealias Ring = ScarecrowMacCaptureRingAction
        XCTAssertEqual(Ring.title(for: .start, isStartPending: true, isPausePending: false), "Starting…")
        XCTAssertEqual(Ring.accessibilityLabel(for: .start, isStartPending: true, isPausePending: false),
                       "Starting recording")
        XCTAssertEqual(Ring.title(for: .start, isStartPending: false, isPausePending: false), "Start")
        XCTAssertEqual(Ring.title(for: .pause, isStartPending: false, isPausePending: true), "Pausing…")
        XCTAssertEqual(Ring.title(for: .resume, isStartPending: false, isPausePending: false), "Resume")
        XCTAssertNil(Ring.resolve(canPause: false, canResume: false, canStart: false))
        XCTAssertEqual(Ring.title(for: nil, isStartPending: true, isPausePending: false), "Starting…")
    }

    // MARK: - Recorder failure copy

    func testEveryFailureKindHasOneTypedPlainSentence() {
        let kinds: [ScarecrowBridgeFailureKind] = [
            .launcherUnavailable, .childLaunchFailed, .childExitedBeforeBind,
            .childExitedBeforeAcknowledgement, .socketRefused, .staleEndpoint,
            .socketReadinessTimeout, .acknowledgementTimeout, .acknowledgementMissing,
            .acknowledgementInvalid, .peerDisconnected, .heartbeatTimeout, .restartExhausted,
        ]
        for kind in kinds {
            let diagnostic = ScarecrowBridgeDiagnostic(
                phase: .childLaunch, errorKind: kind, exitStatus: 1, elapsedMilliseconds: 5)
            let notice = ScarecrowRecorderNotice.connectionDegraded(diagnostic)
            XCTAssertEqual(diagnostic.errorKind, kind)
            XCTAssertTrue(notice.message.hasPrefix(kind.plainSentence))
            XCTAssertFalse(notice.message.contains(diagnostic.presentation))
            XCTAssertTrue(kind.plainSentence.hasSuffix("."))
            XCTAssertFalse(kind.plainSentence.contains("="))
        }
    }

    // MARK: - Failed Process step

    func testFailedRunKeepsItsRecordingForOpenInRecordings() throws {
        let model = Self.model()
        model.apply(event: try Self.pipelineFinished(success: false, address: "2026-10-18_meeting"))
        XCTAssertEqual(model.failedRecordingAddress, "2026-10-18_meeting")

        model.apply(event: try Self.pipelineFinished(success: true, address: "2026-10-18_meeting"))
        XCTAssertNil(model.failedRecordingAddress, "A later clean run must not keep the old failure")

        model.apply(event: try Self.pipelineFinished(success: false, address: "gone", discarded: true))
        XCTAssertNil(model.failedRecordingAddress, "A discarded recording has nothing to open")
    }

    func testFailedStepSpeaksPlainCopyAndKeepsTheErrorClass() {
        let failed = ScarecrowProcessingStep(
            step: .diarize, state: .failed, index: 3, total: 7, elapsed: 12.6,
            error: "RuntimeError during diarize")
        XCTAssertEqual(ScarecrowProcessStepRow.note(for: failed), "This step didn’t finish")
        XCTAssertEqual(ScarecrowProcessStepRow.errorClass(for: failed), "RuntimeError")
    }

    func testFailedSummaryStepShowsItsReasonPhrase() {
        let failed = ScarecrowProcessingStep(
            step: .generate, state: .failed, index: 5, total: 7,
            detail: "the summary model timed out", elapsed: 30,
            error: "SummaryTimeoutError during generate")
        XCTAssertEqual(ScarecrowProcessStepRow.note(for: failed),
                       "This step didn’t finish: the summary model timed out")
        XCTAssertEqual(ScarecrowProcessStepRow.errorClass(for: failed), "SummaryTimeoutError")
    }

    // MARK: - Report retry

    func testReportRetrySurvivesEditingGoalAndCadenceAfterAFailedLoad() async throws {
        var attempts = 0
        let model = ScarecrowRecordingReportViewModel(root: FileManager.default.temporaryDirectory) { name, _, id in
            XCTAssertEqual(name, "recording_report_templates")
            attempts += 1
            if attempts == 1 { throw ScarecrowBridgeClientError.invalidFrame }
            return .init(requestID: id, command: name, ok: true, state: "stopped", payload: Self.templatePayload)
        }
        await model.loadTemplates()
        model.goal = "Agree the launch date"
        model.cadence = "Weekly"
        XCTAssertNotNil(model.errorMessage, "Edits must not hide why templates are missing")
        XCTAssertEqual(model.primaryActionTitle, "Retry")
        XCTAssertTrue(model.canGenerate, "Retry must stay pressable after edits")

        let (row, document) = Self.reportFixture()
        await model.primaryAction(row: row, document: document)
        XCTAssertEqual(attempts, 2)
        XCTAssertEqual(model.templates.map(\.id), ["meeting-report"])
        XCTAssertNil(model.errorMessage)
        XCTAssertFalse(model.templateLoadFailed)
        XCTAssertEqual(model.primaryActionTitle, "Generate Report")
    }

    func testOverlappingTemplateReloadsShareOneRequest() async throws {
        var attempts = 0
        var release: CheckedContinuation<Void, Never>?
        let model = ScarecrowRecordingReportViewModel(root: FileManager.default.temporaryDirectory) { name, _, id in
            attempts += 1
            if attempts == 1 {
                await withCheckedContinuation { release = $0 }
                throw ScarecrowBridgeClientError.invalidFrame
            }
            return .init(requestID: id, command: name, ok: true, state: "stopped", payload: Self.templatePayload)
        }
        let first = Task { await model.loadTemplates() }
        while release == nil { await Task.yield() }
        XCTAssertTrue(model.isLoadingTemplates)
        XCTAssertFalse(model.canGenerate, "Retry waits for the load in flight")
        let second = Task { await model.loadTemplates() }
        await Task.yield()
        release?.resume()
        await first.value; await second.value
        XCTAssertEqual(attempts, 1, "An overlapping Retry joins the load in flight")
        XCTAssertTrue(model.templateLoadFailed)

        await model.loadTemplates()
        XCTAssertEqual(attempts, 2)
        XCTAssertNil(model.errorMessage, "The later success is never overwritten by the earlier failure")
        XCTAssertFalse(model.isLoadingTemplates)
    }

    /// A row and document only; a template reload never reads them.
    private static func reportFixture() -> (ScarecrowMacRecordingRow, ScarecrowRecordingDocument) {
        let root = FileManager.default.temporaryDirectory
        let row = ScarecrowMacRecordingRow(id: "session", canonicalDirectoryName: "session", recordedAt: Date(),
            source: .local, byteCount: nil, location: .mac, transferBadge: nil, enabledActions: [],
            audioURL: root.appendingPathComponent("session/audio.wav"))
        let document = ScarecrowRecordingDocument(sessionID: "session", sourceSHA256: String(repeating: "a", count: 64),
            revision: 2, entries: [], projectionDigest: String(repeating: "b", count: 64),
            inputDigest: String(repeating: "c", count: 64))
        return (row, document)
    }

    private static let templatePayload: [String: Any] = [
        "schema_version": 1, "templates": [["id": "meeting-report", "label": "Meeting report"]],
    ]

    // MARK: - Help menu

    func testCopyDiagnosticsCarriesOnlyAllowlistedFields() {
        let model = Self.model(permission: .denied)
        let diagnostic = ScarecrowBridgeDiagnostic(
            phase: .heartbeat, errorKind: .heartbeatTimeout, elapsedMilliseconds: 9)
        model.apply(connection: .degraded(diagnostic))
        model.errorMessage = "Failed at /Users/secret-owner/private/session token=abc"

        let report = ScarecrowMacDiagnostics.report(ScarecrowMacDiagnostics.snapshot(
            of: model, info: ["CFBundleShortVersionString": "1.2.3", "CFBundleVersion": "45"],
            osVersion: OperatingSystemVersion(majorVersion: 27, minorVersion: 0, patchVersion: 1)))

        XCTAssertEqual(report, """
            Scarecrow 1.2.3 (45)
            macOS: 27.0.1
            Recorder connection: unavailable
            Recorder problem: The recorder stopped responding. (heartbeat-timeout)
            Recorder state: idle
            Microphone access: denied
            """)
        for secret in ["/Users", "secret-owner", "token", "restart-exhausted"] {
            XCTAssertFalse(report.contains(secret), "Diagnostics leaked \(secret)")
        }
    }

    func testLogFoldersFollowTheLauncherCheckout() throws {
        let app = URL(fileURLWithPath: "/var/empty/app-logs", isDirectory: true)
        let folders = ScarecrowMacDiagnostics.logDirectories(
            appLogDirectory: app, launcherCommand: ["/opt/checkout/native/../scripts/native_bridge_launch.sh"])
        XCTAssertEqual(folders.map(\.path), ["/var/empty/app-logs", "/opt/checkout/.logs"])
        XCTAssertEqual(
            ScarecrowMacDiagnostics.logDirectories(appLogDirectory: nil, launcherCommand: ["relative.sh"]), [])

        let existing = try temporaryDirectory(for: self)
        var revealed: [URL] = []
        let shown = ScarecrowMacDiagnostics.showLogsInFinder(
            directories: [existing, existing.appendingPathComponent("missing")]) { revealed = $0 }
        XCTAssertEqual(shown, [existing])
        XCTAssertEqual(revealed, [existing], "Only folders that exist are revealed")
    }

    func testFileSinkFlushesInfoAtOnceWhenAsked() throws {
        let directory = try temporaryDirectory(for: self)
        let record = ScarecrowLogRecord(timestamp: Date(), level: .info, category: "ui", message: "lifecycle line")

        let buffered = try ScarecrowFileLogSink(directory: directory, name: "buffered.log")
        buffered.write(record)
        let bufferedText = (try? String(contentsOf: buffered.fileURL, encoding: .utf8)) ?? ""
        XCTAssertFalse(bufferedText.contains("lifecycle line"), "The default sink still buffers INFO")

        let eager = try ScarecrowFileLogSink(directory: directory, name: "eager.log", flushLevel: .info)
        eager.write(record)
        let deadline = Date().addingTimeInterval(2)
        var eagerText = ""
        repeat {
            eagerText = (try? String(contentsOf: eager.fileURL, encoding: .utf8)) ?? ""
        } while !eagerText.contains("lifecycle line") && Date() < deadline
        XCTAssertTrue(eagerText.contains("lifecycle line"), "INFO is written without waiting for a flush")
    }

    /// Eager INFO writes land on a background queue; across rotations none is
    /// lost or reordered, and `flush()` returns only once they are all on disk.
    func testEagerInfoKeepsEveryLineInOrderAcrossRotations() throws {
        let directory = try temporaryDirectory(for: self)
        let sink = try ScarecrowFileLogSink(
            directory: directory, maximumBytes: 4 << 10, retainedFiles: 8, flushLevel: .info)
        for index in 0..<200 {
            sink.write(.init(timestamp: Date(), level: .info, category: "ui",
                             message: "line \(index) \(String(repeating: "x", count: 40))"))
        }
        sink.flush()
        let text = try sink.rotatedURLs.reversed()
            .filter { FileManager.default.fileExists(atPath: $0.path) }
            .map { try String(contentsOf: $0, encoding: .utf8) }.joined()
        let numbers = text.split(separator: "\n").compactMap { line in
            line.split(separator: " ").drop { $0 != "line" }.dropFirst().first.flatMap { Int($0) }
        }
        XCTAssertEqual(numbers, Array(0..<200))
        XCTAssertTrue(FileManager.default.fileExists(atPath: sink.fileURL.appendingPathExtension("1").path))
    }

    // MARK: - Fixtures

    private static func model(
        permission: ScarecrowMacMicrophonePermissionState = .allowed
    ) -> ScarecrowLocalRecorderViewModel {
        ScarecrowLocalRecorderViewModel(
            bridge: VisibilityBridge(),
            microphonePermission: FakeMicrophonePermission(state: permission, requestedState: permission))
    }

    private static func pipelineFinished(
        success: Bool, address: String, discarded: Bool = false
    ) throws -> ScarecrowBridgeEvent {
        let payload = try JSONSerialization.data(withJSONObject: [
            "type": "event", "event": "pipeline_finished", "state": "stopped",
            "payload": ["success": success, "discarded": discarded, "recording_address": address],
        ])
        return try XCTUnwrap(ScarecrowBridgeFrameParser.parse(payload))
    }

    private func waitUntil(_ condition: @MainActor () -> Bool) async throws {
        let deadline = Date().addingTimeInterval(2)
        while !condition(), Date() < deadline { try await Task.sleep(for: .milliseconds(2)) }
        XCTAssertTrue(condition())
    }
}

@MainActor
private final class VisibilityBridge: ScarecrowBridgeServing {
    var onEvent: ((ScarecrowBridgeEvent) -> Void)?
    var onConnectionState: ((ScarecrowBridgeConnectionState) -> Void)?
    private(set) var disconnectCount = 0

    func connect() async {}
    func disconnect() { disconnectCount += 1 }
    func reconfigure(recordingsDirectory: URL) async {}
    func send(command: String, payload: [String: String]) async throws {}
    func sendDecision(
        _ request: ScarecrowBridgeDecisionRequest, value: String, accepted: Bool, note: String?
    ) async throws {}
}

@MainActor
private final class MutableVisibilityPermission: ScarecrowMacMicrophonePermissionProviding {
    var recordingPermission: ScarecrowMacMicrophonePermissionState = .notRequested
    func requestRecordingPermission() async -> Bool {
        recordingPermission = .denied
        return false
    }
}
