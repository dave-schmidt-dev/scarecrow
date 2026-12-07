import CoreFoundation
import Foundation

/// Explicit owner override for an agenda item's completion status.
public enum ScarecrowAgendaManualMark: String, Codable, Equatable, Sendable, CaseIterable {
    case done
    case open
}

/// Live coverage tracking mode reported by the runtime.
public enum ScarecrowAgendaCoverageMode: String, Codable, Equatable, Sendable, CaseIterable {
    case on
    case off
    case unavailable
}

/// Computed coverage state for one agenda item.
public enum ScarecrowAgendaItemState: String, Codable, Equatable, Sendable, CaseIterable {
    case notStarted = "not_started"
    case mentioned
    case discussed
}

/// One transcript citation supporting an agenda item's coverage.
public struct ScarecrowAgendaEvidence: Codable, Equatable, Sendable {
    public let entryID: String
    public let elapsed: Double

    enum CodingKeys: String, CodingKey {
        case entryID = "entry_id"
        case elapsed
    }

    public init(entryID: String, elapsed: Double) {
        self.entryID = entryID
        self.elapsed = elapsed
    }
}

/// Per-item live coverage metrics from an `agenda` event.
public struct ScarecrowAgendaItemCoverage: Equatable, Sendable {
    public static let empty = ScarecrowAgendaItemCoverage()

    public let state: ScarecrowAgendaItemState
    public let seconds: Double
    public let citedCount: Int
    public let evidence: [ScarecrowAgendaEvidence]

    public init(
        state: ScarecrowAgendaItemState = .notStarted,
        seconds: Double = 0,
        citedCount: Int = 0,
        evidence: [ScarecrowAgendaEvidence] = []
    ) {
        self.state = state
        self.seconds = seconds
        self.citedCount = citedCount
        self.evidence = evidence
    }
}

/// One ordered topic in a recording's live agenda.
public struct ScarecrowAgendaItem: Identifiable, Codable, Equatable, Sendable {
    public let id: String
    public var text: String
    public var priority: Bool
    public var manual: ScarecrowAgendaManualMark?

    public init(id: String, text: String, priority: Bool = false, manual: ScarecrowAgendaManualMark? = nil) {
        self.id = id
        self.text = text
        self.priority = priority
        self.manual = manual
    }

    /// Strict wire dictionary matching `scarecrow/agenda.py` `_ITEM_KEYS`.
    public var wireDictionary: [String: Any] {
        ["id": id, "text": text, "priority": priority, "manual": manual?.rawValue as Any? ?? NSNull()]
    }

    /// Decodes one agenda item dictionary, enforcing Python bounds and key allowlist.
    public static func decode(_ raw: [String: Any]) -> ScarecrowAgendaItem? {
        let allowedKeys: Set<String> = ["id", "text", "priority", "manual"]
        guard Set(raw.keys).isSubset(of: allowedKeys),
              let id = AgendaWireValidation.boundedText(raw["id"], maxCharacters: ScarecrowAgendaDocument.maxIDCharacters),
              let text = AgendaWireValidation.boundedText(raw["text"], maxCharacters: ScarecrowAgendaDocument.maxTextCharacters) else {
            return nil
        }
        let priority: Bool
        if let rawPriority = raw["priority"] {
            guard let parsed = AgendaWireValidation.strictBool(rawPriority) else { return nil }
            priority = parsed
        } else {
            priority = false
        }
        guard let manual = AgendaWireValidation.optionalManual(raw["manual"]) else { return nil }
        return ScarecrowAgendaItem(id: id, text: text, priority: priority, manual: manual)
    }
}

/// Canonical revisioned live agenda document for one recording.
public struct ScarecrowAgendaDocument: Equatable, Sendable {
    public static let schemaVersion = 1
    public static let maxItems = 40
    public static let maxIDCharacters = 64
    public static let maxTextCharacters = 200
    public static let maxAgendaBytes = 256 * 1024
    public static let defaultLeadSeconds: Double = 300
    public static let empty = ScarecrowAgendaDocument()

    public let schema: Int
    public let revision: Int
    public var items: [ScarecrowAgendaItem]
    public var plannedEnd: Double?

    public init(
        schema: Int = ScarecrowAgendaDocument.schemaVersion,
        revision: Int = 0,
        items: [ScarecrowAgendaItem] = [],
        plannedEnd: Double? = nil
    ) {
        self.schema = schema
        self.revision = revision
        self.items = items
        self.plannedEnd = plannedEnd
    }

