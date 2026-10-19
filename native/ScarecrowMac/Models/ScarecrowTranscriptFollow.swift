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
    /// Latest elapsed among shown rows; nil until a held update needs it.
    private var latestElapsed: Double?
    /// While held: the rows of `items` and their IDs, kept for the append path.
    private var heldRows: [ScarecrowHeldTranscriptRow]?
    private var heldIDs: Set<String> = []
    /// Tests turn the append path off to compare it with the full reconcile.
    var appendFastPath = true
    private(set) var fastAppends = 0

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
            latestElapsed = nil
            heldRows = nil
            heldIDs = []
            return
        }
        let rows = incoming.flatMap(\.rows)
        let oldRows = heldRows ?? items.flatMap(\.rows)
        if heldRows == nil { heldIDs = Set(oldRows.map(\.id)) }
        let latestElapsed = self.latestElapsed ?? oldRows.map(\.elapsed).max() ?? -Double.infinity
        if appendFastPath, appendOnly(rows, after: oldRows, incoming: incoming, latest: latestElapsed) { return }
        let byID = Dictionary(rows.map { ($0.id, $0) }, uniquingKeysWith: { _, last in last })
        let oldIDs = heldIDs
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
        self.latestElapsed = max(latestElapsed, appended.map(\.elapsed).max() ?? -Double.infinity)
        heldRows = items.flatMap(\.rows)
        heldIDs = Set(heldRows?.map(\.id) ?? [])
    }

    /// The full reconcile's result when the held rows are exactly the start of
    /// `rows` and only new rows follow: every slot stays and the new rows are
    /// past the boundary, so only the tail's items need grouping.
    private mutating func appendOnly(
        _ rows: [ScarecrowHeldTranscriptRow], after oldRows: [ScarecrowHeldTranscriptRow],
        incoming: [Item], latest: Double
    ) -> Bool {
        guard !oldRows.isEmpty, rows.count >= oldRows.count,
              rows[..<oldRows.count].elementsEqual(oldRows) else { return false }
        let tail = rows[oldRows.count...]
        var tailIDs = Set<String>()
        guard tail.allSatisfy({ !heldIDs.contains($0.id) && tailIDs.insert($0.id).inserted }) else { return false }
        var need = tail.count, start = incoming.endIndex
        while need > 0 {
            start -= 1
            need -= incoming[start].rows.count
        }
        for (index, item) in incoming[start...].enumerated() {
            let itemRows = item.rows
            items += Self.group(index == 0 ? Array(itemRows.suffix(itemRows.count + need)) : itemRows)
        }
        queuedCount = 0
        latestElapsed = max(latest, tail.map(\.elapsed).max() ?? -Double.infinity)
        heldRows = rows
        heldIDs.formUnion(tailIDs)
        fastAppends += 1
        return true
    }

    private static func group(_ rows: [ScarecrowHeldTranscriptRow]) -> [Item] {
        var runs = ScarecrowSpeakerBlock.Runs()
        for row in rows {
            switch row {
            case .annotation(let annotation): runs.add(annotation)
            case .turn(let turn): runs.add(turn)
            }
        }
        return runs.finish()
    }
}

fileprivate enum ScarecrowHeldTranscriptRow: Equatable {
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
