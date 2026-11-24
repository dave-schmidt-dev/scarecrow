import Foundation
import CoreFoundation

public struct ScarecrowRecoveredIntervalsIdentity: Equatable, Sendable {
    public enum State: String, Sendable { case absent, present, unavailable }

    public let state: State
    public let sha256: String?

    public init(state: State, sha256: String?) {
        self.state = state
        self.sha256 = sha256
    }

    static func decode(_ raw: Any?) -> ScarecrowRecoveredIntervalsIdentity? {
        guard let value = raw as? [String: Any], Set(value.keys) == ["state", "sha256"],
              let rawState = value["state"] as? String, let state = State(rawValue: rawState) else { return nil }
        let digest: String?
        if let text = value["sha256"] as? String {
            guard text.count == 64, text.allSatisfy({ "0123456789abcdef".contains($0) }) else { return nil }
            digest = text
        } else if value["sha256"] is NSNull {
            digest = nil
        } else {
            return nil
        }
        guard (state == .present) == (digest != nil) else { return nil }
        return .init(state: state, sha256: digest)
    }

    public static var legacyUnavailable: Self { .init(state: .unavailable, sha256: nil) }
}

public struct ScarecrowRecoveredInterval: Identifiable, Equatable, Sendable {
    public var id: String { intervalID }
    public let intervalID: String
    public let startSeconds: Double
    public let durationSeconds: Double
    public let text: String

    public init(intervalID: String, startSeconds: Double, durationSeconds: Double, text: String) {
        self.intervalID = intervalID
        self.startSeconds = startSeconds
        self.durationSeconds = durationSeconds
        self.text = text
    }

    static func decode(_ raw: [String: Any]) -> ScarecrowRecoveredInterval? {
        guard Set(raw.keys) == ["interval_id", "start_s", "duration_s", "text"],
              let intervalID = raw["interval_id"] as? String, !intervalID.isEmpty,
              intervalID.utf8.count <= 128,
              let start = raw["start_s"] as? NSNumber,
              CFGetTypeID(start) != CFBooleanGetTypeID(), start.doubleValue.isFinite, start.doubleValue >= 0,
              let duration = raw["duration_s"] as? NSNumber,
              CFGetTypeID(duration) != CFBooleanGetTypeID(), duration.doubleValue.isFinite, duration.doubleValue >= 0,
              let text = raw["text"] as? String, text.utf8.count <= 32_000, !text.contains("\0") else { return nil }
        return .init(intervalID: intervalID, startSeconds: start.doubleValue,
                     durationSeconds: duration.doubleValue, text: text)
    }
}

enum ScarecrowTranscriptTimelineItem: Identifiable {
    case entry(ScarecrowRecordingEntry)
    case recovered(ScarecrowRecoveredInterval)

    var id: String {
        switch self {
        case .entry(let entry): "entry:\(entry.id)"
        case .recovered(let interval): "recovered:\(interval.intervalID)"
        }
    }

    private var elapsed: Double {
        switch self {
        case .entry(let entry): entry.elapsed
        case .recovered(let interval): interval.startSeconds
        }
    }

    static func merge(
        entries: [ScarecrowRecordingEntry],
        recovered: [ScarecrowRecoveredInterval]
    ) -> [Self] {
        var timeline = entries.map(Self.entry)
        for interval in recovered.sorted(by: {
            if $0.startSeconds != $1.startSeconds { return $0.startSeconds < $1.startSeconds }
            return $0.intervalID < $1.intervalID
        }) {
            let insertionIndex = timeline.firstIndex { item in
                item.elapsed > interval.startSeconds
            } ?? timeline.endIndex
            timeline.insert(.recovered(interval), at: insertionIndex)
        }
        return timeline
    }
}

struct ScarecrowRecoveredIntervalsPage: Equatable {
    let identity: ScarecrowRecoveredIntervalsIdentity
    let intervals: [ScarecrowRecoveredInterval]

    static func decode(_ payload: [String: Any]) -> ScarecrowRecoveredIntervalsPage? {
        let hasRows = payload["recovered_intervals"] != nil
        let hasIdentity = payload["recovered_intervals_identity"] != nil
        guard hasRows == hasIdentity else { return nil }
        guard hasRows else { return .init(identity: .legacyUnavailable, intervals: []) }
        guard let rawRows = payload["recovered_intervals"] as? [[String: Any]], rawRows.count <= 512,
              let identity = ScarecrowRecoveredIntervalsIdentity.decode(payload["recovered_intervals_identity"]) else { return nil }
        let intervals = rawRows.compactMap(ScarecrowRecoveredInterval.decode)
        guard intervals.count == rawRows.count,
              Set(intervals.map(\.intervalID)).count == intervals.count,
              intervals.isEmpty || identity.state == .present else { return nil }
        var previousStart = -Double.infinity
        for interval in intervals {
            guard interval.startSeconds >= previousStart else { return nil }
            previousStart = interval.startSeconds
        }
        return .init(identity: identity, intervals: intervals)
    }
}
