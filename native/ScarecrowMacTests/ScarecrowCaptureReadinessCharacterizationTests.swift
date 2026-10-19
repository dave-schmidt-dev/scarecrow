import SwiftUI
import XCTest
@_spi(Testing) import ScarecrowShared
@testable import ScarecrowMac

/// Characterization of every Capture readiness derivation, side by side.
///
/// Start enablement (`canStart`, `startGateReason`), the blocked reason, the caption, the hint, the
/// header badge (`recorderAccess`) and the ring action are derived separately and do not always
/// agree. This table pins what each one answers today, row by row, so a consolidation can be proven
/// behavior-preserving. The `testPinsCurrentBehaviorOwnerDecision...` rows record disagreements the
/// owner has not decided on; they must keep passing unchanged and are NOT to be fixed here.
///
/// Known and intentionally unpinned: `start()` re-checks only connection and runtime after the
/// microphone permission prompt resolves, not the routing notice, error or legacy admission.
@MainActor
final class ScarecrowCaptureReadinessCharacterizationTests: XCTestCase {
    /// One row's answers, as plain values so a mismatch prints the whole tuple.
    struct Outcome: Equatable, CustomStringConvertible {
        var canStart: Bool
        var gate: String?
        var blocked: String?
        var caption: String?
        var hint: String
        var badge: String
        var detail: String
        var ring: ScarecrowMacCaptureRingAction?

        var description: String {
            "canStart=\(canStart) gate=\(gate ?? "nil") blocked=\(blocked ?? "nil") caption=\(caption ?? "nil") "
                + "hint=\(hint) badge=\(badge) detail=\(detail) ring=\(ring.map { "\($0)" } ?? "nil")"
        }
    }

    private static let status = "Preparing local recorder"
    private static let unknownSelection = "App selection unknown; refresh audio state before recording."

    // MARK: - Plain precedence rows

    func testReadyBaseline() throws {
        try check("ready", { _ in }, .init(
            canStart: true, gate: nil, blocked: nil, caption: nil,
            hint: "Press Start to capture this Mac.", badge: "READY", detail: Self.status, ring: .start))
    }

    func testConnectionStates() throws {
        try check("disconnected", { $0.connectionState = .disconnected }, .init(
            canStart: false, gate: "The recorder isn’t connected.|Retry", blocked: "The recorder isn’t connected.|Retry",
            caption: "The recorder isn’t connected.|Retry", hint: "Select Retry, then press Start.",
            badge: "NEEDS ACTION", detail: Self.status, ring: nil))
        for state in [ScarecrowBridgeConnectionState.connecting, .restarting(attempt: 2)] {
            try check("\(state)", { $0.connectionState = state }, .init(
                canStart: false, gate: "Connecting to the recorder…", blocked: "Connecting to the recorder…",
                caption: nil, hint: "Start will be available shortly.",
                badge: "CONNECTING", detail: Self.status, ring: nil))
        }
        try check("degraded unknown kind", { $0.connectionState = .degraded("x") }, .init(
            canStart: false, gate: "The recorder isn’t available.|Retry", blocked: "The recorder isn’t available.|Retry",
            caption: nil, hint: "Select Retry, then press Start.",
            badge: "NEEDS ACTION", detail: Self.status, ring: nil))
        let sentence = ScarecrowBridgeFailureKind.socketRefused.plainSentence
        try check("degraded with kind and error", {
            $0.connectionState = .degraded("x")
            $0.degradedFailureKind = .socketRefused
            $0.errorMessage = "boom"
        }, .init(
            canStart: false, gate: "\(sentence)|Retry", blocked: "\(sentence)|Retry", caption: nil,
            hint: "Select Retry, then press Start.", badge: "NEEDS ACTION", detail: "boom", ring: nil))
    }

