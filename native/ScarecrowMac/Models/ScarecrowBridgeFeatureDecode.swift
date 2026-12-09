import Foundation

/// A bridge feature whose payload decodes on its own. A frame of one of these that
/// fails to decode degrades that feature only: the connection stays up, and the
/// client asks the recorder for the feature's snapshot (bounded, see
/// `ScarecrowFeatureResyncGate`). Framing errors, oversized frames and
/// `type:"error"` frames are not features and stay fatal.
public enum ScarecrowBridgeFeature: String, Equatable, Hashable, Sendable {
    case liveUpdate = "live_update"
    case liveSpeakers = "live_speakers"
    case liveSummary = "live_summary"
    case transcriptFormat = "transcript_format"
    case enrichment

    /// The feature an event name carries, or nil for an event that is not one.
    public init?(eventName: String) {
        switch eventName {
        case "recording_live": self = .liveUpdate
        case "live_speakers": self = .liveSpeakers
        case "live_summary": self = .liveSummary
        case "transcript_format": self = .transcriptFormat
        case "enrichment": self = .enrichment
        default: return nil
        }
    }

    /// Plain-text notice for the degraded feature. It names no content and offers no control.
    public var degradedNotice: String {
        switch self {
        case .liveUpdate: return "A live transcript update could not be read. Refreshing it."
        case .liveSpeakers: return "A live speaker update could not be read. Refreshing it."
        case .liveSummary: return "A live summary update could not be read. Refreshing it."
        case .transcriptFormat: return "A transcript formatting update could not be read. Refreshing it."
        case .enrichment: return "A reference update could not be read. Refreshing it."
        }
    }
}

/// The per-feature payloads of one event frame, decoded so that one bad payload
/// reports its feature instead of failing the whole frame.
struct ScarecrowBridgeFeaturePayloads {
    var liveUpdate: ScarecrowLiveUpdate?
    var liveSpeakers: ScarecrowLiveSpeakers?
    var liveSummary: ScarecrowLiveSummary?
    var transcriptFormat: ScarecrowTranscriptFormat?
    /// Set when the event's own feature payload failed to decode.
    var failed: ScarecrowBridgeFeature?

    init(name: String, payload: [String: Any]) {
        do {
            switch name {
            case "recording_live": liveUpdate = try ScarecrowLiveUpdate.decode(payload)
            case "live_speakers": liveSpeakers = try ScarecrowLiveSpeakers.decode(payload)
            case "live_summary": liveSummary = try ScarecrowLiveSummary.decode(payload)
            case "transcript_format": transcriptFormat = try ScarecrowTranscriptFormat.decode(payload)
            default: break
            }
        } catch {
            failed = ScarecrowBridgeFeature(eventName: name)
        }
    }
}

/// Limits snapshot requests after feature decode failures to one per feature in
/// each interval, so a recorder that keeps sending bad frames cannot start a
/// request loop.
struct ScarecrowFeatureResyncGate {
    static let minimumInterval: TimeInterval = 5
    private var lastAttempt: [ScarecrowBridgeFeature: Date] = [:]

    /// True, and records the attempt, when `feature` may request its snapshot at `now`.
    mutating func admit(_ feature: ScarecrowBridgeFeature, at now: Date) -> Bool {
        if let last = lastAttempt[feature], now.timeIntervalSince(last) < Self.minimumInterval,
           now >= last { return false }
        lastAttempt[feature] = now
        return true
    }
}

/// Fences runtime state by the recorder's one event counter.
///
/// An event's state applies only when its `sequence` is greater than the last
/// applied. A response's `state_sequence` is the latest event sequence read with
/// that state, so it applies when it is greater than or equal to the last applied.
/// A late meter never carries state, and a frame without a sequence (an older
/// recorder) applies unfenced.
struct ScarecrowRuntimeStateFence {
    private(set) var lastApplied: Int?
    /// True once an applied state was `recording` or `paused` and no session end has
    /// consumed it. Session drafts reset on a terminal state only when it is set, so a
    /// processing-to-idle pair from a user-started reprocess keeps the pre-Start drafts.
    var sawCapturing = false

    /// The state of `event` when it may apply, advancing the fence; otherwise nil.
    mutating func admit(_ event: ScarecrowBridgeEvent) -> ScarecrowBridgeRuntimeState? {
        guard let state = event.state, event.name != "meter" else { return nil }
        if let sequence = event.stateSequence {
            if let last = lastApplied, sequence < last { return nil }
            lastApplied = sequence
        } else if let sequence = event.sequence {
            if let last = lastApplied, sequence <= last { return nil }
            lastApplied = sequence
        }
        if state == .recording || state == .paused { sawCapturing = true }
        return state
    }

    /// A new bridge process numbers its events from the start again.
    mutating func reset() { lastApplied = nil }
}
