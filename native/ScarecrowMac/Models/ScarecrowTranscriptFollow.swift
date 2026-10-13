import CoreGraphics

/// Decides when the live transcript auto-scrolls to new lines.
///
/// Follow mode ends only when the owner scrolls (a live scroll that leaves the
/// bottom) and resumes when the bottom is visible again or the owner jumps to
/// latest. Layout changes caused by appended lines never end it, and neither
/// does our own programmatic scroll, so frequent updates cannot fight a reader.
public enum ScarecrowTranscriptFollow {
    /// Points past the viewport edge within which the sentinel still counts as the live edge.
    public static let bottomTolerance: CGFloat = 24

    /// Whether the 1pt sentinel after the last row is at (or near) the viewport bottom.
    public static func isAtBottom(sentinelMinY: CGFloat, viewportHeight: CGFloat) -> Bool {
        guard viewportHeight > 0 else { return true }
        return sentinelMinY < viewportHeight + bottomTolerance
    }

    /// The follow state after the bottom sentinel moved.
    public static func next(
        isFollowing: Bool,
        atBottom: Bool,
        userIsScrolling: Bool
    ) -> Bool {
        if atBottom { return isFollowing || userIsScrolling }
        return userIsScrolling ? false : isFollowing
    }
}

/// Holds block boundaries while the reader is away, but applies edits in their existing slots.
@MainActor
struct ScarecrowHeldTranscriptTimeline {
    typealias Item = ScarecrowMacContentView.CaptureTimelineItem
    private(set) var items: [Item] = []
    private(set) var queuedCount = 0
    private var session: String?
    private var initialized = false
    private var latestElapsed = -Double.infinity

    func updating(_ incoming: [Item], session: String?, following: Bool) -> Self {
        var result = self
        result.update(incoming, session: session, following: following)
        return result
    }

    private mutating func update(_ incoming: [Item], session: String?, following: Bool) {
        if !initialized || self.session != session || following {
            items = incoming
            queuedCount = 0
            self.session = session
            initialized = true
            latestElapsed = incoming.flatMap(\.rows).map(\.elapsed).max() ?? -Double.infinity
            return
        }
        let rows = incoming.flatMap(\.rows)
        let byID = Dictionary(rows.map { ($0.id, $0) }, uniquingKeysWith: { _, last in last })
        let oldRows = items.flatMap(\.rows)
        let oldIDs = Set(oldRows.map(\.id))
        var lastPart: [String: String] = [:]
        for case .turn(let turn) in oldRows {
            if let parent = turn.parentEntryID { lastPart[parent] = turn.id }
        }
        var consumed = Set<String>()
        // Each old block remains a separate slot. A reassignment can divide that slot;
        // a split or rejoin replaces the original line there, never at its new time rank.
        items = items.flatMap { item -> [Item] in
            let edited = item.rows.flatMap { old -> [ScarecrowHeldTranscriptRow] in
                var replacements: [ScarecrowHeldTranscriptRow]
                if let exact = byID[old.id] { replacements = [exact] }
                else if case .turn(let turn) = old {
                    replacements = rows.filter { row in
                        guard case .turn(let candidate) = row else { return false }
                        return candidate.parentEntryID == turn.id || candidate.id == turn.parentEntryID
                    }
                } else { replacements = [] }
                if case .turn(let turn) = old, let parent = turn.parentEntryID, lastPart[parent] == turn.id {
                    replacements += rows.filter { row in
                        guard case .turn(let candidate) = row else { return false }
                        return candidate.parentEntryID == parent && !oldIDs.contains(candidate.id)
                    }
                }
                return replacements.filter { consumed.insert($0.id).inserted }
            }
            return Self.group(edited)
        }
        let newRows = rows.filter { !consumed.contains($0.id) }
        let lastID = items.flatMap(\.rows).last?.id
        let boundary = rows.lastIndex { $0.id == lastID }
        let indexes = Dictionary(rows.enumerated().map { ($0.element.id, $0.offset) }, uniquingKeysWith: { _, last in last })
        let appended = newRows.filter { row in
            if let boundary, let index = indexes[row.id] { return index > boundary }
            return row.elapsed >= latestElapsed
        }
        queuedCount = newRows.count - appended.count
        let appendedIDs = Set(appended.map(\.id))
        // Preserve incoming divider/block boundaries among new tail rows too.
        items += incoming.flatMap { item in Self.group(item.rows.filter { appendedIDs.contains($0.id) }) }
        latestElapsed = max(latestElapsed, appended.map(\.elapsed).max() ?? -Double.infinity)
    }

    private static func group(_ rows: [ScarecrowHeldTranscriptRow]) -> [Item] {
        var items: [Item] = []
        for row in rows {
            switch row {
            case .annotation(let annotation): items.append(.annotation(annotation))
            case .turn(let turn):
                if case .block(let block) = items.last, block.canAppend(turn) {
                    items[items.count - 1] = .block(block.appending(turn))
                } else { items.append(.block(ScarecrowSpeakerBlock(turn))) }
            }
        }
        return items
    }
}

fileprivate enum ScarecrowHeldTranscriptRow {
    case turn(ScarecrowSpeakerTurn)
    case annotation(ScarecrowMacSavedAnnotation)
    var id: String {
        switch self {
        case .turn(let turn): return turn.id
        case .annotation(let annotation): return "annotation-\(annotation.id)"
        }
    }
    var elapsed: Double {
        switch self {
        case .turn(let turn): return turn.elapsed ?? 0
        case .annotation(let annotation): return annotation.elapsed
        }
    }
}

extension ScarecrowMacContentView.CaptureTimelineItem {
    fileprivate var rows: [ScarecrowHeldTranscriptRow] {
        switch self {
        case .block(let block): return block.turns.map(ScarecrowHeldTranscriptRow.turn)
        case .annotation(let annotation): return [.annotation(annotation)]
        }
    }
}
