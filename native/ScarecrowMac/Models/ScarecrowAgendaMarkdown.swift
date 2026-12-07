import Foundation

/// Outcome of preparing parsed agenda items against an existing agenda.
public struct ScarecrowAgendaImportResult: Equatable, Sendable {
    public let addedItems: [ScarecrowAgendaItem]
    public let skipped: Int
    public let notice: String

    public var addedIDs: [String] { addedItems.map(\.id) }

    public init(addedItems: [ScarecrowAgendaItem], skipped: Int, notice: String) {
        self.addedItems = addedItems
        self.skipped = skipped
        self.notice = notice
    }
}

/// Pure Markdown list parser and file reader for importing agenda items.
public enum ScarecrowAgendaMarkdown {
    public static let maxInputBytes = 64 * 1024
    public static let maxItems = ScarecrowAgendaDocument.maxItems
    public static let maxTextCharacters = ScarecrowAgendaDocument.maxTextCharacters
    public static let fileTooLargeCopy = "File too large"

    private static let boldRegex = try! NSRegularExpression(
        pattern: #"\*\*(?=\S)(.+?)(?<=\S)\*\*"#
    )
    private static let italicUnderscoreRegex = try! NSRegularExpression(
        pattern: #"(?<![\p{L}\p{N}_])_(?=\S)(.+?)(?<=\S)_(?![\p{L}\p{N}_])"#
    )

    /// Parses Markdown or plain-text list lines into agenda items and a skipped count.
    public static func parse(_ text: String) -> (items: [ScarecrowAgendaItem], skipped: Int) {
        guard text.utf8.count <= maxInputBytes else {
            return (items: [], skipped: -1)
        }

        let normalized = text.hasPrefix("\u{FEFF}") ? String(text.dropFirst()) : text
        let lines = normalized.split(omittingEmptySubsequences: false, whereSeparator: \.isNewline)

        var items: [ScarecrowAgendaItem] = []
        var skipped = 0

        for rawLine in lines {
            let trimmed = rawLine.trimmingCharacters(in: .whitespacesAndNewlines)
            if trimmed.isEmpty || isHeading(trimmed) {
                continue
            }

            guard let (rawBody, manual) = matchListMarker(trimmed) else {
                skipped += 1
                continue
            }

            let cleaned = cleanItemText(rawBody)
            guard !cleaned.text.isEmpty else {
                skipped += 1
                continue
            }

            guard items.count < maxItems else {
                skipped += 1
                continue
            }

            items.append(
                ScarecrowAgendaItem(
                    id: UUID().uuidString,
                    text: cleaned.text,
                    priority: cleaned.priority,
                    manual: manual
                )
            )
        }

        return (items: items, skipped: skipped)
    }

    /// Formats the user-facing import notice from added and skipped counts.
    public static func formatNotice(added: Int, skipped: Int) -> String {
        if skipped < 0 {
            return fileTooLargeCopy
        }
        let base = added == 1 ? "Added 1 item" : "Added \(added) items"
        return skipped > 0 ? "\(base), skipped \(skipped)" : base
    }

    /// Filters parsed items against remaining capacity and existing IDs.
    public static func prepareImport(
        _ parsed: (items: [ScarecrowAgendaItem], skipped: Int),
        existingItems: [ScarecrowAgendaItem]
    ) -> ScarecrowAgendaImportResult {
        if parsed.skipped < 0 {
            return ScarecrowAgendaImportResult(addedItems: [], skipped: -1, notice: fileTooLargeCopy)
        }

        let remainingSlots = max(0, maxItems - existingItems.count)
        var seenIDs = Set(existingItems.map(\.id))
        var accepted: [ScarecrowAgendaItem] = []

        for item in parsed.items {
            guard accepted.count < remainingSlots else { break }
            let trimmedText = item.text.trimmingCharacters(in: .whitespacesAndNewlines)
            guard !trimmedText.isEmpty, !trimmedText.contains("\0"),
                  trimmedText.unicodeScalars.count <= maxTextCharacters else {
                continue
            }
            var candidateID = item.id.trimmingCharacters(in: .whitespacesAndNewlines)
            if candidateID.isEmpty || candidateID.contains("\0")
                || candidateID.unicodeScalars.count > ScarecrowAgendaDocument.maxIDCharacters
                || seenIDs.contains(candidateID)
            {
                candidateID = UUID().uuidString
            }
            seenIDs.insert(candidateID)
            accepted.append(
                ScarecrowAgendaItem(
                    id: candidateID,
                    text: trimmedText,
                    priority: item.priority,
                    manual: item.manual
                )
            )
        }

        let overflow = max(0, parsed.items.count - accepted.count)
        let totalSkipped = parsed.skipped + overflow
        return ScarecrowAgendaImportResult(
            addedItems: accepted,
            skipped: totalSkipped,
            notice: formatNotice(added: accepted.count, skipped: totalSkipped)
        )
    }

