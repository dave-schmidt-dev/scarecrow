import Foundation

/// One live summary list item and the elapsed recording time it came from.
public struct ScarecrowLiveSummaryItem: Equatable, Sendable {
    public let text: String
    /// Elapsed recording seconds; nil for items from a schema 1 sidecar.
    public let t: Double?

    public init(_ text: String, t: Double? = nil) {
        self.text = text
        self.t = t
    }
}

/// Latest `live_summary` revision the runtime has emitted for a session.
public struct ScarecrowLiveSummary: Equatable, Sendable {
    /// A section shows a time label again only after this many seconds.
    public static let labelSpacingSeconds: Double = 120

    public let sessionID: String
    public let revision: Int
    public let updatedAt: Date
    public let status: String
    public let overview: String
    public let keyPoints: [ScarecrowLiveSummaryItem]
    public let decisions: [ScarecrowLiveSummaryItem]
    public let actionItems: [ScarecrowLiveSummaryItem]
    public let openQuestions: [ScarecrowLiveSummaryItem]

    public init(
        sessionID: String,
        revision: Int,
        updatedAt: Date,
        status: String = "ok",
        overview: String = "",
        keyPoints: [ScarecrowLiveSummaryItem] = [],
        decisions: [ScarecrowLiveSummaryItem] = [],
        actionItems: [ScarecrowLiveSummaryItem] = [],
        openQuestions: [ScarecrowLiveSummaryItem] = []
    ) {
        self.sessionID = sessionID
        self.revision = revision
        self.updatedAt = updatedAt
        self.status = status
        self.overview = overview
        self.keyPoints = keyPoints
        self.decisions = decisions
        self.actionItems = actionItems
        self.openQuestions = openQuestions
    }

    /// The runtime may omit any section, and a malformed list item is dropped
    /// rather than failing the whole summary. Items are `{text, t}` objects
    /// (schema 2) or plain strings (schema 1).
    public static func decode(_ payload: [String: Any]) throws -> ScarecrowLiveSummary {
        guard let sessionID = payload["session_id"] as? String, !sessionID.isEmpty,
              let revision = (payload["revision"] as? NSNumber)?.intValue,
              let updatedAt = (payload["updated_at"] as? NSNumber)?.doubleValue else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        let sections = payload["sections"] as? [String: Any] ?? [:]
        return ScarecrowLiveSummary(
            sessionID: sessionID,
            revision: revision,
            updatedAt: Date(timeIntervalSince1970: updatedAt),
            status: payload["status"] as? String ?? "ok",
            overview: sections["overview"] as? String ?? "",
            keyPoints: items(sections["key_points"]),
            decisions: items(sections["decisions"]),
            actionItems: items(sections["action_items"]),
            openQuestions: items(sections["open_questions"]))
    }

    private static func items(_ value: Any?) -> [ScarecrowLiveSummaryItem] {
        (value as? [Any])?.compactMap { element in
            if let text = element as? String { return ScarecrowLiveSummaryItem(text) }
            guard let object = element as? [String: Any],
                  let text = object["text"] as? String else { return nil }
            // NSNumber also bridges JSON booleans; only a real number is a time.
            let number = object["t"] as? NSNumber
            let isBool = number.map { CFGetTypeID($0) == CFBooleanGetTypeID() } ?? true
            let t = isBool ? nil : number?.doubleValue
            return ScarecrowLiveSummaryItem(text, t: t.flatMap { $0.isFinite && $0 >= 0 ? $0 : nil })
        } ?? []
    }

    /// Indexes that show a time label: the first stamped item, then any item at
    /// least `labelSpacingSeconds` after the last shown label. Unstamped items
    /// never show one.
    public static func labelIndexes(_ items: [ScarecrowLiveSummaryItem]) -> Set<Int> {
        var shown = Set<Int>()
        var lastShown: Double?
        for (index, item) in items.enumerated() {
            guard let t = item.t else { continue }
            if let last = lastShown, t - last < labelSpacingSeconds { continue }
            shown.insert(index)
            lastShown = t
        }
        return shown
    }

    /// `m:ss` under an hour, `h:mm:ss` from one hour.
    public static func formatElapsed(_ seconds: Double) -> String {
        let total = seconds.isFinite ? max(0, Int(min(seconds, 359_999))) : 0
        let (hours, minutes, secs) = (total / 3600, (total % 3600) / 60, total % 60)
        if hours > 0 { return String(format: "%d:%02d:%02d", hours, minutes, secs) }
        return String(format: "%d:%02d", minutes, secs)
    }

    /// Elapsed time for VoiceOver, such as "1 hour 2 minutes 5 seconds", so a
    /// label like 2:05 is not read as a time of day.
    public static func spokenElapsed(_ seconds: Double) -> String {
        let total = seconds.isFinite ? max(0, Int(min(seconds, 359_999))) : 0
        let parts = [(total / 3600, "hour"), ((total % 3600) / 60, "minute"), (total % 60, "second")]
            .filter { $0.0 > 0 }
            .map { "\($0.0) \($0.1)\($0.0 == 1 ? "" : "s")" }
        return parts.isEmpty ? "0 seconds" : parts.joined(separator: " ")
    }
}
