import Foundation
import CryptoKit

/// Additive metadata for one part of a complete live summary snapshot.
public struct ScarecrowLiveSummaryChunk: Equatable, Sendable {
    public let snapshotID: String
    public let index: Int
    public let count: Int
    public let schema: Int
    public let encodedBytes: Int
    public let fingerprint: String

    static func decode(_ payload: [String: Any]) -> Self? {
        guard let chunk = payload["summary_chunk"] as? [String: Any],
              let identity = chunk["snapshot_id"] as? String,
              !identity.isEmpty, identity.utf8.count <= 128,
              let index = integer(chunk["index"]), let count = integer(chunk["count"]),
              count > 0, count <= ScarecrowLiveSummaryAssembly.maximumParts,
              index >= 0, index < count,
              let schema = integer(payload["schema"]), [1, 2].contains(schema),
              let sections = payload["sections"] as? [String: Any],
              let encoded = try? JSONSerialization.data(withJSONObject: payload, options: [.sortedKeys, .withoutEscapingSlashes]),
              encoded.count <= 256 * 1024 else { return nil }
        let keys = ["key_points", "decisions", "action_items", "open_questions"]
        guard Set(sections.keys).isSubset(of: Set(keys + ["overview"])) else { return nil }
        if let activity = payload["activity"], !(activity is NSNull),
           ScarecrowLiveSummaryActivity.decode(activity) == nil { return nil }
        guard keys.allSatisfy({ key in
            guard let values = sections[key] as? [Any] else { return false }
            return values.allSatisfy { value in
                if value is String { return true }
                guard let item = value as? [String: Any], item["text"] is String else { return false }
                if let stamp = item["t"] {
                    guard let n = stamp as? NSNumber, CFGetTypeID(n) != CFBooleanGetTypeID(),
                          n.doubleValue.isFinite, n.doubleValue >= 0 else { return false }
                }
                return true
            }
        }) else { return nil }
        if index == 0 {
            guard sections["overview"] is String, payload["status"] is String else { return nil }
        } else if sections["overview"] != nil || payload["status"] != nil
                    || payload["warnings"] != nil || payload["annotation_status"] != nil
                    || payload["summary_gaps"] != nil {
            return nil
        }
        return Self(snapshotID: identity, index: index, count: count, schema: schema, encodedBytes: encoded.count,
                    fingerprint: SHA256.hash(data: encoded).map { String(format: "%02x", $0) }.joined())
    }

    private static func integer(_ value: Any?) -> Int? {
        guard let number = value as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID(),
              number.doubleValue.isFinite, number.doubleValue >= 0,
              number.doubleValue < Double(Int.max), number.doubleValue.rounded(.down) == number.doubleValue else { return nil }
        return number.intValue
    }
}

/// One finite assembly; partial content never becomes the visible summary.
struct ScarecrowLiveSummaryAssembly {
    static let maximumParts = 128
    static let maximumBytes = 32 * 1024 * 1024
    static let maximumAge: TimeInterval = 30

    enum Result: Equatable {
        case waiting, ignored, recovery
        case complete(ScarecrowLiveSummary)
    }

    private(set) var snapshotID: String?
    private(set) var startedAt: Date?
    private var parts: [Int: ScarecrowLiveSummary] = [:]
    private var totalBytes = 0
    private var superseded: [String] = []
    private var completed: [String: [Int: String]] = [:]
    private var completedOrder: [String] = []
    var hasPending: Bool { snapshotID != nil }
    var pendingRevision: Int? { parts[0]?.revision }

    mutating func reset() {
        snapshotID = nil
        startedAt = nil
        parts.removeAll()
        totalBytes = 0
    }

    mutating func expire(at now: Date) -> Bool {
        guard let startedAt, now.timeIntervalSince(startedAt) >= Self.maximumAge else { return false }
        reset()
        return true
    }

    mutating func accept(_ summary: ScarecrowLiveSummary, at now: Date = Date()) -> Result {
        guard let chunk = summary.chunk else { return .ignored }
        guard chunk.count > 0, chunk.count <= Self.maximumParts,
              chunk.index >= 0, chunk.index < chunk.count,
              chunk.encodedBytes > 0, chunk.encodedBytes <= 256 * 1024 else { reset(); return .recovery }
        if let received = completed[chunk.snapshotID] {
            if received[chunk.index] == chunk.fingerprint { return .ignored }
            reset()
            return .recovery
        }
        if let first = parts[0], summary.sessionID == first.sessionID,
           summary.revision < first.revision { return .ignored }
        if superseded.contains(chunk.snapshotID) { return .ignored }
        if expire(at: now) { return .recovery }
        if snapshotID != chunk.snapshotID {
            // Part zero starts a newer identity. A missing first part is a gap.
            guard chunk.index == 0 else { return .recovery }
            if let previous = snapshotID {
                superseded.append(previous)
                superseded = Array(superseded.suffix(8))
            }
            reset()
            snapshotID = chunk.snapshotID
            startedAt = now
        }
        guard let first = parts[0] ?? (chunk.index == 0 ? summary : nil),
              let firstChunk = first.chunk,
              summary.sessionID == first.sessionID, summary.revision == first.revision,
              summary.updatedAt == first.updatedAt, summary.activity == first.activity,
              chunk.count == firstChunk.count, chunk.schema == firstChunk.schema else {
            reset()
            return .recovery
        }
        if let existing = parts[chunk.index] {
            if existing == summary { return .waiting }
            reset()
            return .recovery
        }
        totalBytes += chunk.encodedBytes
        guard totalBytes <= Self.maximumBytes else {
            reset()
            return .recovery
        }
        parts[chunk.index] = summary
        guard parts.count == chunk.count else { return .waiting }
        let ordered = (0..<chunk.count).compactMap { parts[$0] }
        guard ordered.count == chunk.count else { reset(); return .recovery }
        let complete = ScarecrowLiveSummary(
            sessionID: first.sessionID, revision: first.revision, updatedAt: first.updatedAt,
            status: first.status, overview: first.overview,
            keyPoints: ordered.flatMap(\.keyPoints), decisions: ordered.flatMap(\.decisions),
            actionItems: ordered.flatMap(\.actionItems), openQuestions: ordered.flatMap(\.openQuestions),
            activity: first.activity, warnings: first.warnings,
            annotationRefreshPending: first.annotationRefreshPending,
            annotationRefreshFailed: first.annotationRefreshFailed)
        completed[chunk.snapshotID] = parts.mapValues { $0.chunk?.fingerprint ?? "" }
        completedOrder.append(chunk.snapshotID)
        if completedOrder.count > 8 { completed.removeValue(forKey: completedOrder.removeFirst()) }
        reset()
        return .complete(complete)
    }
}

/// Recent key points and independently expandable older history.
struct ScarecrowSummaryHistory {
    var isExpanded = false
    var isFollowing = true

    mutating func toggle() {
        isExpanded.toggle()
        if isExpanded { isFollowing = false }
    }

    mutating func jumpToLatest() {
        isExpanded = false
        isFollowing = true
    }
}