    public var isEmpty: Bool { items.isEmpty && plannedEnd == nil }

    /// Strict wire dictionary for `agenda_set` and `agenda-staged.json`.
    public var wireDictionary: [String: Any] {
        ["schema": schema, "items": items.map(\.wireDictionary), "planned_end": plannedEnd as Any? ?? NSNull()]
    }

    /// Decodes and validates a document from raw JSON data, enforcing the 256 KiB cap.
    public static func decode(_ data: Data) -> ScarecrowAgendaDocument? {
        guard data.count <= maxAgendaBytes,
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return nil }
        return decode(object)
    }

    /// Decodes and validates a document dictionary, returning `nil` on any violation.
    public static func decode(_ payload: [String: Any]) -> ScarecrowAgendaDocument? {
        guard AgendaWireValidation.fitsByteBudget(payload, maxBytes: maxAgendaBytes) else { return nil }
        let allowedKeys: Set<String> = ["schema", "revision", "items", "planned_end"]
        guard Set(payload.keys).isSubset(of: allowedKeys) else { return nil }
        if let rawSchema = payload["schema"], AgendaWireValidation.strictNonNegativeInt(rawSchema) != schemaVersion {
            return nil
        }
        let revision: Int
        if let rawRevision = payload["revision"] {
            guard let parsed = AgendaWireValidation.strictNonNegativeInt(rawRevision) else { return nil }
            revision = parsed
        } else {
            revision = 0
        }
        guard let rawItems = payload["items"] as? [Any], rawItems.count <= maxItems else { return nil }
        var decodedItems: [ScarecrowAgendaItem] = []
        decodedItems.reserveCapacity(rawItems.count)
        var seenIDs = Set<String>()
        for entry in rawItems {
            guard let itemDict = entry as? [String: Any],
                  let item = ScarecrowAgendaItem.decode(itemDict),
                  seenIDs.insert(item.id).inserted else { return nil }
            decodedItems.append(item)
        }
        let plannedEnd: Double?
        if let rawEnd = payload["planned_end"], !(rawEnd is NSNull) {
            guard let parsed = AgendaWireValidation.nonNegativeFiniteDouble(rawEnd) else { return nil }
            plannedEnd = parsed
        } else {
            plannedEnd = nil
        }
        return ScarecrowAgendaDocument(schema: schemaVersion, revision: revision, items: decodedItems, plannedEnd: plannedEnd)
    }

    /// Priority item IDs that remain uncovered after applying manual marks.
    public func uncoveredPriorityIDs(itemCoverage: [String: ScarecrowAgendaItemCoverage]) -> [String] {
        items.compactMap { item in
            guard item.priority else { return nil }
            switch item.manual {
            case .done: return nil
            case .open: return item.id
            case nil: return itemCoverage[item.id]?.state == .discussed ? nil : item.id
            }
        }
    }
}

/// Wrap-up state carried in an `agenda` event.
public struct ScarecrowAgendaWrapUp: Equatable, Sendable {
    public static let empty = ScarecrowAgendaWrapUp()

    public let reasonsFired: [String]
    public let uncovered: [String]
    public let horizonLagSeconds: Double

    public init(reasonsFired: [String] = [], uncovered: [String] = [], horizonLagSeconds: Double = 0) {
        self.reasonsFired = reasonsFired
        self.uncovered = uncovered
        self.horizonLagSeconds = horizonLagSeconds
    }
}

/// Single-level undo payload for a removed agenda item.
public struct ScarecrowRemovedAgendaItem: Equatable, Sendable {
    public let item: ScarecrowAgendaItem
    public let index: Int

    public init(item: ScarecrowAgendaItem, index: Int) {
        self.item = item
        self.index = index
    }
}

/// Pure document mutation applied optimistically and serialized over `agenda_set`.
enum ScarecrowAgendaMutation: Equatable, Sendable {
    case add(ScarecrowAgendaItem)
    case edit(id: String, text: String)
    case remove(id: String)
    case insert(ScarecrowAgendaItem, at: Int)
    case move(id: String, toIndex: Int)
    case togglePriority(id: String)
    case setManual(id: String, manual: ScarecrowAgendaManualMark?)
    case setPlannedEnd(Double?)
    case clear

