import Foundation
import ScarecrowShared

/// The recorder state the capture controls read and the actions they trigger, injected so the
/// controls hold no global and never reach into the view model's other state. The view model
/// conforms and the controls keep only a weak reference to it.
@MainActor
protocol ScarecrowCaptureControlsHost: AnyObject {
    var bridge: any ScarecrowBridgeServing { get }
    var connectionState: ScarecrowBridgeConnectionState { get }
    var capabilities: Set<String> { get }
    var isStarting: Bool { get }
    var startLifecycleLeaseActive: Bool { get }
    /// True only while the ordered metadata reader owns the recorder's command slot.
    var automaticMetadataCommandInFlight: Bool { get set }
    var requestedAutomaticInputEpoch: Int? { get set }
    var selectedInputID: Int? { get set }
    var micMuted: Bool { get set }
    var systemMuted: Bool { get set }
    var micGain: String { get set }
    var systemGain: String { get set }
    func refreshAutomaticMetadata(annotations: Bool, inputDevices: Bool)
    func applyRuntimeState(_ state: ScarecrowBridgeRuntimeState)
    func command(
        _ name: String,
        payload: [String: String],
        reportFailure: Bool,
        onFailure: (@MainActor () -> Void)?,
        onSuccess: (@MainActor () -> Void)?
    )
}
