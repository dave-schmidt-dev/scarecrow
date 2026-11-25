import Foundation
import CoreFoundation
import CryptoKit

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
    public let effectiveSpeaker: String?
    public let effectiveSpeakerResolved: Bool
    public let effectiveSpeakerParts: [ScarecrowRecordingEffectiveSpeakerPart]
    public let annotationID: String?
    public let tag: String?
    public let isSidecarAddition: Bool
    public let words: [ScarecrowLiveWord]?
    public let audioSeek: ScarecrowRecordingAudioSeek?

    // Compatibility accessors
    public var entryID: String { id }
    public var lineNumber: Int { lineIndex }
    public var entryDigest: String { sourceDigest }
    public var isCorrected: Bool { isModified }
    public var displaySpeaker: String? {
        effectiveSpeakerResolved ? effectiveSpeaker : speaker
    }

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
        effectiveSpeaker: String? = nil,
        effectiveSpeakerResolved: Bool = false,
        effectiveSpeakerParts: [ScarecrowRecordingEffectiveSpeakerPart] = [],
        annotationID: String? = nil,
        tag: String? = nil,
        isSidecarAddition: Bool = false,
        words: [ScarecrowLiveWord]? = nil,
        audioSeek: ScarecrowRecordingAudioSeek? = nil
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
        self.effectiveSpeaker = effectiveSpeaker
        self.effectiveSpeakerResolved = effectiveSpeakerResolved
        self.effectiveSpeakerParts = effectiveSpeakerParts
        self.annotationID = annotationID
        self.tag = tag
        self.isSidecarAddition = isSidecarAddition
        self.words = words
        self.audioSeek = audioSeek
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
        var words: [ScarecrowLiveWord]? = nil
        if let raw = dict["words"], !(raw is NSNull) {
            guard let rows = raw as? [Any], rows.count <= 65_536 else { return nil }
            var decoded: [ScarecrowLiveWord] = [], previous = 0.0
            for row in rows {
                let values: [Any]
                if let triple = row as? [Any], triple.count == 3 { values = triple }
                else if let item = row as? [String: Any], Set(item.keys) == ["start", "end", "text"] {
                    values = [item["start"]!, item["end"]!, item["text"]!]
                } else { return nil }
                guard let start = values[0] as? NSNumber, let end = values[1] as? NSNumber,
                      CFGetTypeID(start) != CFBooleanGetTypeID(), CFGetTypeID(end) != CFBooleanGetTypeID(),
                      start.doubleValue.isFinite, end.doubleValue.isFinite,
                      // Speech tokens may have instantaneous timestamps after rounding.
                      previous <= start.doubleValue, start.doubleValue <= end.doubleValue,
                      let word = values[2] as? String, !word.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return nil }
                decoded.append(ScarecrowLiveWord(start: start.doubleValue, end: end.doubleValue, text: word))
                previous = end.doubleValue
            }
            words = decoded
        }
        guard let speakerProjection = ScarecrowRecordingEffectiveSpeakerProjection.decode(dict) else { return nil }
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
            effectiveSpeaker: speakerProjection.speaker,
            effectiveSpeakerResolved: speakerProjection.isResolved,
            effectiveSpeakerParts: speakerProjection.parts,
            annotationID: dict["annotation_id"] as? String,
            tag: dict["tag"] as? String,
            isSidecarAddition: dict["is_sidecar_addition"] as? Bool ?? false,
            words: words,
            audioSeek: ScarecrowRecordingAudioSeek.decode(
                dict["audio_seek"], entryID: id, sourceDigest: digest,
                source: dict["source"] as? String ?? "mic")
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

/// Small history horizon; correction checkpoints and deltas never cross the bridge.
public struct ScarecrowRecordingHistoryMetadata: Equatable, Sendable {
    public let baseRevision: Int
    public let earliestUndoableRevision: Int
    public let retainedCount: Int
    public let retainedBytes: Int
    public let horizonShortened: Bool
    public let olderHistoryCompacted: Bool

    public var statusText: String {
        let status = olderHistoryCompacted ? "Older history compacted. " : ""
        let horizon = horizonShortened ? "Undo horizon shortened by the byte budget. " : ""
        return status + horizon + "\(retainedCount) retained changes. Undo available from revision \(earliestUndoableRevision)."
    }