    /// Reads and parses a regular UTF-8 text/Markdown file up to 64 KiB.
    public static func parseFile(at url: URL) throws -> (items: [ScarecrowAgendaItem], skipped: Int) {
        let resolvedURL = url.resolvingSymlinksInPath()
        let resourceValues = try resolvedURL.resourceValues(forKeys: [.isRegularFileKey])
        guard resourceValues.isRegularFile == true else {
            throw CocoaError(.fileReadCorruptFile)
        }

        let handle = try FileHandle(forReadingFrom: resolvedURL)
        defer { try? handle.close() }

        let data = try handle.read(upToCount: maxInputBytes + 1) ?? Data()
        if data.count > maxInputBytes {
            return (items: [], skipped: -1)
        }

        guard let text = String(data: data, encoding: .utf8) else {
            throw CocoaError(.fileReadInapplicableStringEncoding)
        }
        return parse(text)
    }

    private static func isHeading(_ trimmed: String) -> Bool {
        var hashes = 0
        var index = trimmed.startIndex
        while index < trimmed.endIndex && trimmed[index] == "#" {
            hashes += 1
            if hashes > 6 { return false }
            index = trimmed.index(after: index)
        }
        guard hashes >= 1 else { return false }
        return index == trimmed.endIndex || trimmed[index].isWhitespace
    }

    private static func matchListMarker(_ trimmed: String) -> (body: String, manual: ScarecrowAgendaManualMark?)? {
        if trimmed.hasPrefix("- [x] ") || trimmed.hasPrefix("- [X] ") {
            return (String(trimmed.dropFirst(6)), .done)
        }
        if trimmed.hasPrefix("- [ ] ") {
            return (String(trimmed.dropFirst(6)), nil)
        }
        if trimmed.hasPrefix("- ") || trimmed.hasPrefix("* ") || trimmed.hasPrefix("+ ") {
            return (String(trimmed.dropFirst(2)), nil)
        }

        var index = trimmed.startIndex
        while index < trimmed.endIndex, trimmed[index].isASCII, trimmed[index].isNumber {
            index = trimmed.index(after: index)
        }
        guard index > trimmed.startIndex, index < trimmed.endIndex else {
            return nil
        }
        let punctuation = trimmed[index]
        guard punctuation == "." || punctuation == ")" else {
            return nil
        }
        let afterPunctuation = trimmed.index(after: index)
        guard afterPunctuation < trimmed.endIndex, trimmed[afterPunctuation] == " " else {
            return nil
        }
        let bodyStart = trimmed.index(after: afterPunctuation)
        return (String(trimmed[bodyStart...]), nil)
    }

    private static func cleanItemText(_ rawBody: String) -> (text: String, priority: Bool) {
        var body = rawBody
            .replacingOccurrences(of: "\0", with: "")
            .trimmingCharacters(in: .whitespacesAndNewlines)
        var priority = false

        extractPriority(&body, priority: &priority)
        body = stripEmphasis(body).trimmingCharacters(in: .whitespacesAndNewlines)
        extractPriority(&body, priority: &priority)
        body = stripEmphasis(body).trimmingCharacters(in: .whitespacesAndNewlines)

        let truncated = truncate(body, maxCharacters: maxTextCharacters)
            .trimmingCharacters(in: .whitespacesAndNewlines)
        return (truncated, priority)
    }

    private static func extractPriority(_ body: inout String, priority: inout Bool) {
        if body.hasPrefix("!") {
            priority = true
            body = String(body.dropFirst()).trimmingCharacters(in: .whitespacesAndNewlines)
        }
        let suffix = " (priority)"
        if body.count >= suffix.count, body.suffix(suffix.count).lowercased() == suffix {
            priority = true
            body = String(body.dropLast(suffix.count)).trimmingCharacters(in: .whitespacesAndNewlines)
        }
    }

    private static func stripEmphasis(_ value: String) -> String {
        var current = value
        for _ in 0..<2 {
            let boldRange = NSRange(current.startIndex..<current.endIndex, in: current)
            current = boldRegex.stringByReplacingMatches(in: current, range: boldRange, withTemplate: "$1")
            let italicRange = NSRange(current.startIndex..<current.endIndex, in: current)
            current = italicUnderscoreRegex.stringByReplacingMatches(in: current, range: italicRange, withTemplate: "$1")
        }
        return current
    }

    private static func truncate(_ text: String, maxCharacters: Int) -> String {
        var result = ""
        var scalarCount = 0
        var charCount = 0
        for character in text {
            let nextScalars = character.unicodeScalars.count
            if charCount + 1 > maxCharacters || scalarCount + nextScalars > maxCharacters {
                break
            }
            result.append(character)
            charCount += 1
            scalarCount += nextScalars
        }
        return result
    }
}
