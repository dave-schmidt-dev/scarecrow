import Combine
import Foundation
import ScarecrowShared

/// The Capture screen's audio controls: the recorder's capture snapshot, the owner's unsent
/// edits, and the ordered read/update engine behind them. The recorder view model owns one
/// instance and forwards its members; its `objectWillChange` is relayed into the view model's, so
/// views that observe only the view model still redraw.
@MainActor
final class ScarecrowCaptureControlsModel: ObservableObject {
    struct CaptureRequest {
        let epoch: Int
        let command: String
        let revision: Int?
        var failed = false
        var stagedEvent: ScarecrowBridgeEvent?
        var responseID: String?
        var ambiguous = false
    }
    struct CaptureBootstrap {
        let epoch: Int
        let deadline: ContinuousClock.Instant
        var attempts = 1
        var retryAvailable = true
        var retryQueued = false
    }

    weak var host: (any ScarecrowCaptureControlsHost)?

    @Published var showsAudioControls = false
    @Published var captureSnapshot: ScarecrowCaptureSnapshot?
    @Published var captureIntent = ScarecrowCapturePreferenceEdit()
    @Published var pendingInputID: Int?
    @Published var pendingMicMute: Bool?
    @Published var pendingSystemMute: Bool?
    @Published var captureNotice: String?
    @Published var isLoadingCapturePreferences = false
    var captureBootstrap: CaptureBootstrap?
    var captureEpoch = 0
    private var audioIntentRevision = 0
    private var audioIntentTokens: [String: Int] = [:]
    private(set) var captureRequest: CaptureRequest?
    var pendingCaptureRead = false
    var queuedCaptureEdit: ScarecrowCapturePreferenceEdit?
    var captureRefreshRequired = false
    private var captureSeenRequestIDs: [String] = []
    private(set) var captureGenerationFloor: Int?
    private var capturePreferenceRevisionFloor: Int?
    private var captureInventoryRevisionFloor: Int?
    /// Runtime-state fence and feature-resync bounds. They live here, with the other
    /// reply bookkeeping, because the recorder model's stored properties are fixed;
    /// neither is reset by `resetCaptureControls()`, which a capability change calls.
    var stateFence = ScarecrowRuntimeStateFence()
    var featureResyncGate = ScarecrowFeatureResyncGate()

    private var connectionState: ScarecrowBridgeConnectionState { host?.connectionState ?? .disconnected }
    private var capabilities: Set<String> { host?.capabilities ?? [] }
    private var isStarting: Bool { host?.isStarting ?? false }
    private var startLifecycleLeaseActive: Bool { host?.startLifecycleLeaseActive ?? false }