    func apply(to document: ScarecrowAgendaDocument) -> ScarecrowAgendaDocument {
        var items = document.items
        var plannedEnd = document.plannedEnd
        switch self {
        case .add(let item):
            if items.count < ScarecrowAgendaDocument.maxItems, !items.contains(where: { $0.id == item.id }) {
                items.append(item)
            }
        case .edit(let id, let text):
            if let index = items.firstIndex(where: { $0.id == id }) { items[index].text = text }
        case .remove(let id):
            items.removeAll { $0.id == id }
        case .insert(let item, let index):
            if items.count < ScarecrowAgendaDocument.maxItems, !items.contains(where: { $0.id == item.id }) {
                items.insert(item, at: min(max(0, index), items.count))
            }
        case .move(let id, let toIndex):
            if let fromIndex = items.firstIndex(where: { $0.id == id }) {
                let item = items.remove(at: fromIndex)
                items.insert(item, at: min(max(0, toIndex), items.count))
            }
        case .togglePriority(let id):
            if let index = items.firstIndex(where: { $0.id == id }) { items[index].priority.toggle() }
        case .setManual(let id, let manual):
            if let index = items.firstIndex(where: { $0.id == id }) { items[index].manual = manual }
        case .setPlannedEnd(let value):
            plannedEnd = value
        case .clear:
            items = []; plannedEnd = nil
        }
        return ScarecrowAgendaDocument(
            schema: ScarecrowAgendaDocument.schemaVersion, revision: document.revision,
            items: items, plannedEnd: plannedEnd
        )
    }
}

/// Decoded `agenda` event state for an active recording session.
public struct ScarecrowAgendaState: Equatable, Sendable {
    public static let schemaVersion = ScarecrowAgendaDocument.schemaVersion
    public static let maxItems = ScarecrowAgendaDocument.maxItems
    public static let maxIDCharacters = ScarecrowAgendaDocument.maxIDCharacters
    public static let maxTextCharacters = ScarecrowAgendaDocument.maxTextCharacters
    public static let maxEvidenceItems = 5
    public static let maxEntryIDCharacters = 256
    public static let maxReasons = 8
    public static let maxReasonCharacters = 64
    public static let maxAgendaBytes = ScarecrowAgendaDocument.maxAgendaBytes
    public static let defaultLeadSeconds = ScarecrowAgendaDocument.defaultLeadSeconds

    public let sessionID: String
    public let schema: Int
    public let revision: Int
    public var plannedEnd: Double?
    public var coverage: ScarecrowAgendaCoverageMode
    public var horizonElapsed: Double
    public var currentItemID: String?
    public var items: [ScarecrowAgendaItem]
    public var itemCoverage: [String: ScarecrowAgendaItemCoverage]
    public var wrapUp: ScarecrowAgendaWrapUp

    public init(
        sessionID: String,
        schema: Int = ScarecrowAgendaState.schemaVersion,
        revision: Int = 0,
        plannedEnd: Double? = nil,
        coverage: ScarecrowAgendaCoverageMode = .off,
        horizonElapsed: Double = 0,
        currentItemID: String? = nil,
        items: [ScarecrowAgendaItem] = [],
        itemCoverage: [String: ScarecrowAgendaItemCoverage] = [:],
        wrapUp: ScarecrowAgendaWrapUp = .empty
    ) {
        self.sessionID = sessionID; self.schema = schema; self.revision = revision
        self.plannedEnd = plannedEnd; self.coverage = coverage; self.horizonElapsed = horizonElapsed
        self.currentItemID = currentItemID; self.items = items
        self.itemCoverage = itemCoverage; self.wrapUp = wrapUp
    }

    /// Creates local pre-Start agenda state from a staged document.
    public init(staged document: ScarecrowAgendaDocument) {
        self.init(
            sessionID: "", schema: document.schema, revision: 0, plannedEnd: document.plannedEnd,
            coverage: .off, horizonElapsed: 0, currentItemID: nil, items: document.items, itemCoverage: [:],
            wrapUp: ScarecrowAgendaWrapUp(
                reasonsFired: [], uncovered: document.uncoveredPriorityIDs(itemCoverage: [:]), horizonLagSeconds: 0
            )
        )
    }

    public var document: ScarecrowAgendaDocument {
        ScarecrowAgendaDocument(schema: schema, revision: revision, items: items, plannedEnd: plannedEnd)
    }

    public func coverage(for itemID: String) -> ScarecrowAgendaItemCoverage { itemCoverage[itemID] ?? .empty }

