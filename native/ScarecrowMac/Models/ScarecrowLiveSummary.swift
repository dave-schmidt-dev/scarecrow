import Foundation

/// One live summary list item and the elapsed recording time it came from.
public struct ScarecrowLiveSummaryItem: Equatable, Sendable {
    public let text: String
    public let id: String?
    /// Elapsed recording seconds; nil for items from a schema 1 sidecar.
    public let t: Double?
    /// Explicit structured speaker attribution; nil for legacy or invalid metadata.
    public let attribution: ScarecrowLiveSummaryAttribution?

    public init(_ text: String, t: Double? = nil, id: String? = nil,
                attribution: ScarecrowLiveSummaryAttribution? = nil) {
        self.id = id
        self.text = text
        self.t = t
        self.attribution = attribution
    }
}

/// Latest `live_summary` revision the runtime has emitted for a session.
public struct ScarecrowLiveSummary: Equatable, Sendable {
    /// A section shows a time label again only after this many seconds.
    public static let labelSpacingSeconds: Double = 120

    public let activityOnly: Bool
    public let activity: ScarecrowLiveSummaryActivity?
    public let warnings: [String]
    public let annotationRefreshPending: Bool
    public let annotationRefreshFailed: Bool
    public let chunk: ScarecrowLiveSummaryChunk?
    public let transportError: String?
    public var hasContent: Bool {
        !overview.isEmpty || !keyPoints.isEmpty || !decisions.isEmpty || !actionItems.isEmpty || !openQuestions.isEmpty
    }

    public let sessionID: String
    public let revision: Int
    public let updatedAt: Date
    public let status: String
    public let overview: String
    public let keyPoints: [ScarecrowLiveSummaryItem]
    public let decisions: [ScarecrowLiveSummaryItem]
    public let actionItems: [ScarecrowLiveSummaryItem]
    public let openQuestions: [ScarecrowLiveSummaryItem]