    var supportsCapturePreferences: Bool {
        connectionState == .connected && capabilities.isSuperset(of: ["capture_snapshot", "capture_preferences_update"])
    }
    var supportsRoutingDetails: Bool { capabilities.contains("capture_routing_details_v1") }
    private var routingDetailsPayload: [String: String] {
        supportsRoutingDetails ? ["routing_details_version": "1"] : [:]
    }
    /// How the picker's one status line reads the owner's routing state.
    enum RoutingStatusKind: Equatable { case applied, updating, failed, other }
    static let routingAppliedLabel = "App selection applied"
    static let routingUpdatingLabel = "Updating app selection…"
    static let routingFailedLabel = "App selection failed: system audio off"
    /// Applied, updating or failed (system audio off), from the recorder's routing state; every
    /// other situation (unknown, unsupported, saved-only) is `.other` and shows no verdict color.
    var captureRoutingStatus: (text: String, kind: RoutingStatusKind) {
        if isLoadingCapturePreferences { return ("Checking app audio selection…", .updating) }
        if captureSnapshot != nil, captureSnapshot?.preferences?.schemaVersion != 1 {
            return ("App routing preferences unavailable on this recorder", .other)
        }
        if captureRefreshRequired {
            if captureIntent.routingMode != nil || captureIntent.includeBundleIDs != nil
                || captureIntent.excludeBundleIDs != nil {
                return ("Selection pending; app audio status unknown; refresh required", .other)
            }
            return ("App audio status unknown; refresh required", .other)
        }
        if queuedCaptureEdit?.routingMode != nil || queuedCaptureEdit?.includeBundleIDs != nil
            || queuedCaptureEdit?.excludeBundleIDs != nil { return (Self.routingUpdatingLabel, .updating) }
        if captureRequest?.command == "capture_preferences_update",
           captureIntent.routingMode != nil || captureIntent.includeBundleIDs != nil || captureIntent.excludeBundleIDs != nil {
            return (Self.routingUpdatingLabel, .updating)
        }
        guard captureSnapshot != nil else { return ("App audio status unknown; refresh required", .other) }
        if needsCaptureRoutingReset { return (Self.routingUnavailableNotice, .failed) }
        switch captureSnapshot?.routing?.state {
        case "active": return (Self.routingAppliedLabel, .applied)
        case "pending": return (Self.routingUpdatingLabel, .updating)
        case "failed": return (Self.routingFailedLabel, .failed)
        default:
            return (captureSnapshot?.preferences?.routingMode == .all ? "System audio includes all apps."
                    : "Selection saved; app filtering unavailable", .other)
        }
    }
    var captureRoutingLabel: String { captureRoutingStatus.text }
    static let routingUnavailableNotice = "System audio off: app filtering unavailable"
    /// Shown once under the filter controls: filtering changes the echo canceller's reference, so
    /// playback left out of system audio is cancelled less and can reach the microphone.
    static let routingEchoDisclosure = "Playback left out of system audio may echo into the microphone."
    /// Activity is re-checked only when a snapshot is read, so it is never a live meter.
    static let inventoryFreshnessNote = "Activity updates when you press Refresh."
    /// The recorder reported that Only/Except can never filter system audio here.
    var isAppRoutingUnavailable: Bool { captureSnapshot?.appRoutingAvailable == false }
    var offeredCaptureRoutingModes: [ScarecrowCaptureRoutingMode] {
        isAppRoutingUnavailable ? [.all] : [.all, .include, .exclude]
    }
    /// A saved Only/Except that this recorder cannot apply only fences system
    /// audio off. The UI offers a one-click reset; the saved file is untouched.
    var needsCaptureRoutingReset: Bool { isAppRoutingUnavailable && desiredRoutingMode != .all }
    var canEditCapturePreferences: Bool {
        supportsCapturePreferences && captureSnapshot?.preferences?.schemaVersion == 1
            && captureSnapshot?.preferences?.revision != nil
    }
    var canSelectCaptureRoutingMode: Bool {
        !isStarting && supportsCapturePreferences && (captureSnapshot == nil
            || captureSnapshot?.preferences?.schemaVersion == 1)
    }
    var captureRoutingStartNotice: String? {
        guard supportsCapturePreferences else { return nil }
        if isLoadingCapturePreferences { return "Checking app selection before recording…" }
        if captureRefreshRequired || !canEditCapturePreferences {
            return "App selection unknown; refresh audio state before recording."
        }
        if captureIntent.routingMode != nil || captureIntent.includeBundleIDs != nil
            || captureIntent.excludeBundleIDs != nil {
            return "Updating app selection before recording…"
        }
        return nil
    }
    var captureRoutingScopeNotice: String? {
        guard supportsCapturePreferences else { return nil }
        if let notice = captureRoutingStartNotice { return notice }
        if needsCaptureRoutingReset { return Self.routingUnavailableNotice }
        if desiredRoutingMode == .include, selectedCaptureApps(mode: .include).isEmpty {
            return "System audio off: no apps selected"
        }
        return desiredRoutingMode == .all ? "System audio selection: All apps" : captureRoutingLabel
    }
    var desiredRoutingMode: ScarecrowCaptureRoutingMode {
        captureIntent.routingMode ?? captureSnapshot?.preferences?.routingMode ?? .all
    }
    var captureApps: [ScarecrowCaptureApp] {
        var apps = captureSnapshot?.selectionApps ?? []
        var seen = Set(apps.compactMap(\.bundleID))
        let remembered = selectedCaptureApps(mode: .include) + selectedCaptureApps(mode: .exclude)
        for id in remembered where seen.insert(id).inserted {
            apps.append(.init(bundleID: id, pids: nil, running: false, outputActive: nil, selectable: nil))
        }
        return apps
    }
    var isAppInventoryAvailable: Bool {
        guard supportsCapturePreferences,
              let inventory = captureSnapshot?.inventory,
              inventory.availability == "available"
        else { return false }
        // An available but empty inventory offers nothing to pick.
        return !(inventory.apps ?? []).isEmpty
    }
    var captureInventoryLabel: String {
        guard supportsCapturePreferences else { return "App routing preferences unavailable on this recorder" }
        guard let inventory = captureSnapshot?.inventory else { return "App inventory unavailable" }
        guard inventory.availability == "available" else {
            return "App inventory \(inventory.availability ?? "unknown"): \(inventory.error ?? "freshness unknown")"
        }
        if (inventory.apps ?? []).contains(where: { $0.isSelectable && $0.outputActive == true }) {
            return "Apps playing audio at last check"
        }
        if (inventory.apps ?? []).contains(where: { $0.isSelectable && $0.outputActive == nil }) {
            return "Output eligibility unknown"
        }
        return "No eligible output active at last check; microphone permission and silence are separate"
    }
    /// One line saying how fresh the list is; nil when there is no available list to qualify.
    var captureInventoryFreshnessNote: String? {
        guard supportsCapturePreferences, captureSnapshot?.inventory?.availability == "available" else { return nil }
        return Self.inventoryFreshnessNote
    }
    /// The row's secondary line: running state and last-seen activity, plus folded helpers.
    /// Activity is a snapshot from the last app launch or quit, so it is worded as such.
    func captureAppCaption(_ app: ScarecrowCaptureApp) -> String {
        let state = app.running == false ? "Not running" : app.outputActive == true ? "Playing audio at last check"
            : app.outputActive == false ? "Silent at last check" : "Audio activity unknown"
        let helpers = app.helperBundleIDs?.count ?? 0
        guard helpers > 0 else { return state }
        return "\(state) · includes \(helpers) helper\(helpers == 1 ? "" : "s")"
    }
    func desiredGain(source: String) -> ScarecrowCaptureGainPreset? {
        source == "mic" ? captureIntent.micGain ?? captureSnapshot?.preferences?.micGain
            : captureIntent.sysGain ?? captureSnapshot?.preferences?.sysGain
    }
    func selectedCaptureApps(mode: ScarecrowCaptureRoutingMode) -> [String] {
        mode == .include ? captureIntent.includeBundleIDs ?? captureSnapshot?.preferences?.includeBundleIDs ?? []
            : captureIntent.excludeBundleIDs ?? captureSnapshot?.preferences?.excludeBundleIDs ?? []
    }
    func selectRoutingMode(_ mode: ScarecrowCaptureRoutingMode) {
        guard canSelectCaptureRoutingMode, offeredCaptureRoutingModes.contains(mode) else { return }
        let edit = ScarecrowCapturePreferenceEdit(routingMode: mode)
        if canEditCapturePreferences, !captureRefreshRequired {
            editCapturePreferences(edit)
        } else {
            // Keep only the user's routing choice while readback is unknown.
            // The ordered owner gates this draft on a fresh revision before CAS.
            captureIntent = merge(captureIntent, edit)
            queuedCaptureEdit = merge(queuedCaptureEdit ?? .init(), edit)
            requestCaptureSnapshot()
        }
    }
    func selectCaptureApp(_ app: ScarecrowCaptureApp, selected: Bool) {
        guard !isStarting, !isAppRoutingUnavailable else { return }
        let mode = desiredRoutingMode == .all ? ScarecrowCaptureRoutingMode.exclude : desiredRoutingMode
        let old = selectedCaptureApps(mode: mode)
        // Remembered missing rows can be removed, but cannot manufacture eligibility.
        guard let id = app.bundleID,
              (app.isSelectable && isAppInventoryAvailable) || (!selected && old.contains(id) && app.running == false),
              id != "com.zerodelta.scarecrow.mac" else { return }
        let ids = selected ? Array(Set(old + [id])).sorted() : old.filter { $0 != id }
        editCapturePreferences(mode == .include ? .init(includeBundleIDs: ids) : .init(excludeBundleIDs: ids))
    }

