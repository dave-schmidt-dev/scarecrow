import Foundation
import ScarecrowShared

/// The capture controls' state and engine live in `ScarecrowCaptureControlsModel`; this extension
/// forwards every member callers and tests use, and keeps the transport-level mute and gain gates.
extension ScarecrowLocalRecorderViewModel: ScarecrowCaptureControlsHost {
    typealias CaptureRequest = ScarecrowCaptureControlsModel.CaptureRequest
    typealias CaptureBootstrap = ScarecrowCaptureControlsModel.CaptureBootstrap

    static let routingUnavailableNotice = ScarecrowCaptureControlsModel.routingUnavailableNotice

    // MARK: State

    public var showsAudioControls: Bool {
        get { captureControls.showsAudioControls }
        set { captureControls.showsAudioControls = newValue }
    }
    public internal(set) var captureSnapshot: ScarecrowCaptureSnapshot? {
        get { captureControls.captureSnapshot }
        set { captureControls.captureSnapshot = newValue }
    }
    public internal(set) var captureIntent: ScarecrowCapturePreferenceEdit {
        get { captureControls.captureIntent }
        set { captureControls.captureIntent = newValue }
    }
    public internal(set) var pendingInputID: Int? {
        get { captureControls.pendingInputID }
        set { captureControls.pendingInputID = newValue }
    }
    public internal(set) var pendingMicMute: Bool? {
        get { captureControls.pendingMicMute }
        set { captureControls.pendingMicMute = newValue }
    }
    public internal(set) var pendingSystemMute: Bool? {
        get { captureControls.pendingSystemMute }
        set { captureControls.pendingSystemMute = newValue }
    }
    public internal(set) var captureNotice: String? {
        get { captureControls.captureNotice }
        set { captureControls.captureNotice = newValue }
    }
    public internal(set) var isLoadingCapturePreferences: Bool {
        get { captureControls.isLoadingCapturePreferences }
        set { captureControls.isLoadingCapturePreferences = newValue }
    }
    var captureBootstrap: CaptureBootstrap? {
        get { captureControls.captureBootstrap }
        set { captureControls.captureBootstrap = newValue }
    }
    var captureEpoch: Int {
        get { captureControls.captureEpoch }
        set { captureControls.captureEpoch = newValue }
    }
    var captureRequest: CaptureRequest? { captureControls.captureRequest }
    var pendingCaptureRead: Bool {
        get { captureControls.pendingCaptureRead }
        set { captureControls.pendingCaptureRead = newValue }
    }
    var queuedCaptureEdit: ScarecrowCapturePreferenceEdit? {
        get { captureControls.queuedCaptureEdit }
        set { captureControls.queuedCaptureEdit = newValue }
    }
    var captureRefreshRequired: Bool {
        get { captureControls.captureRefreshRequired }
        set { captureControls.captureRefreshRequired = newValue }
    }
    var captureGenerationFloor: Int? { captureControls.captureGenerationFloor }

    // MARK: Derived

    public var supportsCapturePreferences: Bool { captureControls.supportsCapturePreferences }
    public var supportsRoutingDetails: Bool { captureControls.supportsRoutingDetails }
    public var captureRoutingLabel: String { captureControls.captureRoutingLabel }
    var captureRoutingStatus: (text: String, kind: ScarecrowCaptureControlsModel.RoutingStatusKind) {
        captureControls.captureRoutingStatus
    }
    var captureInventoryFreshnessNote: String? { captureControls.captureInventoryFreshnessNote }
    func captureAppCaption(_ app: ScarecrowCaptureApp) -> String { captureControls.captureAppCaption(app) }
    public var isAppRoutingUnavailable: Bool { captureControls.isAppRoutingUnavailable }
    public var offeredCaptureRoutingModes: [ScarecrowCaptureRoutingMode] { captureControls.offeredCaptureRoutingModes }
    public var needsCaptureRoutingReset: Bool { captureControls.needsCaptureRoutingReset }
    public var canEditCapturePreferences: Bool { captureControls.canEditCapturePreferences }
    public var canSelectCaptureRoutingMode: Bool { captureControls.canSelectCaptureRoutingMode }
    public var captureRoutingStartNotice: String? { captureControls.captureRoutingStartNotice }
    public var captureRoutingScopeNotice: String? { captureControls.captureRoutingScopeNotice }
    public var desiredRoutingMode: ScarecrowCaptureRoutingMode { captureControls.desiredRoutingMode }
    public var captureApps: [ScarecrowCaptureApp] { captureControls.captureApps }
    public var isAppInventoryAvailable: Bool { captureControls.isAppInventoryAvailable }
    public var captureInventoryLabel: String { captureControls.captureInventoryLabel }
    public func desiredGain(source: String) -> ScarecrowCaptureGainPreset? { captureControls.desiredGain(source: source) }
    public func selectedCaptureApps(mode: ScarecrowCaptureRoutingMode) -> [String] {
        captureControls.selectedCaptureApps(mode: mode)
    }

    // MARK: Actions

    public func selectRoutingMode(_ mode: ScarecrowCaptureRoutingMode) { captureControls.selectRoutingMode(mode) }
    public func selectCaptureApp(_ app: ScarecrowCaptureApp, selected: Bool) {
        captureControls.selectCaptureApp(app, selected: selected)
    }
    public func requestCaptureSnapshot() { captureControls.requestCaptureSnapshot() }
    public func editCapturePreferences(_ edit: ScarecrowCapturePreferenceEdit) {
        captureControls.editCapturePreferences(edit)
    }
    func resetCaptureControls() { captureControls.resetCaptureControls() }
    /// Called only by the existing ordered metadata owner, under its start lease.
    func drainCaptureCommand() async -> Bool { await captureControls.drainCaptureCommand() }
    /// Capture replies must never enter generic runtime/input projection, even if rejected.
    func consumeCaptureReply(_ event: ScarecrowBridgeEvent) -> Bool { captureControls.consumeCaptureReply(event) }
    func sendAudioCommand(_ name: String, payload: [String: String]) {
        captureControls.sendAudioCommand(name, payload: payload)
    }

    // MARK: Transport-level gates

    public var canSendMute: Bool {
        connectionState == .connected && (capabilities.contains("mute") || capabilities.contains("audio_controls"))
    }
    public var canSendLegacyGain: Bool {
        connectionState == .connected && (capabilities.contains("gain") || capabilities.contains("audio_controls"))
    }
    public var canSetGain: Bool { supportsCapturePreferences ? canEditCapturePreferences : canSendLegacyGain }
    public var appliedMicGain: Double? { captureSnapshot?.gain?.mic?.applied }
    public var appliedSystemGain: Double? { captureSnapshot?.gain?.sys?.applied }
}