    static func fromDictionary(_ raw: [String: Any], revision: Int) -> Self? {
        guard recordingWireInteger(raw["version"]) == 2,
              let base = recordingWireInteger(raw["base_revision"]), base >= 0, base <= revision,
              let earliest = recordingWireInteger(raw["earliest_undoable_revision"]), earliest == base,
              let count = recordingWireInteger(raw["retained_count"]), (0...100).contains(count),
              count == revision - base,
              let bytes = recordingWireInteger(raw["retained_bytes"]), (2...(2 * 1024 * 1024)).contains(bytes),
              let shortened = recordingWireBoolean(raw["horizon_shortened"]),
              let compacted = recordingWireBoolean(raw["older_history_compacted"]), compacted == (base > 0)
        else { return nil }
        return .init(baseRevision: base, earliestUndoableRevision: earliest,
            retainedCount: count, retainedBytes: bytes, horizonShortened: shortened,
            olderHistoryCompacted: compacted)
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
    public let historyMetadata: ScarecrowRecordingHistoryMetadata?
    public let projectionDigest: String?
    public let mappingDigest: String?
    public let inputDigest: String?
    public let selectedSummaryVersionID: String?
    public let selectedSummaryInputDigest: String?
    public let selectedSummaryStale: Bool
    public let documentVersion: Int
    public let participantMetadata: ScarecrowParticipantMetadataEnvelope?
    public let featureMetadataData: Data
    public let humanDraft: ScarecrowRecordingHumanDraft?
    public let recoveredIntervals: [ScarecrowRecoveredInterval]
    public let recoveredIntervalsIdentity: ScarecrowRecoveredIntervalsIdentity

    public var correctionStateAvailable: Bool {
        !(conflictReason ?? "").hasPrefix("correction-state-unavailable:")
    }
    public var historyComplete: Bool { correctionStateAvailable }

    public var correctedText: String {
        guard correctionStateAvailable, historyComplete, !hasConflict else { return "" }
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
        hasMore: Bool = false,
        historyMetadata: ScarecrowRecordingHistoryMetadata? = nil,
        projectionDigest: String? = nil, mappingDigest: String? = nil, inputDigest: String? = nil,
        selectedSummaryVersionID: String? = nil, selectedSummaryInputDigest: String? = nil,
        selectedSummaryStale: Bool = false,
        documentVersion: Int = 2, participantMetadata: ScarecrowParticipantMetadataEnvelope? = nil, featureMetadataData: Data = Data(),
        humanDraft: ScarecrowRecordingHumanDraft? = nil,
        recoveredIntervals: [ScarecrowRecoveredInterval] = [],
        recoveredIntervalsIdentity: ScarecrowRecoveredIntervalsIdentity = .legacyUnavailable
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
        self.isReadOnly = isReadOnly || (conflictReason ?? "").hasPrefix("correction-state-unavailable:")
        self.nextCursor = nextCursor
        self.hasMore = hasMore
        self.historyMetadata = historyMetadata
        self.projectionDigest = projectionDigest
        self.mappingDigest = mappingDigest
        self.inputDigest = inputDigest
        self.selectedSummaryVersionID = selectedSummaryVersionID
        self.selectedSummaryInputDigest = selectedSummaryInputDigest
        self.selectedSummaryStale = selectedSummaryStale
        self.documentVersion = documentVersion
        self.participantMetadata = participantMetadata
        self.featureMetadataData = featureMetadataData
        self.humanDraft = humanDraft
        self.recoveredIntervals = recoveredIntervals
        self.recoveredIntervalsIdentity = recoveredIntervalsIdentity
    }

    public static func fromPayload(_ payload: [String: Any]) -> ScarecrowRecordingDocument? {
        let humanDraft = (payload["human_draft"] as? [String: Any]).flatMap(ScarecrowRecordingHumanDraft.decode)
        if payload["human_draft"] != nil && humanDraft == nil { return nil }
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
        guard let recovered = ScarecrowRecoveredIntervalsPage.decode(payload) else { return nil }
        if payload["selected_summary_stale"] != nil && recordingWireBoolean(payload["selected_summary_stale"]) == nil { return nil }
        for field in ["projection_digest", "mapping_digest", "input_digest", "selected_summary_input_digest"] {
            if let value = payload[field], !(value is NSNull) {
                guard let digest = value as? String, digest.count == 64,
                      digest.allSatisfy({ "0123456789abcdef".contains($0) }) else { return nil }
            }
        }
        if hasMore && recordingWireInteger(payload["next_cursor"]) == nil { return nil }
        if !hasMore, let next = payload["next_cursor"], !(next is NSNull) { return nil }
        let featureVersion = recordingWireInteger(payload["document_version"] ?? 2)
        guard let featureVersion, featureVersion > 0 else { return nil }
        let participantMetadata: ScarecrowParticipantMetadataEnvelope?
        if featureVersion >= 3, let raw = payload["participant_metadata"] as? [String: Any], !raw.isEmpty {
            guard let decoded = ScarecrowParticipantMetadataEnvelope.decode(raw) else { return nil }
            participantMetadata = decoded
        } else {
            guard featureVersion <= 4 else { return nil }
            participantMetadata = nil
        }
        var featureData = Data()
        if [3, 4].contains(featureVersion), let features = payload["feature_metadata"] {
            guard let features = features as? [String: Any],
                  Set(features.keys).isSubset(of: featureVersion == 4
                    ? ["__human_drafts_v1__", "__automatic_provenance_v1__", "__human_speaker_splits_v1__"]
                    : ["__human_drafts_v1__", "__automatic_provenance_v1__"]) else { return nil }
            for (key, raw) in features {
                guard let wrapper = raw as? [String: Any],
                      Set(wrapper.keys) == Set(["text", "is_deleted", "line_index", "source_digest", "metadata_version", "value"]),
                      wrapper["text"] as? String == "", recordingWireBoolean(wrapper["is_deleted"]) == false,
                      recordingWireInteger(wrapper["line_index"]) == -1, wrapper["source_digest"] as? String == "",
                      recordingWireInteger(wrapper["metadata_version"]) == 1,
                      let value = wrapper["value"] as? [String: Any], recordingWireInteger(value["version"]) == 1 else { return nil }
                if key == "__human_speaker_splits_v1__" {
                    guard Set(value.keys) == Set(["version", "splits", "mixed_exclusions"]),
                          value["splits"] is [String: Any], value["mixed_exclusions"] is [Any] else { return nil }
                } else {
                    let collection = key == "__human_drafts_v1__" ? "drafts" : "entries"
                    guard Set(value.keys) == Set(["version", collection]), value[collection] is [String: Any] else { return nil }
                }
            }
            guard let data = try? JSONSerialization.data(withJSONObject: features, options: [.sortedKeys]), data.count <= 128 * 1024 else { return nil }
            featureData = data
        }
        let decodedEntries = rawEntries.compactMap(ScarecrowRecordingEntry.fromDictionary)
        let historyVersions = [payload["history_version"] ?? 1] + rawHistory.map { $0["version"] ?? 1 }
        guard historyVersions.allSatisfy({ (recordingWireInteger($0) ?? 0) > 0 }) else { return nil }
        let metadata: ScarecrowRecordingHistoryMetadata?
        if let raw = payload["history_metadata"] as? [String: Any], recordingWireInteger(payload["history_version"]) == 2 {
            guard let decoded = ScarecrowRecordingHistoryMetadata.fromDictionary(raw, revision: revision) else { return nil }
            metadata = decoded
        } else { metadata = nil }
        let supportedVersion = metadata == nil ? 1 : 2
        let unknownHistory = ![1, 2, 3, 4].contains(featureVersion) || historyVersions.contains { recordingWireInteger($0) != supportedVersion && recordingWireInteger($0) != 1 }
        let history = unknownHistory ? [] : rawHistory.compactMap(ScarecrowRecordingHistoryEntry.fromDictionary)
        let receipts = rawReceipts.compactMap(ScarecrowRecordingMutationReceipt.fromPayload)
        guard decodedEntries.count == rawEntries.count, (unknownHistory || history.count == rawHistory.count),
              receipts.count == rawReceipts.count else { return nil }
        // A decoder default is not immutable-source provenance. Unknown history
        // may describe effective rows, so restore only explicitly anchored originals.
        let entries = unknownHistory ? zip(rawEntries, decodedEntries).compactMap { raw, entry -> ScarecrowRecordingEntry? in
            guard !entry.isSidecarAddition, entry.source != "sidecar",
                  entry.lineIndex >= 0, !entry.sourceDigest.isEmpty,
                  let original = raw["original_text"] as? String else { return nil }
            return ScarecrowRecordingEntry(id: entry.id, lineIndex: entry.lineIndex,
                sourceDigest: entry.sourceDigest, entryType: entry.entryType,
                source: entry.source, elapsed: entry.elapsed, timestamp: entry.timestamp,
                text: original, originalText: original)
        } : decodedEntries
        var reason = payload["conflict_reason"] as? String
        if unknownHistory {
            // Keep this reason independent of page contents: the frozen client
            // requires identical protection state throughout aggregation.
            let unavailable = "unsupported history wire version; history incomplete; original source unavailable where original_text provenance is absent; original speaker and annotation metadata unavailable"
            if let existing = reason, existing.hasPrefix("correction-state-unavailable:") {
                reason = existing + "; " + unavailable
            } else {
                reason = "correction-state-unavailable: " + unavailable + (reason.map { "; " + $0 } ?? "")
            }
        }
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
            conflictReason: reason,
            summaryText: payload["summary_text"] as? String ?? (payload["summary_available"] as? Bool == true ? "" : nil),
            isReadOnly: isReadOnly,
            nextCursor: nextCursor,
            hasMore: hasMore,
            historyMetadata: unknownHistory ? nil : metadata,
            projectionDigest: unknownHistory ? nil : payload["projection_digest"] as? String,
            mappingDigest: unknownHistory ? nil : payload["mapping_digest"] as? String,
            inputDigest: unknownHistory ? nil : payload["input_digest"] as? String,
            selectedSummaryVersionID: unknownHistory ? nil : payload["selected_summary_version_id"] as? String,
            selectedSummaryInputDigest: unknownHistory ? nil : payload["selected_summary_input_digest"] as? String,
            selectedSummaryStale: recordingWireBoolean(payload["selected_summary_stale"]) ?? false,
            documentVersion: featureVersion, participantMetadata: unknownHistory ? nil : participantMetadata,
            featureMetadataData: unknownHistory ? Data() : featureData,
            humanDraft: unknownHistory ? nil : humanDraft,
            recoveredIntervals: recovered.intervals,
            recoveredIntervalsIdentity: recovered.identity
        )
    }
}

