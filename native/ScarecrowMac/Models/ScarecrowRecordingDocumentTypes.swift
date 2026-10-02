import Foundation
import CoreFoundation

func recordingWireInteger(_ value: Any?) -> Int? {
    guard let number = value as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID() else { return nil }
    return Int(exactly: number.doubleValue)
}

func recordingWireBoolean(_ value: Any?) -> Bool? {
    guard let number = value as? NSNumber, CFGetTypeID(number) == CFBooleanGetTypeID() else { return nil }
    return number.boolValue
}

public struct ScarecrowRecordingDocumentResponse: Equatable, Sendable {
    public let requestID: String
    public let command: String
    public let ok: Bool
    public let state: String
    public let payloadData: Data
    public let errorCode: String?
    public let error: String?

    public init(
        requestID: String,
        command: String,
        ok: Bool,
        state: String,
        payloadData: Data = Data(),
        errorCode: String? = nil,
        error: String? = nil
    ) {
        self.requestID = requestID
        self.command = command
        self.ok = ok
        self.state = state
        self.payloadData = payloadData
        self.errorCode = errorCode
        self.error = error
    }

    public init(
        requestID: String,
        command: String,
        ok: Bool,
        state: String,
        payload: [String: Any],
        errorCode: String? = nil,
        error: String? = nil
    ) {
        self.requestID = requestID
        self.command = command
        self.ok = ok
        self.state = state
        self.payloadData = (try? JSONSerialization.data(withJSONObject: payload)) ?? Data()
        self.errorCode = errorCode
        self.error = error
    }

    public var payloadDictionary: [String: Any] {
        guard !payloadData.isEmpty,
              let obj = try? JSONSerialization.jsonObject(with: payloadData) as? [String: Any] else {
            return [:]
        }
        return obj
    }

    public static func == (lhs: ScarecrowRecordingDocumentResponse, rhs: ScarecrowRecordingDocumentResponse) -> Bool {
        lhs.requestID == rhs.requestID
            && lhs.command == rhs.command
            && lhs.ok == rhs.ok
            && lhs.state == rhs.state
            && lhs.payloadData == rhs.payloadData
            && lhs.errorCode == rhs.errorCode
            && lhs.error == rhs.error
    }
}

public struct ScarecrowRecordingEntry: Identifiable, Equatable, Sendable {
    public let id: String
    public let lineIndex: Int
    public let sourceDigest: String
    public let entryType: String
    public let source: String
    public let elapsed: Double
    public let timestamp: String
    public let text: String
    public let originalText: String
    public let isModified: Bool
    public let isDeleted: Bool
    public let speaker: String?
    public let annotationID: String?
    public let tag: String?
    public let isSidecarAddition: Bool

    // Compatibility accessors
    public var entryID: String { id }
    public var lineNumber: Int { lineIndex }
    public var entryDigest: String { sourceDigest }
    public var isCorrected: Bool { isModified }

    public init(
        id: String,
        lineIndex: Int,
        sourceDigest: String,
        entryType: String,
        source: String,
        elapsed: Double,
        timestamp: String,
        text: String,
        originalText: String,
        isModified: Bool = false,
        isDeleted: Bool = false,
        speaker: String? = nil,
        annotationID: String? = nil,
        tag: String? = nil,
        isSidecarAddition: Bool = false
    ) {
        self.id = id
        self.lineIndex = lineIndex
        self.sourceDigest = sourceDigest
        self.entryType = entryType
        self.source = source
        self.elapsed = elapsed
        self.timestamp = timestamp
        self.text = text
        self.originalText = originalText
        self.isModified = isModified
        self.isDeleted = isDeleted
        self.speaker = speaker
        self.annotationID = annotationID
        self.tag = tag
        self.isSidecarAddition = isSidecarAddition
    }

