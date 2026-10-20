import Foundation

/// One Action Items row in the Recording detail task editor.
struct ScarecrowTaskRow: Codable, Equatable, Sendable {
    var done = false
    var owner = ""
    var text = ""

    /// The task as a summary and the tasks payload store it: `(Owner) text`, or the text alone.
    var task: String { ScarecrowTaskRows.joinOwner(owner, text) }
}

/// The Action Items line grammar shared with `scarecrow/task_lines.py`: `- [ ] (Owner) text`.
/// `ScarecrowTaskRowsTests` and `tests/test_task_lines.py` check the same cases.
///
/// An open task edit keeps its rows as the draft text, a sorted-key JSON array, so an
/// owner and its text stay apart while typing; the payload sent to the runtime is the
/// joined task lines plus the indices of done rows.
enum ScarecrowTaskRows {
    static let ownerLimit = 80
    /// The runtime refuses a tasks payload longer than this.
    static let rowLimit = 256

    private static let owner = try? NSRegularExpression(
        pattern: #"^\(([^()\n]{1,80})\)(?:\s+(.*))?$"#, options: [.dotMatchesLineSeparators])
    private static let checkbox = try? NSRegularExpression(
        pattern: #"^- \[([ xX])\]\s*(.*)$"#, options: [.dotMatchesLineSeparators])
    private static let section = try? NSRegularExpression(
        pattern: #"(?ms)^## Action Items\n(.*?)(?=^## |\n---\n|\z)"#)

    /// Split `(Owner) text` into its owner and text; with no owner prefix the owner is empty.
    static func splitOwner(_ task: String) -> (owner: String, text: String) {
        let task = task.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let groups = match(owner, task),
              let name = groups[0]?.trimmingCharacters(in: .whitespacesAndNewlines), !name.isEmpty
        else { return ("", task) }
        return (name, (groups[1] ?? "").trimmingCharacters(in: .whitespacesAndNewlines))
    }

    /// Inverse of `splitOwner`. Parentheses and length past `ownerLimit` are dropped from
    /// the owner, or the line would no longer read back as one.
    static func joinOwner(_ owner: String, _ text: String) -> String {
        let name = String(oneLine(owner.replacingOccurrences(of: "(", with: " ")
            .replacingOccurrences(of: ")", with: " ")).prefix(ownerLimit))
            .trimmingCharacters(in: .whitespaces)
        let text = oneLine(text)
        guard !name.isEmpty else { return text }
        return text.isEmpty ? "(\(name))" : "(\(name)) \(text)"
    }

    /// One `- [ ]` or `- [x]` line, or nil for any other line.
    static func parse(_ line: String) -> ScarecrowTaskRow? {
        guard let groups = match(checkbox, line.trimmingCharacters(in: .whitespacesAndNewlines)) else { return nil }
        let (owner, text) = splitOwner(groups[1] ?? "")
        return ScarecrowTaskRow(done: groups[0] != " ", owner: owner, text: text)
    }

    /// The rows of a summary's first Action Items section (the runtime's `action_items()`).
    static func rows(summary: String) -> [ScarecrowTaskRow] {
        guard let body = match(section, summary)?[0] else { return [] }
        return body.components(separatedBy: .newlines).compactMap(parse)
    }

    static func draftText(_ rows: [ScarecrowTaskRow]) -> String {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        return (try? encoder.encode(rows)).flatMap { String(data: $0, encoding: .utf8) } ?? "[]"
    }

    static func draftText(summary: String) -> String { draftText(rows(summary: summary)) }

    /// Rows of a draft; plain text (one task per line) is read as open tasks.
    static func rows(draftText: String) -> [ScarecrowTaskRow] {
        if let rows = try? JSONDecoder().decode([ScarecrowTaskRow].self, from: Data(draftText.utf8)) { return rows }
        return draftText.components(separatedBy: .newlines).compactMap { line in
            let (owner, text) = splitOwner(line)
            return owner.isEmpty && text.isEmpty ? nil : ScarecrowTaskRow(owner: owner, text: text)
        }
    }

    /// The `tasks` payload: blank rows are left out and `done` indexes the rows actually sent.
    /// `done` is always present, so unchecking a task is never undone by parent matching.
    static func payload(draftText: String) -> [String: Any] {
        let kept = rows(draftText: draftText).filter { !$0.task.isEmpty }
        return ["tasks": kept.map(\.task), "done": kept.indices.filter { kept[$0].done }]
    }

    private static func oneLine(_ value: String) -> String {
        value.split(whereSeparator: \.isWhitespace).joined(separator: " ")
    }

    /// Capture groups 1 and 2 of a whole-string match (2 is nil when the pattern has one).
    private static func match(_ expression: NSRegularExpression?, _ value: String) -> [String?]? {
        guard let expression,
              let result = expression.firstMatch(in: value, range: NSRange(value.startIndex..., in: value))
        else { return nil }
        return (1...2).map { index in
            guard index < result.numberOfRanges, let range = Range(result.range(at: index), in: value) else { return nil }
            return String(value[range])
        }
    }
}