    func resetCaptureControls() {
        captureEpoch += 1
        captureBootstrap = nil
        isLoadingCapturePreferences = false
        audioIntentTokens.removeAll()
        captureRequest = nil
        pendingCaptureRead = false
        queuedCaptureEdit = nil
        captureIntent = .init()
        captureSnapshot = nil
        captureGenerationFloor = nil
        capturePreferenceRevisionFloor = nil
        captureInventoryRevisionFloor = nil
        captureRefreshRequired = false
        pendingInputID = nil
        pendingMicMute = nil
        pendingSystemMute = nil
        captureNotice = nil
        // IDs are connection-local fences, bounded to avoid unbounded retention.
        if captureSeenRequestIDs.count > 256 { captureSeenRequestIDs.removeAll() }
    }

    func requestCaptureSnapshot() {
        guard connectionState == .connected, capabilities.contains("capture_snapshot") else { return }
        guard captureRequest?.command != "capture_snapshot", !pendingCaptureRead else { return }
        pendingCaptureRead = true
        host?.refreshAutomaticMetadata(annotations: false, inputDevices: false)
    }

    func editCapturePreferences(_ edit: ScarecrowCapturePreferenceEdit) {
        guard canEditCapturePreferences else { return }
        captureIntent = merge(captureIntent, edit)
        queuedCaptureEdit = merge(queuedCaptureEdit ?? .init(), edit)
        host?.refreshAutomaticMetadata(annotations: false, inputDevices: false)
    }