/// Payload-free durable transaction identity; effective text is supplied by document pages.
public struct ScarecrowRecordingHumanDraft: Equatable, Sendable {
    public let intentID: String
    public let sequence: Int
    public let kind: String
    public let state: String
    public let bindingData: Data
    public let bindingDigest: String
    public let payloadDigest: String
    public let requestDigest: String
    public let targetEntryIDs: [String]
    public let capacityExplanation: String?
    public var binding: [String: Any] {
        (try? JSONSerialization.jsonObject(with: bindingData)) as? [String: Any] ?? [:]
    }
    public static func decode(_ raw: [String: Any]) -> Self? {
        guard recordingWireInteger(raw["version"]) == 1,
              let sequence = recordingWireInteger(raw["draft_sequence"]), sequence > 0,
              let intent = raw["intent_id"] as? String, intent.hasPrefix("human-"),
              let kind = raw["kind"] as? String, ["transcript", "summary", "tasks"].contains(kind),
              let state = raw["state"] as? String, ["saved", "sealing", "committed", "cancelled"].contains(state),
              let binding = raw["binding"] as? [String: Any], binding["intent_id"] as? String == intent,
              binding["kind"] as? String == kind,
              let bindingDigest = raw["binding_digest"] as? String,
              let payloadDigest = raw["payload_digest"] as? String,
              let requestDigest = raw["request_digest"] as? String,
              let targets = raw["target_entry_ids"] as? [String], targets.count <= 256,
              targets.allSatisfy({ !$0.isEmpty }), Set(targets).count == targets.count,
              [bindingDigest, payloadDigest, requestDigest].allSatisfy({ $0.count == 64 && $0.allSatisfy { "0123456789abcdef".contains($0) } }),
              (try? ScarecrowRecordingIntent.digest(binding)) == bindingDigest,
              let data = try? JSONSerialization.data(withJSONObject: binding, options: [.sortedKeys]) else { return nil }
        if let value = raw["capacity_explanation"], !(value is String) { return nil }
        return .init(intentID: intent, sequence: sequence, kind: kind, state: state,
                     bindingData: data, bindingDigest: bindingDigest, payloadDigest: payloadDigest, requestDigest: requestDigest,
                     targetEntryIDs: targets, capacityExplanation: raw["capacity_explanation"] as? String)
    }
}