    func testRuntimeStates() throws {
        try check("recording", { $0.runtimeState = .recording }, .init(
            canStart: false, gate: "A recording is in progress.", blocked: nil, caption: nil,
            hint: "Press Start to capture this Mac.", badge: "ACTIVE", detail: Self.status, ring: .pause))
        try check("paused", { $0.runtimeState = .paused }, .init(
            canStart: false, gate: "A recording is in progress.", blocked: nil, caption: nil,
            hint: "Press Start to capture this Mac.", badge: "PAUSED", detail: Self.status, ring: .resume))
        try check("processing", { $0.runtimeState = .processing }, .init(
            canStart: false, gate: "Finishing the last recording…", blocked: nil, caption: nil,
            hint: "Press Start to capture this Mac.", badge: "PROCESSING", detail: Self.status, ring: nil))
        try check("runtime error", { $0.runtimeState = .error }, .init(
            canStart: false, gate: "The recorder hit an error.|Restart Recorder",
            blocked: "The recorder hit an error.|Restart Recorder",
            caption: "The recorder hit an error.|Restart Recorder", hint: "Select Restart Recorder, then press Start.",
            badge: "NEEDS ACTION", detail: Self.status, ring: nil))
        for state in [ScarecrowBridgeRuntimeState.stopped, .discarded] {
            try check("\(state)", { $0.runtimeState = state }, .init(
                canStart: true, gate: nil, blocked: nil, caption: nil,
                hint: "Press Start to capture this Mac.", badge: "READY", detail: Self.status, ring: .start))
        }
        try check("pause pending", { $0.runtimeState = .recording; $0.isPausing = true }, .init(
            canStart: false, gate: "A recording is in progress.", blocked: nil, caption: nil,
            hint: "Press Start to capture this Mac.", badge: "ACTIVE", detail: Self.status, ring: .pause))
    }

    func testStartAdmissionRows() throws {
        try check("requesting microphone permission", { $0.isRequestingMicrophonePermission = true }, .init(
            canStart: false, gate: "Waiting for microphone access…", blocked: "Waiting for microphone access…",
            caption: nil, hint: "Start will be available shortly.",
            badge: "PREPARING", detail: Self.status, ring: nil))
        try check("starting", { $0.isStarting = true }, .init(
            canStart: false, gate: nil, blocked: nil, caption: nil,
            hint: "Your transcript will appear here.", badge: "PREPARING", detail: Self.status, ring: .start))
    }

    func testRoutingNoticeRows() throws {
        try check("refresh required", { $0.captureRefreshRequired = true }, .init(
            canStart: false, gate: "\(Self.unknownSelection)|Refresh", blocked: "\(Self.unknownSelection)|Refresh",
            caption: "\(Self.unknownSelection)|Refresh", hint: "Select Refresh, then press Start.",
            badge: "CHECK AUDIO", detail: Self.unknownSelection, ring: nil))
        try check("no snapshot", { $0.captureSnapshot = nil }, .init(
            canStart: false, gate: "\(Self.unknownSelection)|Refresh", blocked: "\(Self.unknownSelection)|Refresh",
            caption: "\(Self.unknownSelection)|Refresh", hint: "Select Refresh, then press Start.",
            badge: "CHECK AUDIO", detail: Self.unknownSelection, ring: nil))
        try check("loading preferences", { $0.isLoadingCapturePreferences = true }, .init(
            canStart: false, gate: "Checking app selection before recording…",
            blocked: "Checking app selection before recording…", caption: "Checking app selection before recording…",
            hint: "Start will be available shortly.", badge: "CHECK AUDIO",
            detail: "Checking app selection before recording…", ring: nil))
        try check("unsent routing edit", { $0.captureIntent.routingMode = .all }, .init(
            canStart: false, gate: "Updating app selection before recording…",
            blocked: "Updating app selection before recording…", caption: "Updating app selection before recording…",
            hint: "Start will be available shortly.", badge: "CHECK AUDIO",
            detail: "Updating app selection before recording…", ring: nil))
    }

    func testPrecedenceBetweenBadgeInputs() throws {
        try check("error beats recording", { $0.runtimeState = .recording; $0.errorMessage = "late" }, .init(
            canStart: false, gate: "A recording is in progress.", blocked: nil, caption: nil,
            hint: "Press Start to capture this Mac.", badge: "NEEDS ACTION", detail: "late", ring: .pause))
        try check("starting beats routing notice", { $0.isStarting = true; $0.captureRefreshRequired = true }, .init(
            canStart: false, gate: "\(Self.unknownSelection)|Refresh", blocked: nil, caption: nil,
            hint: "Your transcript will appear here.", badge: "PREPARING", detail: Self.status, ring: .start))
        try check("error beats routing notice", { $0.errorMessage = "e"; $0.captureRefreshRequired = true }, .init(
            canStart: false, gate: "\(Self.unknownSelection)|Refresh", blocked: "\(Self.unknownSelection)|Refresh",
            caption: "\(Self.unknownSelection)|Refresh", hint: "Select Refresh, then press Start.",
            badge: "NEEDS ACTION", detail: "e", ring: nil))
        try check("runtime error beats starting", { $0.runtimeState = .error; $0.isStarting = true }, .init(
            canStart: false, gate: "The recorder hit an error.|Restart Recorder", blocked: nil, caption: nil,
            hint: "Your transcript will appear here.", badge: "NEEDS ACTION", detail: Self.status, ring: .start))
        try check("denied microphone with banner shown", {
            $0.microphonePermissionState = .denied
            $0.showsMicrophoneDeniedNotice = true
        }, .init(
            canStart: true, gate: nil, blocked: "Microphone access is off.|Open Microphone Settings", caption: nil,
            hint: "Select Open Microphone Settings, then press Start.", badge: "READY", detail: Self.status, ring: .start))
    }

