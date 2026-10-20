import Foundation

// The one after-Stop review: a `summary` decision whose context carries the summary, task
// rows, name substitutions and a notice, answered with `{action, feedback, tasks?, summary?}`.
// The Python side is `scarecrow/summary_review.py` and `scarecrow/review_rows.py`; the wire
// shape is pinned by `tests/fixtures/unified_review_decision.json`.

/// One task row. `source` is `explicit` (a TASK note), `generated` (the summary's action
/// items) or `reviewed` (the owner's own text). Generated identities are echoed only when decoded from the request.
public struct ScarecrowReviewTask: Equatable, Sendable {
    public var text: String
    public var owner: String?
    public var source: String
    var richIdentity: ScarecrowRichReviewIdentity?

    public init(text: String, owner: String? = nil, source: String = "generated") {
        self.text = text
        self.owner = owner
        self.source = source
    }

    /// Rows from a request's `context.tasks`: `{text, owner, source}` objects, or the plain
    /// strings an older runtime sent. Nil when the key is absent; entries without text drop out.
    static func decodeList(_ raw: Any?) -> [ScarecrowReviewTask]? {
        guard let items = raw as? [Any] else { return nil }
        return items.compactMap { item in
            var row: ScarecrowReviewTask
            switch item {
            case let text as String:
                row = .init(text: text)
            case let object as [String: Any]:
                guard let text = object["text"] as? String else { return nil }
                row = .init(text: text, owner: object["owner"] as? String,
                            source: object["source"] as? String ?? "generated")
                row.richIdentity = ScarecrowRichReviewIdentity(object)
            default:
                return nil
            }
            return row.normalized.text.isEmpty ? nil : row
        }
    }

    /// Whitespace collapsed as the runtime does; a blank owner is no owner.
    var normalized: ScarecrowReviewTask {
        func clean(_ value: String) -> String { value.split(whereSeparator: \.isWhitespace).joined(separator: " ") }
        let owner = owner.map(clean).flatMap { $0.isEmpty ? nil : $0 }
        var row = self
        row.text = clean(text); row.owner = owner
        return row
    }
}

/// One spelling change the runtime made to a task: `source` is `roster`, `notes` or `body`.
public struct ScarecrowReviewSubstitution: Equatable, Sendable {
    public let from: String
    public let to: String
    public let source: String

    public init(from: String, to: String, source: String) {
        self.from = from
        self.to = to
        self.source = source
    }

    static func decodeList(_ raw: Any?) -> [ScarecrowReviewSubstitution] {
        (raw as? [[String: Any]] ?? []).compactMap { item in
            guard let from = item["from"] as? String, let to = item["to"] as? String else { return nil }
            return .init(from: from, to: to, source: item["source"] as? String ?? "")
        }
    }
}

/// One answer to the review: Accept finishes; Edit with feedback asks for a corrected round.
public struct ScarecrowReviewAnswer: Equatable, Sendable {
    public enum Action: String, Sendable { case accept, edit }

    public let action: Action
    public let feedback: String
    /// Nil keeps the request's rows; an empty list removes every task.
    public let tasks: [ScarecrowReviewTask]?
    /// Nil keeps the request's summary; text publishes the owner's edited body.
    public let summary: String?

    public init(action: Action, feedback: String = "", tasks: [ScarecrowReviewTask]? = nil, summary: String? = nil) {
        self.action = action
        self.feedback = feedback
        self.tasks = tasks
        self.summary = summary
    }

    /// The decision frame's `value`: compact JSON with every key present (`null` when absent)
    /// in the golden's order. Legacy rows carry `text` and `owner`; decoded generated rows retain their binding.
    public var wireValue: String {
        let rows = tasks.map { list in
            "[" + list.map { row in
                var fields = "\"text\":\(Self.json(row.text)),\"owner\":\(Self.json(row.owner))"
                if let identity = row.richIdentity,
                   let data = try? JSONSerialization.data(withJSONObject: identity.binding, options: [.sortedKeys, .withoutEscapingSlashes]) {
                    fields += ",\"item_id\":\(Self.json(identity.itemID)),\"item_binding\":\(String(decoding: data, as: UTF8.self))"
                        + ",\"kind\":\(Self.json(identity.kind)),\"section\":\(Self.json(identity.section)),\"done\":\(identity.done ? "true" : "false")"
                }
                return "{" + fields + "}"
            }
                .joined(separator: ",") + "]"
        } ?? "null"
        return "{\"action\":\(Self.json(action.rawValue)),\"feedback\":\(Self.json(feedback)),"
            + "\"tasks\":\(rows),\"summary\":\(Self.json(summary))}"
    }

    private static func json(_ text: String?) -> String {
        guard let text,
              let data = try? JSONSerialization.data(
                  withJSONObject: text, options: [.fragmentsAllowed, .withoutEscapingSlashes])
        else { return "null" }
        return String(decoding: data, as: UTF8.self)
    }
}

/// The owner's unsent answer to one review request. The view model keeps it by request id:
/// a replay of the same request keeps it, a `correction_failed` re-ask inherits it, and only a
/// successful round or the run's end replaces it.
public struct ScarecrowReviewDraft: Equatable, Sendable {
    /// A row with a local identity, so editing and removing never mix up two equal texts.
    public struct Row: Equatable, Sendable, Identifiable {
        public let id: UUID
        public var task: ScarecrowReviewTask

        public init(id: UUID = UUID(), task: ScarecrowReviewTask) {
            self.id = id
            self.task = task
        }
    }

    public var requestID: String
    public var summary: String
    public var rows: [Row]
    public var corrections: String

    public init(request: ScarecrowBridgeDecisionRequest) {
        requestID = request.id
        summary = Self.body(of: request)
        rows = (request.tasks ?? []).map { Row(task: $0) }
        corrections = ""
    }

    /// The answer to `request`: rows and body the owner left as the request has them go out as
    /// null, so an untouched Accept changes nothing. Feedback travels only with Edit.
    public func answer(_ action: ScarecrowReviewAnswer.Action,
                       for request: ScarecrowBridgeDecisionRequest) -> ScarecrowReviewAnswer {
        let body = summary.trimmingCharacters(in: .whitespacesAndNewlines)
        return .init(
            action: action,
            feedback: action == .edit ? corrections.trimmingCharacters(in: .whitespacesAndNewlines) : "",
            tasks: hasRowChanges(for: request) ? editedTasks : nil,
            summary: body == Self.body(of: request) ? nil : body)
    }

    /// Whether the rows differ from the request's, by normalized text and owner.
    public func hasRowChanges(for request: ScarecrowBridgeDecisionRequest) -> Bool {
        Self.keys(editedTasks) != Self.keys((request.tasks ?? []).map(\.normalized))
    }

    /// Puts the request's rows back, undoing every row edit and removal.
    public mutating func restoreRows(from request: ScarecrowBridgeDecisionRequest) {
        rows = (request.tasks ?? []).map { Row(task: $0) }
    }

    public var hasCorrections: Bool {
        !corrections.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
    }

    private var editedTasks: [ScarecrowReviewTask] {
        rows.map(\.task.normalized).filter { !$0.text.isEmpty }
    }

    private static func keys(_ tasks: [ScarecrowReviewTask]) -> [[Data?]] {
        tasks.map { task in
            let values: [String?] = [task.text, task.owner, task.richIdentity.map { $0.done ? "true" : "false" }]
            return values.map { $0.map { Data($0.utf8) } }
        }
    }

    private static func body(of request: ScarecrowBridgeDecisionRequest) -> String {
        request.summary?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
    }
}
