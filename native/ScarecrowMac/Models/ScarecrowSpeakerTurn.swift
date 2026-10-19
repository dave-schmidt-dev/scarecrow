import Foundation

/// Value type representing one speaker turn rendered in Capture's live transcript.
public struct ScarecrowSpeakerTurn: Identifiable, Equatable, Sendable {
    public let id: String
    public let elapsed: Double?
    public let source: String?
    public let text: String
    public let formattedText: String?
    public var displayText: String { formattedText ?? text }
    public let speakerID: String?
    public let speakerName: String
    public let isHumanLabel: Bool
    /// The whole transcript line this row was split from, or nil for whole lines.
    public let parentEntryID: String?
    /// Snapshot `color_index` for this speaker's badge; nil falls back to a name-based color.
    public let colorIndex: Int?

    public init(
        id: String,
        elapsed: Double?,
        source: String?,
        text: String,
        speakerID: String?,
        speakerName: String,
        isHumanLabel: Bool = false,
        parentEntryID: String? = nil,
        formattedText: String? = nil,
        colorIndex: Int? = nil
    ) {
        self.id = id
        self.elapsed = elapsed
        self.source = source
        self.text = text
        self.formattedText = formattedText
        self.speakerID = speakerID
        self.speakerName = speakerName
        self.isHumanLabel = isHumanLabel
        self.parentEntryID = parentEntryID
        self.colorIndex = colorIndex
    }

    /// Tooltip for a Remove line control on a split part, shared by every Remove affordance.
    public static let rejoinToRemoveHelp = "Rejoin the line to remove it"

    /// Parent line id of a `<parent>~<k>` split-part id (k in 1...4), or nil for a whole line.
    /// Mirrors `live_speaker_split.split_parent`, which the runtime uses to refuse a part removal.
    public static func splitParentID(of entryID: String) -> String? {
        guard let tilde = entryID.firstIndex(of: "~") else { return nil }
        let parent = entryID[..<tilde]
        let suffix = entryID[entryID.index(after: tilde)...]
        guard !parent.isEmpty, !suffix.isEmpty, suffix.allSatisfy({ ("0"..."9").contains($0) }),
              let part = Int(suffix), (1...4).contains(part) else { return nil }
        return String(parent)
    }

    /// A whole line can be removed; a split part cannot, because the finished recording only
    /// knows whole lines. Rejoin the parts first (the whole line removes every part).
    public var canRemoveLine: Bool {
        !id.isEmpty && parentEntryID == nil && Self.splitParentID(of: id) == nil
    }

    /// True when this turn continues `previous`: same speaker on the same source,
    /// so Capture shows the speaker chip and source tag only once per run.
    public func continues(_ previous: ScarecrowSpeakerTurn?) -> Bool {
        guard let previous, previous.source == source else { return false }
        switch (speakerID, previous.speakerID) {
        case let (id?, previousID?): return id == previousID
        case (nil, nil): return previous.speakerName == speakerName
        default: return false
        }
    }

    /// Pure builder projecting live mirror entries into speaker turns.
    ///
    /// Orders expanded rows by elapsed time, then parent arrival and segment index; excludes
    /// deleted and non-transcript entries. Explicit non-empty
    /// speaker fields take precedence; otherwise a line is named for its audio source ("Mic
    /// speaker", "System speaker"; see `defaultName(forSource:)`), customizable via the optional
    /// `speakers` map.
    /// An entry named by `splits` expands into one `~k` turn per word segment. `colorIndexes`
    /// maps speaker ids to the snapshot badge index, and `excluded` lists lines the owner removed
    /// (a whole line; a single `~k` segment only from a journal written before parts became
    /// irremovable); neither appears as a turn.
    public static func turns(
        from entries: [ScarecrowLiveEntry],
        speakers: [String: String] = [:],
        journalAssignments: [String: (speakerID: String, name: String)] = [:],
        splits: [String: [Int]] = [:],
        colorIndexes: [String: Int] = [:],
        excluded: Set<String> = []
    ) -> [ScarecrowSpeakerTurn] {
        timeline(from: entries, speakers: speakers, journalAssignments: journalAssignments,
                 splits: splits, colorIndexes: colorIndexes, excluded: excluded).turns
    }