    // MARK: - Disagreements: pin current behavior; owner decision

    func testPinsCurrentBehaviorOwnerDecision1ReadyWhileLegacyAdmissionRuns() throws {
        try check("legacy admission", { $0.isCheckingLegacyRecording = true }, .init(
            canStart: false, gate: "Checking a recording before reprocessing…",
            blocked: "Checking a recording before reprocessing…", caption: nil,
            hint: "Start will be available shortly.", badge: "READY", detail: Self.status, ring: nil))
    }

    func testPinsCurrentBehaviorOwnerDecision2ReadyWhileMicrophoneDenied() throws {
        try check("mic denied", { $0.microphonePermissionState = .denied }, .init(
            canStart: true, gate: nil, blocked: "Microphone access is off.|Open Microphone Settings",
            caption: "Microphone access is off.|Open Microphone Settings",
            hint: "Select Open Microphone Settings, then press Start.", badge: "READY", detail: Self.status, ring: .start))
    }

    func testPinsCurrentBehaviorOwnerDecision3NeedsActionWithStartEnabled() throws {
        try check("any error text", { $0.errorMessage = "Synthetic failure" }, .init(
            canStart: true, gate: nil, blocked: nil, caption: nil,
            hint: "Press Start to capture this Mac.", badge: "NEEDS ACTION", detail: "Synthetic failure", ring: .start))
        try check("empty error text is ignored", { $0.errorMessage = "" }, .init(
            canStart: true, gate: nil, blocked: nil, caption: nil,
            hint: "Press Start to capture this Mac.", badge: "READY", detail: Self.status, ring: .start))
    }

    func testPinsCurrentBehaviorOwnerDecision4CheckAudioWithStartEnabled() throws {
        let saved = "Selection saved; app filtering unavailable"
        for mode in ["include", "exclude"] {
            try check("\(mode) not applied", { $0.captureSnapshot = try Self.snapshot(mode: mode) }, .init(
                canStart: true, gate: nil, blocked: nil, caption: nil,
                hint: "Press Start to capture this Mac.", badge: "CHECK AUDIO", detail: saved, ring: .start))
        }
        try check("exclude applied", { $0.captureSnapshot = try Self.snapshot(mode: "exclude", routingState: "active") }, .init(
            canStart: true, gate: nil, blocked: nil, caption: nil,
            hint: "Press Start to capture this Mac.", badge: "READY", detail: Self.status, ring: .start))
    }

    func testPinsCurrentBehaviorOwnerDecision5MicOnlyWithStartEnabled() throws {
        try check("include without apps", { $0.captureSnapshot = try Self.snapshot(mode: "include", includeIDs: []) }, .init(
            canStart: true, gate: nil, blocked: nil, caption: nil,
            hint: "Press Start to capture this Mac.", badge: "MIC ONLY",
            detail: "System audio off: no apps selected", ring: .start))
        try check("filtering unavailable", {
            $0.captureSnapshot = try Self.snapshot(mode: "include", includeIDs: [], appRoutingAvailable: false)
        }, .init(
            canStart: true, gate: nil, blocked: nil, caption: nil,
            hint: "Press Start to capture this Mac.", badge: "MIC ONLY",
            detail: "System audio off: app filtering unavailable", ring: .start))
    }

    func testPinsCurrentBehaviorOwnerDecision6ConnectedUnverifiedWithStartEnabled() throws {
        try check("no capture capabilities", { $0.capabilities = [] }, .init(
            canStart: true, gate: nil, blocked: nil, caption: nil,
            hint: "Press Start to capture this Mac.", badge: "CONNECTED",
            detail: "Capture readiness unverified", ring: .start))
    }