    public init(
        sessionID: String,
        revision: Int,
        updatedAt: Date,
        status: String = "ok",
        overview: String = "",
        keyPoints: [ScarecrowLiveSummaryItem] = [],
        decisions: [ScarecrowLiveSummaryItem] = [],
        actionItems: [ScarecrowLiveSummaryItem] = [],
        openQuestions: [ScarecrowLiveSummaryItem] = [],
        activity: ScarecrowLiveSummaryActivity? = nil,
        warnings: [String] = [], annotationRefreshPending: Bool = false,
        annotationRefreshFailed: Bool = false, chunk: ScarecrowLiveSummaryChunk? = nil,
        transportError: String? = nil, activityOnly: Bool = false
    ) {
        self.activityOnly = activityOnly
        self.activity = activity
        self.warnings = warnings
        self.annotationRefreshPending = annotationRefreshPending
        self.annotationRefreshFailed = annotationRefreshFailed
        self.chunk = chunk
        self.transportError = transportError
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
    /// rather than failing the whole summary. Items are `{text, t}` objects
    /// (schema 2) or plain strings (schema 1).
    public static func decode(_ payload: [String: Any]) throws -> ScarecrowLiveSummary {
        guard let sessionID = payload["session_id"] as? String, !sessionID.isEmpty,
              let revisionNumber = payload["revision"] as? NSNumber,
              CFGetTypeID(revisionNumber) != CFBooleanGetTypeID(),
              revisionNumber.doubleValue.isFinite, revisionNumber.doubleValue >= 0,
              revisionNumber.doubleValue < Double(Int.max),
              revisionNumber.doubleValue.rounded(.down) == revisionNumber.doubleValue,
              let updatedNumber = payload["updated_at"] as? NSNumber,
              CFGetTypeID(updatedNumber) != CFBooleanGetTypeID(),
              updatedNumber.doubleValue.isFinite, updatedNumber.doubleValue >= 0 else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        let activityOnly = payload["activity_only"] as? Bool ?? false
        if let marker = payload["activity_only"] {
            guard let number = marker as? NSNumber, CFGetTypeID(number) == CFBooleanGetTypeID() else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
        }
        if activityOnly {
            let allowed = Set(["session_id", "schema", "revision", "updated_at", "activity_only", "status", "activity", "warnings", "annotation_status"])
            guard Set(payload.keys).isSubset(of: allowed),
                  let status = payload["status"] as? String, !status.isEmpty, status.utf8.count <= 64,
                  let warnings = payload["warnings"] as? [String], warnings.count <= 8,
                  warnings.allSatisfy({ $0.utf8.count <= 64 }),
                  let notes = payload["annotation_status"] as? [[String: Any]], notes.count <= 3,
                  notes.allSatisfy({ item in
                      Set(item.keys) == Set(["status"]) && ["pending", "running", "failed"].contains(item["status"] as? String ?? "")
                  }), payload.keys.contains("activity"),
                  payload["activity"] is NSNull || ScarecrowLiveSummaryActivity.decode(payload["activity"]) != nil,
                  let bytes = try? JSONSerialization.data(withJSONObject: payload), bytes.count <= 8192 else {
                throw ScarecrowBridgeClientError.invalidFrame
            }
        }
        let revision = revisionNumber.intValue
        let updatedAt = min(updatedNumber.doubleValue, 253402300799)
        let sections = payload["sections"] as? [String: Any] ?? [:]
        let chunk = ScarecrowLiveSummaryChunk.decode(payload)
        let error = (payload["summary_transport_error"] as? [String: Any])?["code"] as? String
            ?? (payload["summary_chunk"] != nil && chunk == nil ? "invalid_chunk" : nil)
        let noteStatuses = (payload["annotation_status"] as? [[String: Any]] ?? []).compactMap { $0["status"] as? String }
        let knownWarnings = ["attribution_may_lag", "summary_gap", "annotations_unavailable",
                             "invalid_output", "transcript_projection_unavailable", "summary_transport_unavailable",
                             "summary_validation_rejected", "summary_child_unstable",
                             "context_rebase_unavailable", "summary_unavailable", "annotations_stopped"]
        let warnings = Set(payload["warnings"] as? [String] ?? []).intersection(knownWarnings).sorted()
        return ScarecrowLiveSummary(
            sessionID: sessionID,
            revision: revision,
            updatedAt: Date(timeIntervalSince1970: updatedAt),
            status: payload["status"] as? String ?? "ok",
            overview: sections["overview"] as? String ?? "",
            keyPoints: items(sections["key_points"]),
            decisions: items(sections["decisions"]),
            actionItems: items(sections["action_items"]),
            openQuestions: items(sections["open_questions"]),
            activity: ScarecrowLiveSummaryActivity.decode(payload["activity"]), warnings: warnings,
            annotationRefreshPending: noteStatuses.contains("pending") || noteStatuses.contains("running"),
            annotationRefreshFailed: noteStatuses.contains("failed"), chunk: chunk, transportError: error, activityOnly: activityOnly)
    }

    /// Preserve content while a same-revision activity update or transport failure arrives.
    func retainingContent(from newer: Self, warning: String? = nil) -> Self {
        let lacksMetadata = warning != nil || newer.transportError != nil || (newer.chunk?.index ?? 0) > 0
        return Self(sessionID: sessionID, revision: revision, updatedAt: updatedAt,
             status: lacksMetadata ? status : newer.status, overview: overview, keyPoints: keyPoints,
             decisions: decisions, actionItems: actionItems, openQuestions: openQuestions,
             activity: warning != nil || newer.transportError != nil ? nil : newer.activity,
             warnings: Array(Set(warnings + newer.warnings + (warning.map { [$0] } ?? []))).sorted(),
             annotationRefreshPending: lacksMetadata ? annotationRefreshPending : newer.annotationRefreshPending,
             annotationRefreshFailed: lacksMetadata ? annotationRefreshFailed : newer.annotationRefreshFailed)
    }

    /// Six latest stamped points; ties keep original order and legacy items use arrival order.
    public var recentKeyPoints: [ScarecrowLiveSummaryItem] {
        let selected = recentKeyPointIndexes
        return keyPoints.enumerated().filter { selected.contains($0.offset) }.map(\.element)
    }

    public var olderKeyPoints: [ScarecrowLiveSummaryItem] {
        let selected = recentKeyPointIndexes
        return keyPoints.enumerated().filter { !selected.contains($0.offset) }.map(\.element)
    }

    private var recentKeyPointIndexes: Set<Int> {
        Set(keyPoints.indices.sorted { lhs, rhs in
            let left = keyPoints[lhs].t ?? Double(lhs)
            let right = keyPoints[rhs].t ?? Double(rhs)
            return left == right ? lhs < rhs : left < right
        }.suffix(6))
    }

    private static func items(_ value: Any?) -> [ScarecrowLiveSummaryItem] {
        (value as? [Any])?.compactMap { element in
            if let text = element as? String { return ScarecrowLiveSummaryItem(text) }
            guard let object = element as? [String: Any],
                  let text = object["text"] as? String else { return nil }
            // NSNumber also bridges JSON booleans; only a real number is a time.
            let number = object["t"] as? NSNumber
            let isBool = number.map { CFGetTypeID($0) == CFBooleanGetTypeID() } ?? true
            let t = isBool ? nil : number?.doubleValue
            return ScarecrowLiveSummaryItem(text, t: t.flatMap { $0.isFinite && $0 >= 0 ? $0 : nil },
                                           id: object["id"] as? String,
                                           attribution: ScarecrowLiveSummaryAttribution.decode(
                                               object["attribution"], fullText: text))
        } ?? []
    }

    /// Payload IDs survive edits; legacy items use content/time plus duplicate occurrence.
    public static func itemIdentities(_ items: [ScarecrowLiveSummaryItem]) -> [String] {
        var occurrences: [String: Int] = [:]
        return items.map { item in
            let base = item.id.map { "id:\($0)" }
                ?? "legacy:\(item.text.utf8.count):\(item.text):\(item.t.map { String($0) } ?? "none")"
            let occurrence = occurrences[base, default: 0]
            occurrences[base] = occurrence + 1
            return "\(base)#\(occurrence)"
        }
    }

    /// Indexes that show a time label: the first stamped item, then any item at
    /// least `labelSpacingSeconds` after the last shown label. Unstamped items
    /// never show one.
    public static func labelIndexes(_ items: [ScarecrowLiveSummaryItem]) -> Set<Int> {
        var shown = Set<Int>()
        var lastShown: Double?
        for (index, item) in items.enumerated() {
            guard let t = item.t else { continue }
            if let last = lastShown, t - last < labelSpacingSeconds { continue }
            shown.insert(index)
            lastShown = t
        }
        return shown
    }

    /// Shared elapsed recording time as `MM:SS`, or `H:MM:SS` past an hour.
    public static func formatElapsed(_ seconds: Double) -> String {
        ScarecrowTranscriptBucket.elapsedLabel(seconds)
    }

    /// Elapsed time for VoiceOver, such as "1 hour 2 minutes 5 seconds", so a
    /// label like 2:05 is not read as a time of day.
    public static func spokenElapsed(_ seconds: Double) -> String {
        let total = seconds.isFinite ? max(0, Int(min(seconds, 359_999))) : 0
        let parts = [(total / 3600, "hour"), ((total % 3600) / 60, "minute"), (total % 60, "second")]
            .filter { $0.0 > 0 }
            .map { "\($0.0) \($0.1)\($0.0 == 1 ? "" : "s")" }
        return parts.isEmpty ? "0 seconds" : parts.joined(separator: " ")
    }
}

/// One transition snapshot; the UI clock advances active time without bridge polling.
public struct ScarecrowLiveSummaryActivity: Equatable, Sendable {
    public let phase: String
    public let reason: String
    public let elapsedSeconds: Double
    public let sampledAt: Date