    /// `turns(from:)` and `ScarecrowSpeakerBlock.breaksBefore(in:)` from one ordering pass.
    public static func timeline(
        from entries: [ScarecrowLiveEntry],
        speakers: [String: String] = [:],
        journalAssignments: [String: (speakerID: String, name: String)] = [:],
        splits: [String: [Int]] = [:],
        colorIndexes: [String: Int] = [:],
        excluded: Set<String> = []
    ) -> (turns: [ScarecrowSpeakerTurn], breaks: Set<String>) {
        var turns: [ScarecrowSpeakerTurn] = []
        turns.reserveCapacity(entries.count)

        /// Journal-first fallback chain shared by whole lines and split segments.
        func resolveSpeaker(
            journalEntryID: String,
            rawSpeaker: String?,
            sourceKey: String
        ) -> (id: String?, name: String, isHuman: Bool) {
            if let journal = journalAssignments[journalEntryID] {
                return (journal.speakerID, journal.name, true)
            }
            if let raw = rawSpeaker, !raw.isEmpty {
                return (raw, speakers[raw] ?? raw, false)
            }
            if let mapped = speakers[sourceKey], !mapped.isEmpty {
                return (mapped, mapped, false)
            }
            return (nil, defaultName(forSource: sourceKey), false)
        }

        let rows = orderedRows(from: entries, splits: splits, excluded: excluded)
        for row in rows {
            let entry = row.entry
            if let entryType = entry.entryType, entryType != "transcript" { continue }
            let resolved = resolveSpeaker(
                journalEntryID: row.id,
                rawSpeaker: entry.speaker?.trimmingCharacters(in: .whitespacesAndNewlines),
                sourceKey: entry.source ?? "")
            turns.append(ScarecrowSpeakerTurn(
                id: row.id, elapsed: row.elapsed, source: entry.source, text: row.text,
                speakerID: resolved.id, speakerName: resolved.name, isHumanLabel: resolved.isHuman,
                parentEntryID: row.parentEntryID,
                colorIndex: resolved.id.flatMap { colorIndexes[$0] }))
        }

        return (turns, breaks(in: rows))
    }

    /// Rows that follow a divider or annotation, which ends a run even with no rendered turn.
    fileprivate static func breaks(in rows: [OrderedRow]) -> Set<String> {
        var result = Set<String>()
        var interrupted = false
        for row in rows {
            if let type = row.entry.entryType, type != "transcript" {
                interrupted = true
            } else {
                if interrupted { result.insert(row.id) }
                interrupted = false
            }
        }
        return result
    }

    fileprivate struct OrderedRow {
        let entry: ScarecrowLiveEntry
        let id: String
        let elapsed: Double?
        let text: String
        let parentEntryID: String?
    }

    /// Shared expansion/order for rendering and divider boundaries. Enumerated offsets retain
    /// parent arrival and segment order on ties, without relying on the sorting algorithm.
    fileprivate static func orderedRows(
        from entries: [ScarecrowLiveEntry], splits: [String: [Int]], excluded: Set<String>
    ) -> [OrderedRow] {
        var rows: [OrderedRow] = []
        for entry in entries where !entry.isDeleted && !excluded.contains(entry.entryID) {
            guard (entry.entryType == nil || entry.entryType == "transcript"),
                  let boundaries = splitBoundaries(for: entry, splits: splits) else {
                rows.append(OrderedRow(entry: entry, id: entry.entryID, elapsed: entry.elapsed,
                                       text: entry.text ?? "", parentEntryID: nil))
                continue
            }
            let words = entry.words ?? []
            var start = 0
            for (offset, end) in (boundaries + [words.count]).enumerated() {
                let segment = words[start..<end]
                let id = "\(entry.entryID)~\(offset + 1)"
                defer { start = end }
                if excluded.contains(id) { continue }
                rows.append(OrderedRow(
                    entry: entry, id: id,
                    elapsed: entry.elapsed.map { $0 + (segment.first?.start ?? 0) },
                    text: segment.map(\.text).joined(separator: " "), parentEntryID: entry.entryID))
            }
        }
        return rows.enumerated().sorted { first, second in
            let firstTime = first.element.elapsed.flatMap { $0.isFinite ? $0 : nil } ?? 0
            let secondTime = second.element.elapsed.flatMap { $0.isFinite ? $0 : nil } ?? 0
            if firstTime != secondTime { return firstTime < secondTime }
            return first.offset < second.offset
        }.map(\.element)
    }