    private func merge(_ old: ScarecrowCapturePreferenceEdit, _ new: ScarecrowCapturePreferenceEdit) -> ScarecrowCapturePreferenceEdit {
        .init(routingMode: new.routingMode ?? old.routingMode,
              includeBundleIDs: new.includeBundleIDs ?? old.includeBundleIDs,
              excludeBundleIDs: new.excludeBundleIDs ?? old.excludeBundleIDs,
              micGain: new.micGain ?? old.micGain, sysGain: new.sysGain ?? old.sysGain)
    }

    /// Called only by the existing ordered metadata owner, under its start lease.
    func drainCaptureCommand() async -> Bool {
        guard let host, captureRequest == nil, !startLifecycleLeaseActive else { return false }
        let command: String
        let payload: [String: String]
        let revision: Int?
        if pendingCaptureRead {
            pendingCaptureRead = false
            guard prepareCaptureBootstrapRead() else { return false }
            command = "capture_snapshot"
            payload = routingDetailsPayload
            revision = nil
        } else if let edit = queuedCaptureEdit, canEditCapturePreferences, !captureRefreshRequired,
                  let current = captureSnapshot?.preferences?.revision,
                  let encoded = try? edit.payload(expectedRevision: current) {
            queuedCaptureEdit = nil
            command = "capture_preferences_update"
            payload = encoded.merging(routingDetailsPayload) { _, value in value }
            revision = current
        } else {
            return false
        }
        let epoch = captureEpoch
        let coldRead = command == "capture_snapshot" && captureSnapshot?.preferences == nil
        var readFailure: ScarecrowBridgeClientError?
        captureRequest = .init(epoch: epoch, command: command, revision: revision)
        host.automaticMetadataCommandInFlight = true
        defer { host.automaticMetadataCommandInFlight = false }
        do {
            try await host.bridge.send(command: command, payload: payload)
            guard epoch == captureEpoch else { return true }
            if let event = captureRequest?.stagedEvent, captureRequest?.failed != true {
                adoptCaptureReply(event)
            } else {
                captureRefreshRequired = true
                captureNotice = "Applied audio state unknown; refresh required"
                if command != "capture_snapshot" { pendingCaptureRead = true }
            }
        } catch {
            guard epoch == captureEpoch else { return true }
            readFailure = error as? ScarecrowBridgeClientError
            captureRefreshRequired = true
            captureNotice = "Audio request failed; applied state requires fresh readback"
            if command != "capture_snapshot" { pendingCaptureRead = true }
        }
        if epoch == captureEpoch { captureRequest = nil }
        // Backoff owns no bridge command. The existing metadata task remains
        // its sole scheduler, and its next loop rechecks the Start lease.
        host.automaticMetadataCommandInFlight = false
        if coldRead, epoch == captureEpoch {
            if let readFailure, readFailure.isRecorderBusy || readFailure.isRecorderTimeout {
                await recoverColdCaptureRead(readFailure, epoch: epoch)
            } else {
                finishCaptureBootstrap(reason: captureRefreshRequired ? "unverified" : "readback")
            }
        }
        return true
    }