    public static func decode(_ value: Any?) -> Self? {
        guard let data = value as? [String: Any],
              let phase = data["phase"] as? String,
              ["preparing", "inference", "yielding"].contains(phase),
              let reason = data["reason"] as? String,
              ["new_conversation", "speaker_changes", "updated_notes_tasks", "transcript_punctuation"].contains(reason),
              let elapsed = number(data["elapsed_seconds"]),
              let sampled = number(data["sampled_at"]) else { return nil }
        return Self(phase: phase, reason: reason, elapsedSeconds: min(elapsed, 359999),
                    sampledAt: Date(timeIntervalSince1970: min(sampled, 253402300799)))
    }

    private static func number(_ value: Any?) -> Double? {
        guard let n = value as? NSNumber, CFGetTypeID(n) != CFBooleanGetTypeID(),
              n.doubleValue.isFinite, n.doubleValue >= 0 else { return nil }
        return n.doubleValue
    }

    public func elapsed(at now: Date) -> Double {
        let delta = phase == "yielding" ? 0 : max(0, now.timeIntervalSince(sampledAt))
        return min(359999, elapsedSeconds + (delta.isFinite ? delta : 0))
    }

    public var reasonText: String {
        switch reason {
        case "transcript_punctuation": return "transcript punctuation"
        case "speaker_changes": return "speaker changes"
        case "updated_notes_tasks": return "updated notes/tasks"
        default: return "new conversation"
        }
    }

    public var phaseText: String {
        switch phase {
        case "preparing": return "Preparing"
        case "yielding": return "Yielding to transcription/speaker detection"
        default: return "Generating"
        }
    }
}