    public static func fromDictionary(_ dict: [String: Any]) -> ScarecrowRecordingEntry? {
        guard let id = dict["entry_id"] as? String ?? dict["id"] as? String, !id.isEmpty,
              let text = dict["text"] as? String,
              recordingWireInteger(dict["line_index"] ?? dict["line_number"]) != nil,
              dict["source_digest"] is String || dict["entry_digest"] is String else {
            return nil
        }
        let lineIndex = (dict["line_index"] as? NSNumber)?.intValue
            ?? (dict["line_number"] as? NSNumber)?.intValue
            ?? 0
        let digest = dict["source_digest"] as? String
            ?? dict["entry_digest"] as? String
            ?? ""
        return ScarecrowRecordingEntry(
            id: id,
            lineIndex: lineIndex,
            sourceDigest: digest,
            entryType: dict["entry_type"] as? String ?? "transcript",
            source: dict["source"] as? String ?? "mic",
            elapsed: (dict["elapsed"] as? NSNumber)?.doubleValue ?? 0.0,
            timestamp: dict["timestamp"] as? String ?? "",
            text: text,
            originalText: dict["original_text"] as? String ?? (dict["text"] as? String ?? ""),
            isModified: dict["is_modified"] as? Bool ?? dict["is_corrected"] as? Bool ?? false,
            isDeleted: dict["is_deleted"] as? Bool ?? false,
            speaker: dict["speaker"] as? String,
            annotationID: dict["annotation_id"] as? String,
            tag: dict["tag"] as? String,
            isSidecarAddition: dict["is_sidecar_addition"] as? Bool ?? false
        )
    }
}

public struct ScarecrowRecordingHistoryEntry: Equatable, Sendable {
    public let revision: Int
    public let timestamp: Date
    public let mutationID: String
    public let action: String
    public let revertedRevision: Int?

    public init(
        revision: Int,
        timestamp: Date,
        mutationID: String,
        action: String,
        revertedRevision: Int? = nil
    ) {
        self.revision = revision
        self.timestamp = timestamp
        self.mutationID = mutationID
        self.action = action
        self.revertedRevision = revertedRevision
    }

    public static func fromDictionary(_ dict: [String: Any]) -> ScarecrowRecordingHistoryEntry? {
        guard let rev = recordingWireInteger(dict["revision"]), rev > 0,
              let mutationID = dict["mutation_id"] as? String, !mutationID.isEmpty,
              let time = dict["timestamp"] as? NSNumber, time.doubleValue.isFinite, CFGetTypeID(time) != CFBooleanGetTypeID(),
              dict["action"] is String else {
            return nil
        }
        let ts = (dict["timestamp"] as? NSNumber)?.doubleValue ?? 0.0
        let reverted = (dict["reverted_revision"] as? NSNumber)?.intValue
        return ScarecrowRecordingHistoryEntry(
            revision: rev,
            timestamp: Date(timeIntervalSince1970: ts),
            mutationID: mutationID,
            action: dict["action"] as? String ?? "edit",
            revertedRevision: reverted
        )
    }
}

public struct ScarecrowRecordingDocument: Equatable, Sendable {
    public let sessionID: String
    public let sourceSHA256: String
    public let revision: Int
    public let entries: [ScarecrowRecordingEntry]
    public let history: [ScarecrowRecordingHistoryEntry]
    public let receipts: [ScarecrowRecordingMutationReceipt]
    public let retainedCorrectionsData: Data
    public let hasConflict: Bool
    public let conflictReason: String?
    public let summaryText: String?
    public let isReadOnly: Bool
    public let nextCursor: Int?
    public let hasMore: Bool

    public var correctedText: String {
        guard !hasConflict else { return "" }
        return entries
            .filter { !$0.isDeleted && !$0.text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }
            .map(\.text)
            .joined(separator: "\n")
    }

    public init(
        sessionID: String,
        sourceSHA256: String,
        revision: Int,
        entries: [ScarecrowRecordingEntry],
        history: [ScarecrowRecordingHistoryEntry] = [],
        receipts: [ScarecrowRecordingMutationReceipt] = [],
        retainedCorrectionsData: Data = Data(),
        hasConflict: Bool = false,
        conflictReason: String? = nil,
        summaryText: String? = nil,
        isReadOnly: Bool = false,
        nextCursor: Int? = nil,
        hasMore: Bool = false
    ) {
        self.sessionID = sessionID
        self.sourceSHA256 = sourceSHA256
        self.revision = revision
        self.entries = entries
        self.history = history
        self.receipts = receipts
        self.retainedCorrectionsData = retainedCorrectionsData
        self.hasConflict = hasConflict
        self.conflictReason = conflictReason
        self.summaryText = summaryText
        self.isReadOnly = isReadOnly
        self.nextCursor = nextCursor
        self.hasMore = hasMore
    }

