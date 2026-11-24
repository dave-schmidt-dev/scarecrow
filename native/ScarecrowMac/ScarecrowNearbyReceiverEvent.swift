import Foundation

/// What the direct-transfer receiver reports to its view model. Transfer
/// activity comes from the case, never from matching status text, so every
/// way a transfer ends also clears the active-transfer flag.
public enum ScarecrowNearbyReceiverEvent: Equatable, Sendable {
    case listenerReady
    case listenerStopped
    case listenerPaused
    /// A second phone connection was refused while one is in flight.
    case receiverBusy
    case verifying
    case receiving
    /// Commit progress from the canonical committer.
    case committing(String)
    case committed
    /// The paired phone is asking for saved summary/speaker results.
    case servingResults
    case resultsServed
    /// The Mac's canonical validation rejected the package. Terminal on iPhone.
    case rejected(reason: String)
    /// The attempt failed before a receipt or rejection was sent.
    case failed(error: String)

    static let transferFailureStatus =
        "Nearby transfer failed. The recording is still on your iPhone. Retry Nearby from your iPhone."

    public var statusText: String {
        switch self {
        case .listenerReady: return "Ready for direct transfers from the paired iPhone"
        case .listenerStopped: return "Direct transfer listener stopped"
        case .listenerPaused: return "Direct transfers paused"
        case .receiverBusy: return "Direct transfer receiver is busy"
        case .verifying: return "Verifying paired iPhone"
        case .receiving: return "Receiving direct recording"
        case .committing(let message): return message
        case .committed: return "Direct recording committed"
        case .servingResults: return "Sending saved results to the paired iPhone"
        case .resultsServed: return "Saved results sent to the paired iPhone"
        case .rejected: return "Direct recording rejected; source bytes retained on iPhone"
        case .failed: return Self.transferFailureStatus
        }
    }

    /// The transfer-active state after this event; nil leaves it unchanged.
    public var transferActivity: Bool? {
        switch self {
        case .verifying, .receiving, .committing, .servingResults: return true
        case .listenerReady, .listenerStopped, .listenerPaused, .committed, .rejected, .failed,
             .resultsServed: return false
        case .receiverBusy: return nil
        }
    }
}