    /// Retains the local item list and planned end while adopting coverage and wrap-up updates.
    public func updatingCoverageAndWrapUp(from incoming: ScarecrowAgendaState) -> ScarecrowAgendaState {
        ScarecrowAgendaState(
            sessionID: sessionID.isEmpty ? incoming.sessionID : sessionID,
            schema: schema, revision: max(revision, incoming.revision),
            plannedEnd: plannedEnd, coverage: incoming.coverage, horizonElapsed: incoming.horizonElapsed,
            currentItemID: incoming.currentItemID, items: items,
            itemCoverage: incoming.itemCoverage, wrapUp: incoming.wrapUp
        )
    }

    /// Decodes an `agenda` event from raw JSON data, returning `nil` on cap violations.
    public static func decode(_ data: Data) -> ScarecrowAgendaState? {
        guard data.count <= maxAgendaBytes,
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return nil }
        return decode(object)
    }

    /// Decodes an `agenda` event payload, enforcing all Python caps and returning `nil` on violation.
    public static func decode(_ payload: [String: Any]) -> ScarecrowAgendaState? {
        guard AgendaWireValidation.fitsByteBudget(payload, maxBytes: maxAgendaBytes) else { return nil }
        let allowedTopKeys: Set<String> = [
            "session_id", "schema", "revision", "planned_end", "coverage",
            "horizon_elapsed", "current_item_id", "items", "wrap_up",
        ]
        guard Set(payload.keys).isSubset(of: allowedTopKeys),
              let sessionID = AgendaWireValidation.boundedText(payload["session_id"], maxCharacters: 4096),
              AgendaWireValidation.strictNonNegativeInt(payload["schema"]) == schemaVersion,
              let revision = AgendaWireValidation.strictNonNegativeInt(payload["revision"]),
              let rawCoverage = payload["coverage"] as? String,
              let coverage = ScarecrowAgendaCoverageMode(rawValue: rawCoverage),
              let horizonElapsed = AgendaWireValidation.nonNegativeFiniteDouble(payload["horizon_elapsed"]),
              let rawItems = payload["items"] as? [Any], rawItems.count <= maxItems,
              let wrapUpDict = payload["wrap_up"] as? [String: Any],
              let wrapUp = decodeWrapUp(wrapUpDict) else { return nil }

        let plannedEnd: Double?
        if let rawEnd = payload["planned_end"], !(rawEnd is NSNull) {
            guard let parsed = AgendaWireValidation.nonNegativeFiniteDouble(rawEnd) else { return nil }
            plannedEnd = parsed
        } else {
            plannedEnd = nil
        }

        let currentItemID: String?
        if let rawCurrent = payload["current_item_id"], !(rawCurrent is NSNull) {
            guard let parsed = AgendaWireValidation.boundedText(rawCurrent, maxCharacters: maxIDCharacters) else { return nil }
            currentItemID = parsed
        } else {
            currentItemID = nil
        }

        var items: [ScarecrowAgendaItem] = []
        items.reserveCapacity(rawItems.count)
        var itemCoverage: [String: ScarecrowAgendaItemCoverage] = [:]
        itemCoverage.reserveCapacity(rawItems.count)
        var seenIDs = Set<String>()
        for entry in rawItems {
            guard let itemDict = entry as? [String: Any],
                  let (item, cov) = decodeEventItem(itemDict),
                  seenIDs.insert(item.id).inserted else { return nil }
            items.append(item)
            itemCoverage[item.id] = cov
        }
        return ScarecrowAgendaState(
            sessionID: sessionID, schema: schemaVersion, revision: revision, plannedEnd: plannedEnd,
            coverage: coverage, horizonElapsed: horizonElapsed, currentItemID: currentItemID,
            items: items, itemCoverage: itemCoverage, wrapUp: wrapUp
        )
    }

    private static func decodeEventItem(_ raw: [String: Any]) -> (ScarecrowAgendaItem, ScarecrowAgendaItemCoverage)? {
        let allowedKeys: Set<String> = ["id", "text", "priority", "manual", "state", "seconds", "cited_count", "evidence"]
        guard Set(raw.keys).isSubset(of: allowedKeys),
              let id = AgendaWireValidation.boundedText(raw["id"], maxCharacters: maxIDCharacters),
              let text = AgendaWireValidation.boundedText(raw["text"], maxCharacters: maxTextCharacters),
              let priority = AgendaWireValidation.strictBool(raw["priority"]),
              let manual = AgendaWireValidation.optionalManual(raw["manual"]),
              let rawState = raw["state"] as? String,
              let state = ScarecrowAgendaItemState(rawValue: rawState),
              let seconds = AgendaWireValidation.nonNegativeFiniteDouble(raw["seconds"]),
              let citedCount = AgendaWireValidation.strictNonNegativeInt(raw["cited_count"]),
              let rawEvidence = raw["evidence"] as? [Any], rawEvidence.count <= maxEvidenceItems else { return nil }

        var evidence: [ScarecrowAgendaEvidence] = []
        evidence.reserveCapacity(rawEvidence.count)
        let evidenceKeys: Set<String> = ["entry_id", "elapsed"]
        for row in rawEvidence {
            guard let rowDict = row as? [String: Any], Set(rowDict.keys) == evidenceKeys,
                  let entryID = AgendaWireValidation.boundedText(rowDict["entry_id"], maxCharacters: maxEntryIDCharacters),
                  let elapsed = AgendaWireValidation.nonNegativeFiniteDouble(rowDict["elapsed"]) else { return nil }
            evidence.append(ScarecrowAgendaEvidence(entryID: entryID, elapsed: elapsed))
        }
        let item = ScarecrowAgendaItem(id: id, text: text, priority: priority, manual: manual)
        let cov = ScarecrowAgendaItemCoverage(state: state, seconds: seconds, citedCount: citedCount, evidence: evidence)
        return (item, cov)
    }

    private static func decodeWrapUp(_ raw: [String: Any]) -> ScarecrowAgendaWrapUp? {
        let allowedKeys: Set<String> = ["reasons_fired", "uncovered", "horizon_lag_seconds"]
        guard Set(raw.keys) == allowedKeys,
              let rawReasons = raw["reasons_fired"] as? [Any], rawReasons.count <= maxReasons,
              let rawUncovered = raw["uncovered"] as? [Any], rawUncovered.count <= maxItems,
              let lag = AgendaWireValidation.nonNegativeFiniteDouble(raw["horizon_lag_seconds"]) else { return nil }

        var reasons: [String] = []
        reasons.reserveCapacity(rawReasons.count)
        for entry in rawReasons {
            guard let reason = AgendaWireValidation.boundedText(entry, maxCharacters: maxReasonCharacters) else { return nil }
            reasons.append(reason)
        }
        var uncovered: [String] = []
        uncovered.reserveCapacity(rawUncovered.count)
        for entry in rawUncovered {
            guard let itemID = AgendaWireValidation.boundedText(entry, maxCharacters: maxIDCharacters) else { return nil }
            uncovered.append(itemID)
        }
        return ScarecrowAgendaWrapUp(reasonsFired: reasons, uncovered: uncovered, horizonLagSeconds: lag)
    }
}