    public static func fromPayload(_ payload: [String: Any]) -> ScarecrowRecordingDocument? {
        guard let sessionID = payload["session_id"] as? String, !sessionID.isEmpty,
              let sourceSHA256 = payload["source_sha256"] as? String, !sourceSHA256.isEmpty,
              let revision = recordingWireInteger(payload["revision"]), revision >= 0,
              let hasConflict = recordingWireBoolean(payload["has_conflict"]),
              let isReadOnly = recordingWireBoolean(payload["is_read_only"]),
              let hasMore = recordingWireBoolean(payload["has_more"]),
              let rawEntries = payload["entries"] as? [[String: Any]],
              let rawHistory = payload["history"] as? [[String: Any]],
              let rawReceipts = payload["receipts"] as? [[String: Any]],
              let rawRetained = payload["retained_corrections"] as? [[String: Any]],
              payload["summary_chunks"] is [String],
              recordingWireBoolean(payload["summary_available"]) != nil else { return nil }
        if hasMore && recordingWireInteger(payload["next_cursor"]) == nil { return nil }
        if !hasMore, let next = payload["next_cursor"], !(next is NSNull) { return nil }
        let entries = rawEntries.compactMap(ScarecrowRecordingEntry.fromDictionary)
        let history = rawHistory.compactMap(ScarecrowRecordingHistoryEntry.fromDictionary)
        let receipts = rawReceipts.compactMap(ScarecrowRecordingMutationReceipt.fromPayload)
        guard entries.count == rawEntries.count, history.count == rawHistory.count,
              receipts.count == rawReceipts.count else { return nil }
        let retained = (try? JSONSerialization.data(withJSONObject: rawRetained)) ?? Data()
        let nextCursor = recordingWireInteger(payload["next_cursor"])
        return ScarecrowRecordingDocument(
            sessionID: sessionID,
            sourceSHA256: sourceSHA256,
            revision: revision,
            entries: entries,
            history: history,
            receipts: receipts,
            retainedCorrectionsData: retained,
            hasConflict: hasConflict,
            conflictReason: payload["conflict_reason"] as? String,
            summaryText: payload["summary_text"] as? String ?? (payload["summary_available"] as? Bool == true ? "" : nil),
            isReadOnly: isReadOnly,
            nextCursor: nextCursor,
            hasMore: hasMore
        )
    }
}

public struct ScarecrowRecordingEntryEdit: Equatable, Sendable {
    public let entryID: String
    public let expectedDigest: String?
    public let text: String
    public let isDeleted: Bool
    public let tag: String?
    public let entryType: String?
    public let elapsed: Double?
    public let timestamp: String?
    public let source: String?
    public let speaker: String?

    public init(
        entryID: String,
        expectedDigest: String? = nil,
        text: String = "",
        isDeleted: Bool = false,
        tag: String? = nil,
        entryType: String? = nil,
        elapsed: Double? = nil,
        timestamp: String? = nil,
        source: String? = nil,
        speaker: String? = nil
    ) {
        self.entryID = entryID
        self.expectedDigest = expectedDigest
        self.text = text
        self.isDeleted = isDeleted
        self.tag = tag
        self.entryType = entryType
        self.elapsed = elapsed
        self.timestamp = timestamp
        self.source = source
        self.speaker = speaker
    }

    public var toDictionary: [String: Any] {
        var dict: [String: Any] = [
            "entry_id": entryID,
            "text": text,
            "is_deleted": isDeleted,
        ]
        if let expectedDigest { dict["expected_digest"] = expectedDigest }
        if let tag { dict["tag"] = tag }
        if let entryType { dict["entry_type"] = entryType }
        if let elapsed { dict["elapsed"] = elapsed }
        if let timestamp { dict["timestamp"] = timestamp }
        if let source { dict["source"] = source }
        if let speaker { dict["speaker"] = speaker }
        return dict
    }
}

public struct ScarecrowRecordingMutationReceipt: Equatable, Sendable {
    public let sessionID: String?
    public let mutationID: String
    public let revision: Int
    public let sourceSHA256: String
    public let timestamp: Date
    public let action: String
    public let ok: Bool
    public let error: String?