    private func prepareCaptureBootstrapRead() -> Bool {
        if captureBootstrap?.retryQueued == true {
            guard !Task.isCancelled, connectionState == .connected, !startLifecycleLeaseActive,
                  captureBootstrap?.epoch == captureEpoch,
                  let deadline = captureBootstrap?.deadline, ContinuousClock.now < deadline else {
                finishCaptureBootstrap(reason: "deadline_or_cancelled")
                return false
            }
            captureBootstrap?.retryQueued = false
            captureBootstrap?.attempts += 1
        } else if captureBootstrap == nil, captureSnapshot?.preferences == nil {
            captureBootstrap = .init(epoch: captureEpoch, deadline: ContinuousClock.now.advanced(by: .seconds(8)))
        }
        if captureSnapshot?.preferences == nil { isLoadingCapturePreferences = true }
        return true
    }

    private func recoverColdCaptureRead(_ error: ScarecrowBridgeClientError, epoch: Int) async {
        guard captureBootstrap?.epoch == epoch, captureBootstrap?.attempts == 1,
              captureBootstrap?.retryAvailable == true, captureSnapshot?.preferences == nil else {
            finishCaptureBootstrap(reason: "exhausted")
            return
        }
        captureBootstrap?.retryAvailable = false
        guard let deadline = captureBootstrap?.deadline, ContinuousClock.now < deadline else {
            finishCaptureBootstrap(reason: "deadline")
            return
        }
        let reason = error.isRecorderBusy ? "busy" : "timeout"
        ScarecrowLog.shared.info(ScarecrowLogCategory.bridge, "capture_bootstrap phase=backoff attempt=1 reason=\(reason)")
        do { try await Task.sleep(for: min(.seconds(2), ContinuousClock.now.duration(to: deadline))) }
        catch {
            if epoch == captureEpoch { finishCaptureBootstrap(reason: "cancelled") }
            return
        }
        guard epoch == captureEpoch else { return }
        guard !Task.isCancelled, connectionState == .connected, !startLifecycleLeaseActive,
              let deadline = captureBootstrap?.deadline, ContinuousClock.now < deadline else {
            finishCaptureBootstrap(reason: "invalidated_or_deadline")
            return
        }
        captureBootstrap?.retryQueued = true
        pendingCaptureRead = true
        ScarecrowLog.shared.info(ScarecrowLogCategory.bridge, "capture_bootstrap phase=queued attempt=2 reason=\(reason)")
    }

    private func finishCaptureBootstrap(reason: String) {
        captureBootstrap?.retryAvailable = false
        captureBootstrap?.retryQueued = false
        isLoadingCapturePreferences = false
        let attempt = captureBootstrap?.attempts ?? 0
        let message = "capture_bootstrap phase=terminal attempt=\(attempt) reason=\(reason)"
        if reason == "readback" {
            ScarecrowLog.shared.info(ScarecrowLogCategory.bridge, message)
        } else {
            ScarecrowLog.shared.warning(ScarecrowLogCategory.bridge, message)
        }
    }

    /// Capture replies must never enter generic runtime/input projection, even if rejected.
    func consumeCaptureReply(_ event: ScarecrowBridgeEvent) -> Bool {
        guard let command = event.responseCommand else { return false }
        if ["switch_input", "mute", "gain"].contains(command) {
            // Audio write acknowledgments do not establish applied state or a
            // runtime transition. Their scoped send callbacks request readback.
            return true
        }
        guard ["capture_snapshot", "capture_preferences_update"].contains(command) else { return false }
        guard connectionState == .connected, let request = captureRequest,
              request.epoch == captureEpoch, request.command == command,
              let id = event.requestID,
              !captureSeenRequestIDs.contains(id) else { return true }
        captureSeenRequestIDs.append(id)
        if captureSeenRequestIDs.count > 256 { captureSeenRequestIDs.removeFirst() }
        if request.ambiguous || (request.responseID != nil && request.responseID != id) {
            captureRequest?.ambiguous = true
            captureRequest?.failed = true
            captureRequest?.stagedEvent = nil
            return true
        }
        captureRequest?.responseID = id
        guard event.success == true, let snapshot = event.captureSnapshot else {
            captureRequest?.failed = true
            return true
        }
        let floors = [(snapshot.captureGeneration, captureGenerationFloor),
                      (snapshot.preferences?.revision, capturePreferenceRevisionFloor),
                      (snapshot.inventory?.revision, captureInventoryRevisionFloor)]
        if floors.contains(where: { value, floor in
            if let value, let floor { return value < floor }
            return false
        }) {
            captureRequest?.failed = true
            return true
        }
        if let old = captureRequest?.stagedEvent?.captureSnapshot ?? captureSnapshot {
            if let generation = snapshot.captureGeneration, let previous = old.captureGeneration,
               generation < previous { captureRequest?.failed = true; return true }
            if let revision = snapshot.preferences?.revision, let previous = old.preferences?.revision,
               revision < previous { captureRequest?.failed = true; return true }
            if let revision = snapshot.inventory?.revision, let previous = old.inventory?.revision,
               revision < previous { captureRequest?.failed = true; return true }
        }
        if let revision = request.revision,
           (snapshot.preferences?.revision ?? -1) <= revision {
            captureRequest?.failed = true
            return true
        }
        // Stage early events until the transport waiter succeeds. Its UUID is
        // private to the frozen bridge; multiple event IDs in one admission are
        // ambiguous and require readback rather than selecting a payload.
        captureRequest?.stagedEvent = event
        captureRequest?.failed = false
        return true
    }