    /// The name a line shows before the runtime names its speaker, matching the runtime's source
    /// defaults (`ls:mic` "Mic speaker", `ls:sys` "System speaker"). A line without a source is
    /// a microphone line in the runtime, so it reads "Mic speaker" too.
    public static func defaultName(forSource source: String?) -> String {
        // Same source spellings as ScarecrowLiveSpeakers.priorMember(forSource:).
        switch source?.lowercased() ?? "" {
        case "", "mic", "microphone": return "Mic speaker"
        case "sys", "system": return "System speaker"
        default: return "Speaker"
        }
    }

    /// Valid split indexes for `entry`, or nil when the line must render whole.
    private static func splitBoundaries(
        for entry: ScarecrowLiveEntry,
        splits: [String: [Int]]
    ) -> [Int]? {
        guard let boundaries = splits[entry.entryID], !boundaries.isEmpty,
              let words = entry.words, !words.isEmpty else { return nil }
        guard boundaries.allSatisfy({ $0 >= 1 && $0 < words.count }) else { return nil }
        guard zip(boundaries, boundaries.dropFirst()).allSatisfy({ $0.0 < $0.1 }) else { return nil }
        return boundaries
    }
}

/// Display-only run. Identity and edit addresses remain anchored to original turns.
public struct ScarecrowSpeakerBlock: Identifiable, Equatable, Sendable {
    public private(set) var turns: [ScarecrowSpeakerTurn]
    public var id: String { turns[0].id }
    public var first: ScarecrowSpeakerTurn { turns[0] }
    public var text: String {
        turns.map { $0.displayText.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }.joined(separator: " ")
    }
    public init(_ turn: ScarecrowSpeakerTurn) { turns = [turn] }

    /// Split pieces merge like whole lines: Rejoin stays reachable because the block's
    /// editor lists every original turn, including each split piece.
    public func canAppend(_ turn: ScarecrowSpeakerTurn) -> Bool {
        guard let last = turns.last else { return false }
        return turn.continues(last)
    }
    /// Extends the run in place; callers keep the open block outside any array so this stays O(1).
    public mutating func append(_ turn: ScarecrowSpeakerTurn) { turns.append(turn) }

    /// An intervening divider or annotation ends a run even if it has no rendered turn.
    public static func breaksBefore(
        in entries: [ScarecrowLiveEntry], excluded: Set<String> = [], splits: [String: [Int]] = [:]
    ) -> Set<String> {
        ScarecrowSpeakerTurn.breaks(
            in: ScarecrowSpeakerTurn.orderedRows(from: entries, splits: splits, excluded: excluded))
    }

    public static func group(_ turns: [ScarecrowSpeakerTurn], breaksBefore: Set<String> = []) -> [Self] {
        var blocks: [Self] = []
        var open: Self?
        for turn in turns {
            if !breaksBefore.contains(turn.id), open?.canAppend(turn) == true {
                open?.append(turn)
            } else {
                if let block = open { blocks.append(block) }
                open = Self(turn)
            }
        }
        if let block = open { blocks.append(block) }
        return blocks
    }
}