public enum ScarecrowHumanDraftOperation: String { case save, seal, cancel }
public enum ScarecrowHumanDraftResult {
    case draft(ScarecrowRecordingHumanDraft)
    case receipt(ScarecrowRecordingMutationReceipt)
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
    public let requestDigest: String?
    public let ok: Bool
    public let error: String?

    public init(
        mutationID: String,
        revision: Int,
        sourceSHA256: String,
        timestamp: Date,
        action: String = "edit",
        requestDigest: String? = nil,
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
        self.requestDigest = requestDigest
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
        let requestDigest = payload["request_digest"] as? String
        if let raw = payload["request_digest"], !(raw is NSNull) {
            guard let value = requestDigest, value.utf8.count == 64,
                  value.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) }) else { return nil }
        }
        let sourceSHA256 = payload["source_sha256"] as? String ?? ""
        let ts = (payload["timestamp"] as? NSNumber)?.doubleValue ?? 0.0
        return ScarecrowRecordingMutationReceipt(
            mutationID: mutationID,
            revision: revision,
            sourceSHA256: sourceSHA256,
            timestamp: Date(timeIntervalSince1970: ts),
            action: payload["action"] as? String ?? "edit",
            requestDigest: requestDigest,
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

/// Typed decode boundary for the canonical recording_voices_v1 response.
public struct ScarecrowRecordingVoices: Equatable, Sendable {
    public let recordingID: String
    public let revision: Int
    public let sourceSHA256: String
    public let mappingDigest: String
    public let projectionDigest: String
    public let mappingData: Data

    public static func fromPayload(_ payload: [String: Any]) -> Self? {
        guard payload["schema"] as? String == "recording_voices_v1",
              let id = payload["recording_id"] as? String, !id.isEmpty,
              let revision = recordingWireInteger(payload["revision"]), revision >= 0,
              let source = payload["source_sha256"] as? String,
              let mapping = payload["mapping_digest"] as? String,
              let projection = payload["projection_digest"] as? String,
              [source, mapping, projection].allSatisfy({ $0.count == 64 && $0.allSatisfy { "0123456789abcdef".contains($0) } }),
              let values = payload["effective_mapping"] as? [String: Any],
              let data = try? JSONSerialization.data(withJSONObject: values, options: [.sortedKeys]) else { return nil }
        return Self(recordingID: id, revision: revision, sourceSHA256: source,
                    mappingDigest: mapping, projectionDigest: projection, mappingData: data)
    }
}

/// Matches Python compute_entry_digest: sorted compact JSON with ASCII string escapes.
enum ScarecrowRecordingIntent {
    static func digest(_ value: [String: Any]) throws -> String {
        let raw = try JSONSerialization.data(withJSONObject: value, options: [.sortedKeys, .withoutEscapingSlashes])
        guard let text = String(data: raw, encoding: .utf8) else { throw ScarecrowBridgeClientError.invalidFrame }
        var ascii = ""
        for unit in text.utf16 {
            if unit > 127 { ascii += String(format: "\\u%04x", unit) }
            else if let scalar = UnicodeScalar(unit) { ascii.unicodeScalars.append(scalar) }
        }
        return SHA256.hash(data: Data(ascii.utf8)).map { String(format: "%02x", $0) }.joined()
    }
    static func edit(_ edits: [ScarecrowRecordingEntryEdit], revision: Int, source: String,
                     acknowledge: Bool = false) throws -> String {
        let normalized = edits.map { edit -> [String: Any] in
            var value = edit.toDictionary
            if let elapsed = edit.elapsed { value["elapsed"] = String(format: "%.17g", elapsed) }
            return value
        }
        return try digest(["action": "edit", "edits": normalized, "expected_revision": revision,
            "source_sha256": source, "acknowledge_nonundoable": acknowledge])
    }
    static func undo(revision: Int, source: String, target: Int? = nil) throws -> String {
        try digest(["action": "undo", "expected_revision": revision, "source_sha256": source,
                    "target_revision": target ?? revision - 1, "acknowledge_nonundoable": false])
    }
}