    private func adoptCaptureReply(_ event: ScarecrowBridgeEvent) {
        guard let snapshot = event.captureSnapshot else { return }
        // A new generation abandons all queued intent from the preceding capture.
        if let old = captureGenerationFloor, let new = snapshot.captureGeneration, new > old {
            captureEpoch += 1
            captureBootstrap = nil
            isLoadingCapturePreferences = false
            audioIntentTokens.removeAll()
            pendingInputID = nil
            pendingMicMute = nil
            pendingSystemMute = nil
            queuedCaptureEdit = nil
            captureIntent = .init()
            captureRequest = nil
        }
        if let state = stateFence.admit(event) { host?.applyRuntimeState(state) }
        captureSnapshot = snapshot
        if let generation = snapshot.captureGeneration { captureGenerationFloor = generation }
        if let revision = snapshot.preferences?.revision { capturePreferenceRevisionFloor = revision }
        if let revision = snapshot.inventory?.revision { captureInventoryRevisionFloor = revision }
        host?.selectedInputID = snapshot.activeDeviceID
        if pendingInputID == snapshot.activeDeviceID { pendingInputID = nil }
        if pendingMicMute == snapshot.mute?.mic?.applied { pendingMicMute = nil }
        if pendingSystemMute == snapshot.mute?.sys?.applied { pendingSystemMute = nil }
        if let mute = snapshot.mute?.mic?.applied { host?.micMuted = mute }
        if let mute = snapshot.mute?.sys?.applied { host?.systemMuted = mute }
        if let gain = snapshot.gain?.mic?.applied { host?.micGain = preset(for: gain) }
        if let gain = snapshot.gain?.sys?.applied { host?.systemGain = preset(for: gain) }
        if isAppRoutingUnavailable, let mode = queuedCaptureEdit?.routingMode, mode != .all {
            // A choice queued before readback never saves a filter this recorder cannot apply.
            queuedCaptureEdit?.routingMode = nil
            if queuedCaptureEdit == .init() { queuedCaptureEdit = nil }
        }
        captureIntent = queuedCaptureEdit ?? .init()
        captureRefreshRequired = false
        captureNotice = nil
    }

    private func preset(for value: Double) -> String {
        value == 0.5 ? "low" : value == 2 ? "high" : "normal"
    }

    func sendAudioCommand(_ name: String, payload: [String: String]) {
        let epoch = captureEpoch
        audioIntentRevision += 1
        let revision = audioIntentRevision
        let key = name + (payload["source"] ?? "")
        audioIntentTokens[key] = revision
        host?.command(name, payload: payload, reportFailure: false, onFailure: { [weak self] in
            guard let self, self.captureEpoch == epoch, self.audioIntentTokens[key] == revision else { return }
            if name == "switch_input" { self.pendingInputID = nil }
            if name == "mute", payload["source"] == "mic" { self.pendingMicMute = nil }
            if name == "mute", payload["source"] == "sys" { self.pendingSystemMute = nil }
            self.captureNotice = "Applied audio state unknown; refresh required"
            self.requestCaptureSnapshot()
        }, onSuccess: { [weak self] in
            guard let self, self.captureEpoch == epoch, self.audioIntentTokens[key] == revision else { return }
            if self.capabilities.contains("capture_snapshot") {
                self.requestCaptureSnapshot()
            } else if name == "switch_input" {
                self.host?.requestedAutomaticInputEpoch = nil
                self.host?.refreshAutomaticMetadata(annotations: false, inputDevices: true)
            }
        })
    }
}