    public init(
        mutationID: String,
        revision: Int,
        sourceSHA256: String,
        timestamp: Date,
        action: String = "edit",
        sessionID: String? = nil,
        ok: Bool = true,
        error: String? = nil
    ) {
        self.sessionID = sessionID
        self.mutationID = mutationID
        self.revision = revision
        self.sourceSHA256 = sourceSHA256
        self.timestamp = timestamp
        self.action = action
        self.ok = ok
        self.error = error
    }

    public static func fromPayload(_ payload: [String: Any]) -> ScarecrowRecordingMutationReceipt? {
        guard let mutationID = payload["mutation_id"] as? String, !mutationID.isEmpty,
              let revision = recordingWireInteger(payload["revision"]), revision > 0,
              payload["session_id"] is String, payload["source_sha256"] is String,
              recordingWireBoolean(payload["ok"]) != nil,
              let timestamp = payload["timestamp"] as? NSNumber, timestamp.doubleValue.isFinite, CFGetTypeID(timestamp) != CFBooleanGetTypeID() else {
            return nil
        }
        let sourceSHA256 = payload["source_sha256"] as? String ?? ""
        let ts = (payload["timestamp"] as? NSNumber)?.doubleValue ?? 0.0
        return ScarecrowRecordingMutationReceipt(
            mutationID: mutationID,
            revision: revision,
            sourceSHA256: sourceSHA256,
            timestamp: Date(timeIntervalSince1970: ts),
            action: payload["action"] as? String ?? "edit",
            sessionID: payload["session_id"] as? String,
            ok: payload["ok"] as? Bool ?? true,
            error: payload["error"] as? String
        )
    }
}

public struct ScarecrowRecordingSearchResult: Identifiable, Equatable, Sendable {
    public var id: String { address }
    public let address: String
    public let snippet: String
    public let matchCount: Int
    public let revision: Int

    public var sessionID: String { address }

    public init(address: String, snippet: String, matchCount: Int, revision: Int) {
        self.address = address
        self.snippet = snippet
        self.matchCount = matchCount
        self.revision = revision
    }

    public static func fromDictionary(_ dict: [String: Any]) -> ScarecrowRecordingSearchResult? {
        guard let address = dict["address"] as? String, !address.isEmpty,
              let sessionID = dict["session_id"] as? String, sessionID == address,
              let snippet = dict["snippet"] as? String,
              let matchCount = recordingWireInteger(dict["match_count"]), matchCount > 0,
              let revision = recordingWireInteger(dict["revision"]), revision >= 0 else {
            return nil
        }
        return ScarecrowRecordingSearchResult(
            address: address,
            snippet: snippet,
            matchCount: matchCount,
            revision: revision
        )
    }
}

public struct ScarecrowRecordingSearchPage: Equatable, Sendable {
    public let results: [ScarecrowRecordingSearchResult]
    public let nextCursor: String?
    public let hasMore: Bool
    public let isIncomplete: Bool

    public var isComplete: Bool { !isIncomplete }

    public init(
        results: [ScarecrowRecordingSearchResult],
        nextCursor: String? = nil,
        hasMore: Bool = false,
        isIncomplete: Bool = false
    ) {
        self.results = results
        self.nextCursor = nextCursor
        self.hasMore = hasMore
        self.isIncomplete = isIncomplete
    }

    public static func fromPayload(_ payload: [String: Any]) -> ScarecrowRecordingSearchPage? {
        guard let rawResults = payload["results"] as? [[String: Any]],
              let hasMore = recordingWireBoolean(payload["has_more"]),
              let incomplete = recordingWireBoolean(payload["incomplete"]),
              let rawCursor = payload["next_cursor"] else { return nil }
        let nextCursor: String?
        if hasMore {
            guard let cursor = rawCursor as? String, !cursor.isEmpty else { return nil }
            nextCursor = cursor
        } else {
            guard rawCursor is NSNull else { return nil }
            nextCursor = nil
        }
        var results: [ScarecrowRecordingSearchResult] = []
        for row in rawResults {
            guard let result = ScarecrowRecordingSearchResult.fromDictionary(row) else { return nil }
            results.append(result)
        }
        return ScarecrowRecordingSearchPage(
            results: results,
            nextCursor: nextCursor,
            hasMore: hasMore,
            isIncomplete: incomplete
        )
    }
}