private enum AgendaWireValidation {
    static func strictBool(_ value: Any?) -> Bool? {
        guard let number = value as? NSNumber, CFGetTypeID(number) == CFBooleanGetTypeID() else { return nil }
        return number.boolValue
    }

    static func strictNonNegativeInt(_ value: Any?) -> Int? {
        guard let number = value as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID(),
              number.doubleValue.isFinite, number.doubleValue >= 0,
              number.doubleValue < 9_007_199_254_740_992,
              number.doubleValue.rounded(.down) == number.doubleValue else { return nil }
        return number.intValue
    }

    static func nonNegativeFiniteDouble(_ value: Any?) -> Double? {
        guard let number = value as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID(),
              number.doubleValue.isFinite, number.doubleValue >= 0 else { return nil }
        return number.doubleValue
    }

    static func boundedText(_ value: Any?, maxCharacters: Int) -> String? {
        guard let text = value as? String, !text.contains("\0"),
              !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
              text.unicodeScalars.count <= maxCharacters else { return nil }
        return text
    }

    static func optionalManual(_ value: Any?) -> ScarecrowAgendaManualMark?? {
        guard let value, !(value is NSNull) else { return .some(nil) }
        guard let raw = value as? String, let mark = ScarecrowAgendaManualMark(rawValue: raw) else { return nil }
        return .some(mark)
    }

    static func fitsByteBudget(_ payload: [String: Any], maxBytes: Int) -> Bool {
        guard JSONSerialization.isValidJSONObject(payload),
              let encoded = try? JSONSerialization.data(withJSONObject: payload) else { return false }
        return encoded.count <= maxBytes
    }
}
