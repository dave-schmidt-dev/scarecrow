import Foundation

/// The summary body split into `## ` sections, so Recording detail edits one section
/// at a time while the draft payload stays the whole body.
///
/// `split` cuts before every line that starts with `## ` (not `###`); the parts
/// concatenate back to the body byte for byte. A section edit carries a `Frame`, the
/// exact text before and after it, so the other sections are sent unchanged even if
/// the edit adds a heading of its own.
enum ScarecrowSummarySections {
    struct Frame: Equatable, Sendable {
        let prefix: String
        let suffix: String

        func compose(_ text: String) -> String { prefix + text + suffix }
    }

    struct Section: Equatable, Identifiable, Sendable {
        let index: Int
        let text: String
        /// Action Items are edited as task rows, never as summary text.
        let isEditable: Bool

        var id: String { ScarecrowSummarySections.draftID(index) }
    }

    static func draftID(_ index: Int) -> String { "section:\(index)" }

    static func index(ofDraftID id: String?) -> Int? {
        guard let id, id.hasPrefix("section:") else { return nil }
        return Int(id.dropFirst("section:".count))
    }

    static func split(_ body: String) -> [String] {
        var cuts = [body.startIndex]
        var line = body.startIndex
        while line < body.endIndex {
            if line != body.startIndex, body[line...].hasPrefix("## ") { cuts.append(line) }
            guard let newline = body[line...].firstIndex(of: "\n") else { break }
            line = body.index(after: newline)
        }
        cuts.append(body.endIndex)
        return zip(cuts, cuts.dropFirst()).compactMap { start, end in
            start < end ? String(body[start..<end]) : nil
        }
    }

    static func sections(_ body: String) -> [Section] {
        split(body).enumerated().map { index, part in
            Section(index: index, text: trimmedEnd(part).text, isEditable: !isActionItems(part))
        }
    }

    /// The editor text for section `index` (trailing blank lines left in the frame) and
    /// the frame that puts it back; nil for a section that cannot be edited.
    static func edit(_ body: String, section index: Int) -> (text: String, frame: Frame)? {
        let parts = split(body)
        guard parts.indices.contains(index), !isActionItems(parts[index]) else { return nil }
        let (text, trailing) = trimmedEnd(parts[index])
        return (text, Frame(prefix: parts[..<index].joined(),
                            suffix: trailing + parts[(index + 1)...].joined()))
    }

    /// `## Action Items`, in any case and with an optional colon.
    static func isActionItems(_ part: String) -> Bool {
        let heading = part.prefix { $0 != "\n" }.lowercased()
        guard heading.hasPrefix("## ") else { return false }
        let title = heading.dropFirst(3).trimmingCharacters(in: .whitespaces)
        return title == "action items" || title == "action items:"
    }

    private static func trimmedEnd(_ part: String) -> (text: String, trailing: String) {
        var end = part.endIndex
        while end > part.startIndex, part[part.index(before: end)].isWhitespace { end = part.index(before: end) }
        return (String(part[..<end]), String(part[end...]))
    }
}