    func testPinsCurrentBehaviorOwnerDecision7RingStartsWhilePendingEvenWhenCanStartIsFalse() throws {
        try check("start pending", { $0.isStarting = true }, .init(
            canStart: false, gate: nil, blocked: nil, caption: nil,
            hint: "Your transcript will appear here.", badge: "PREPARING", detail: Self.status, ring: .start))
    }

    // MARK: - Harness

    /// Applies `setup` to a connected, idle model with a settled "all apps" snapshot, then compares.
    private func check(_ name: String, _ setup: (ScarecrowLocalRecorderViewModel) throws -> Void,
                       _ expected: Outcome, file: StaticString = #filePath, line: UInt = #line) throws {
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        model.announce = { _ in }
        model.runtimeState = .idle
        model.status = Self.status
        model.captureSnapshot = try Self.snapshot(mode: "all")
        try setup(model)
        let access = try root(model).recorderAccess
        let actual = Outcome(
            canStart: model.canStart, gate: Self.describe(model.startGateReason),
            blocked: Self.describe(model.startBlockedReason), caption: Self.describe(model.startCaptionReason),
            hint: model.startHint, badge: access.label, detail: access.detail,
            ring: ScarecrowMacCaptureRingAction.resolve(
                canPause: model.canPause, canResume: model.canResume, canStart: model.canStart,
                isStartPending: model.isStarting, isPausePending: model.isPausing))
        XCTAssertEqual(actual, expected, "row '\(name)'", file: file, line: line)
        model.disconnect()
        for index in bridge.calls.indices where !bridge.completedCalls.contains(index) {
            bridge.finish(index, error: ScarecrowBridgeClientError.commandFailed("synthetic readiness cleanup"))
        }
    }

    private static func describe(_ reason: ScarecrowStartBlockedReason?) -> String? {
        guard let reason else { return nil }
        return reason.remedy.map { "\(reason.message)|\($0.title)" } ?? reason.message
    }

    /// The content view built directly: `recorderAccess` reads only the model, so no hosting is needed.
    private func root(_ model: ScarecrowLocalRecorderViewModel) throws -> ScarecrowMacContentView {
        let suite = "ScarecrowCaptureReadinessCharacterization.\(UUID().uuidString)"
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        let directory = FileManager.default.temporaryDirectory.appendingPathComponent(suite, isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
        addTeardownBlock { @MainActor in
            defaults.removePersistentDomain(forName: suite)
            try? FileManager.default.removeItem(at: directory)
        }
        return ScarecrowMacContentView(
            model: model, recordingsDirectory: directory,
            componentClient: ScarecrowComponentClient { role, completion in
                completion(.success(.init(role: role, state: .unknown, observedAt: Date(), source: "synthetic readiness")))
                return {}
            }, componentDraftStorage: defaults,
            nearbyModel: ScarecrowMacNearbyViewModel(
                keychain: ScarecrowNearbyKeychain(service: suite, defaults: defaults, useVolatileStore: true),
                recordingsDirectory: directory),
            recordingsModel: ScarecrowMacRecordingsViewModel(recordingsDirectory: directory),
            initialDestination: .capture)
    }

    /// The shared capture fixture with the fields the readiness rows vary.
    private static func snapshot(mode: String, routingState: String = "unsupported", includeIDs: [String]? = nil,
                                 appRoutingAvailable: Bool? = nil) throws -> ScarecrowCaptureSnapshot {
        let original = try CaptureFakeBridge.snapshot(revision: 2, routingMode: mode)
        var payload = try XCTUnwrap(JSONSerialization.jsonObject(with: JSONEncoder().encode(original)) as? [String: Any])
        var preferences = try XCTUnwrap(payload["preferences"] as? [String: Any])
        if let includeIDs { preferences["include_bundle_ids"] = includeIDs }
        payload["preferences"] = preferences
        var routing = try XCTUnwrap(payload["routing"] as? [String: Any])
        routing["state"] = routingState
        payload["routing"] = routing
        if let appRoutingAvailable { payload["app_routing_available"] = appRoutingAvailable }
        return try JSONDecoder().decode(ScarecrowCaptureSnapshot.self, from: JSONSerialization.data(withJSONObject: payload))
    }
}
