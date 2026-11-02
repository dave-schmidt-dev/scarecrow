import SwiftUI
import XCTest
@_spi(Testing) import ScarecrowShared
@testable import ScarecrowMac

/// Every Capture readiness derivation, side by side.
///
/// Start enablement (`canStart`, `startGateReason`), the blocked reason, the caption, the hint, the
/// header badge (`recorderAccess`) and the ring action must agree: the badge never reads READY (or
/// MIC ONLY or CONNECTED) while Start is off, and the ring offers Start only when `canStart` does.
/// The `testAgreement...` rows cover the cases where they used to disagree. `start()` re-reading
/// the whole gate after the microphone prompt is covered in `ScarecrowCaptureStartRoutingTests`.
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
    private static let micOff = "Microphone access is off.|Open Microphone Settings"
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
        for state in [ScarecrowBridgeConnectionState.connecting, .restarting(attempt: 2, maximum: 3)] {
            try check("\(state)", { $0.connectionState = state }, .init(
                canStart: false, gate: "Connecting to the recorder…", blocked: "Connecting to the recorder…",
                caption: nil, hint: "Start will be available shortly.",
                badge: "CONNECTING", detail: Self.status, ring: nil))
        }
        try check("degraded peer disconnect", {
            $0.connectionState = .degraded(.init(
                phase: .disconnect, errorKind: .peerDisconnected, elapsedMilliseconds: 0))
            $0.degradedFailureKind = .peerDisconnected
        }, .init(
            canStart: false, gate: "The recorder stopped unexpectedly.|Retry", blocked: "The recorder stopped unexpectedly.|Retry",
            caption: nil, hint: "Select Retry, then press Start.",
            badge: "NEEDS ACTION", detail: Self.status, ring: nil))
        let sentence = ScarecrowBridgeFailureKind.socketRefused.plainSentence
        try check("degraded with kind and error", {
            $0.connectionState = .degraded(.init(
                phase: .disconnect, errorKind: .socketRefused, elapsedMilliseconds: 0))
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
            hint: "Your transcript will appear here.", badge: "PREPARING", detail: Self.status, ring: nil))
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
            hint: "Your transcript will appear here.", badge: "PREPARING", detail: Self.status, ring: nil))
        try check("error beats routing notice", { $0.errorMessage = "e"; $0.captureRefreshRequired = true }, .init(
            canStart: false, gate: "\(Self.unknownSelection)|Refresh", blocked: "\(Self.unknownSelection)|Refresh",
            caption: "\(Self.unknownSelection)|Refresh", hint: "Select Refresh, then press Start.",
            badge: "NEEDS ACTION", detail: "e", ring: nil))
        try check("runtime error beats starting", { $0.runtimeState = .error; $0.isStarting = true }, .init(
            canStart: false, gate: "The recorder hit an error.|Restart Recorder", blocked: nil, caption: nil,
            hint: "Your transcript will appear here.", badge: "NEEDS ACTION", detail: Self.status, ring: nil))
        try check("denied microphone with banner shown", {
            $0.microphonePermissionState = .denied
            $0.showsMicrophoneDeniedNotice = true
        }, .init(
            canStart: false, gate: Self.micOff, blocked: Self.micOff, caption: nil,
            hint: "Select Open Microphone Settings, then press Start.", badge: "NEEDS ACTION",
            detail: "Microphone access is off.", ring: nil))
    }

    // MARK: - Agreement between the badge, the ring and Start

    func testAgreement1LegacyAdmissionReadsChecking() throws {
        try check("legacy admission", { $0.isCheckingLegacyRecording = true }, .init(
            canStart: false, gate: "Checking a recording before reprocessing…",
            blocked: "Checking a recording before reprocessing…", caption: nil,
            hint: "Start will be available shortly.", badge: "CHECKING",
            detail: "Checking a recording before reprocessing…", ring: nil))
    }

    func testAgreement2DeniedMicrophoneNeedsActionAndDisablesStart() throws {
        try check("mic denied", { $0.microphonePermissionState = .denied }, .init(
            canStart: false, gate: Self.micOff, blocked: Self.micOff, caption: Self.micOff,
            hint: "Select Open Microphone Settings, then press Start.", badge: "NEEDS ACTION",
            detail: "Microphone access is off.", ring: nil))
        try check("routing notice outranks mic denied", {
            $0.microphonePermissionState = .denied
            $0.captureRefreshRequired = true
        }, .init(
            canStart: false, gate: "\(Self.unknownSelection)|Refresh", blocked: "\(Self.unknownSelection)|Refresh",
            caption: "\(Self.unknownSelection)|Refresh", hint: "Select Refresh, then press Start.",
            badge: "CHECK AUDIO", detail: Self.unknownSelection, ring: nil))
    }

    func testAgreement3NonBlockingErrorLeavesBadgeAndStartToReadiness() throws {
        try check("any error text", { $0.errorMessage = "Synthetic failure" }, .init(
            canStart: true, gate: nil, blocked: nil, caption: nil,
            hint: "Press Start to capture this Mac.", badge: "READY", detail: Self.status, ring: .start))
        try check("empty error text is ignored", { $0.errorMessage = "" }, .init(
            canStart: true, gate: nil, blocked: nil, caption: nil,
            hint: "Press Start to capture this Mac.", badge: "READY", detail: Self.status, ring: .start))
    }

    func testAgreement4UnconfirmedFilterIsMicOnlyAndPendingFilterDisablesStart() throws {
        let saved = "Selection saved; app filtering unavailable"
        for mode in ["include", "exclude"] {
            for state in ["unsupported", "failed"] {
                try check("\(mode) \(state)", { $0.captureSnapshot = try Self.snapshot(mode: mode, routingState: state) }, .init(
                    canStart: true, gate: nil, blocked: nil, caption: nil,
                    hint: "Press Start to capture this Mac.", badge: "MIC ONLY",
                    detail: state == "unsupported" ? saved : "App selection failed: system audio off",
                    ring: .start))
            }
            let pending = "Updating app selection before recording…"
            try check("\(mode) pending", { $0.captureSnapshot = try Self.snapshot(mode: mode, routingState: "pending") }, .init(
                canStart: false, gate: "\(pending)|Refresh", blocked: "\(pending)|Refresh", caption: "\(pending)|Refresh",
                hint: "Select Refresh, then press Start.", badge: "CHECK AUDIO", detail: pending, ring: nil))
        }
        try check("exclude applied", { $0.captureSnapshot = try Self.snapshot(mode: "exclude", routingState: "active") }, .init(
            canStart: true, gate: nil, blocked: nil, caption: nil,
            hint: "Press Start to capture this Mac.", badge: "READY", detail: Self.status, ring: .start))
    }

    func testAgreement5MicOnlyKeepsStartEnabled() throws {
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

    /// Not changed: a recorder without capture preferences can never report routing, so disabling
    /// Start "until verified" would lock it out for good. The bridge delivers capabilities in the
    /// same turn as `.connected`, so there is no transient unverified window to wait out.
    func testAgreement6RecorderWithoutCapturePreferencesStaysStartable() throws {
        try check("no capture capabilities", { $0.capabilities = [] }, .init(
            canStart: true, gate: nil, blocked: nil, caption: nil,
            hint: "Press Start to capture this Mac.", badge: "CONNECTED",
            detail: "Capture readiness unverified", ring: .start))
    }

    func testAgreement7RingOffersNothingWhileStartIsPending() throws {
        try check("start pending", { $0.isStarting = true }, .init(
            canStart: false, gate: nil, blocked: nil, caption: nil,
            hint: "Your transcript will appear here.", badge: "PREPARING", detail: Self.status, ring: nil))
    }

    func testCallAdjustmentStaysNeutralAndPreservesGenuineWarnings() throws {
        let model = CaptureFakeBridge.model(CaptureFakeBridge())
        defer { model.disconnect() }
        model.runtimeState = .recording
        func event(_ name: String, _ message: String) throws -> ScarecrowBridgeEvent {
            let frame: [String: Any] = ["type": "event", "event": name,
                                        "payload": ["text": message]]
            return try XCTUnwrap(ScarecrowBridgeFrameParser.parse(JSONSerialization.data(withJSONObject: frame)))
        }
        try model.apply(event: event("status", "Microphone adjusted for call"))
        XCTAssertNil(model.errorMessage)
        XCTAssertEqual(model.recorderAccess.label, "ACTIVE")
        XCTAssertEqual(model.status, "Microphone adjusted for call")
        try model.apply(event: event("warning", "Microphone is sending only silence."))
        XCTAssertNotNil(model.errorMessage)
        XCTAssertEqual(model.recorderAccess.label, "NEEDS ACTION")
        try model.apply(event: event("status", "Microphone adjusted for call"))
        XCTAssertNotNil(model.errorMessage, "An informational adjustment must not clear a genuine warning")
        XCTAssertEqual(model.recorderAccess.label, "NEEDS ACTION")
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
        let view = try root(model)
        let access = view.recorderAccess
        // The Settings Access card must show the Capture badge verbatim, and never a
        // start-ready label while Start is off.
        XCTAssertEqual(view.captureAccess, access, "Settings card, row '\(name)'", file: file, line: line)
        if !model.canStart {
            XCTAssertFalse(["READY", "MIC ONLY", "CONNECTED"].contains(view.captureAccess.label),
                           "Settings card reads \(view.captureAccess.label) while Start is off, row '\(name)'",
                           file: file, line: line)
        }
        let actual = Outcome(
            canStart: model.canStart, gate: Self.describe(model.startGateReason),
            blocked: Self.describe(model.startBlockedReason), caption: Self.describe(model.startCaptionReason),
            hint: model.startHint, badge: access.label, detail: access.detail,
            ring: ScarecrowMacCaptureRingAction.resolve(
                canPause: model.canPause, canResume: model.canResume, canStart: model.canStart,
                isPausePending: model.isPausing))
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
            ScarecrowTestSuite.remove(defaults, suite: suite)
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
