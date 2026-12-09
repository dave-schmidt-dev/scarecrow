import Foundation
import ScarecrowShared

extension ScarecrowLocalRecorderViewModel {
    /// A feature frame failed to decode. The connection stays up: this shows a plain
    /// notice and asks for that feature's snapshot, at most once per interval for each
    /// feature (`ScarecrowFeatureResyncGate`).
    func handleFeatureDecodeFailure(_ feature: ScarecrowBridgeFeature?, now: Date = Date()) {
        guard let feature else { return }
        ScarecrowLog.shared.warning(ScarecrowLogCategory.bridge, "feature_decode_failed feature=\(feature.rawValue)")
        liveNotice = feature.degradedNotice
        guard captureControls.featureResyncGate.admit(feature, at: now) else { return }
        switch feature {
        case .liveUpdate, .transcriptFormat:
            // Both ride the live transcript mirror: re-read the document it mirrors.
            liveRecordingsReconnected()
        case .liveSpeakers:
            requestSpeakerSnapshot(force: true)
        case .liveSummary:
            requestLiveSummarySnapshot(force: true)
        case .enrichment:
            break // Handled in the transport, which owns the enrichment stream.
        }
    }
}
