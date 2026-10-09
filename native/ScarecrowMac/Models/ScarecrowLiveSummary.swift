import Foundation

/// Latest `live_summary` revision the runtime has emitted for a session.
public struct ScarecrowLiveSummary: Equatable, Sendable {
    public let sessionID: String
    public let revision: Int
    public let updatedAt: Date
    public let status: String
    public let overview: String
    public let keyPoints: [String]
    public let decisions: [String]
    public let actionItems: [String]
    public let openQuestions: [String]

    public init(
        sessionID: String,
        revision: Int,
        updatedAt: Date,
        status: String = "ok",
        overview: String = "",
        keyPoints: [String] = [],
        decisions: [String] = [],
        actionItems: [String] = [],
        openQuestions: [String] = []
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
    /// rather than failing the whole summary.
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
            keyPoints: strings(sections["key_points"]),
            decisions: strings(sections["decisions"]),
            actionItems: strings(sections["action_items"]),
            openQuestions: strings(sections["open_questions"]))
    }

    private static func strings(_ value: Any?) -> [String] {
        (value as? [Any])?.compactMap { $0 as? String } ?? []
    }
}
