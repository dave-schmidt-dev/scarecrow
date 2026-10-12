import Foundation
import CoreFoundation

/// One word timing carried by a transcript entry, as `[start_s, end_s, text]`.
public struct ScarecrowLiveWord: Equatable, Sendable {
    public let start: Double
    public let end: Double
    public let text: String

    public init(start: Double, end: Double, text: String) {
        self.start = start
        self.end = end
        self.text = text
    }
}

/// One canonical projection entry carried by a `recording_live` delta. The
/// native client never recomputes projection fields; it stores exactly what the
/// runtime published (human-protected text/speaker/visibility included).
public struct ScarecrowLiveEntry: Equatable, Sendable {
    public let entryID: String
    public let entryType: String?
    public let source: String?
    public let elapsed: Double?
    public let text: String?
    /// Line-relative word timings; joined with single spaces they equal `text`.
    public let words: [ScarecrowLiveWord]?
    public let speaker: String?
    public let isDeleted: Bool
    /// Canonical JSON of the whole entry, so unmodelled fields still compare exactly.
    public let canonicalJSON: Data

    public init(
        entryID: String,
        entryType: String? = nil,
        source: String? = nil,
        elapsed: Double? = nil,
        text: String? = nil,
        words: [ScarecrowLiveWord]? = nil,
        speaker: String? = nil,
        isDeleted: Bool = false,
        canonicalJSON: Data = Data()
    ) {
        self.entryID = entryID
        self.entryType = entryType
        self.source = source
        self.elapsed = elapsed
        self.text = text
        self.words = words
        self.speaker = speaker
        self.isDeleted = isDeleted
        self.canonicalJSON = canonicalJSON
    }
}

public struct ScarecrowLiveDelta: Equatable, Sendable {
    public let baseProjectionDigest: String?
    public let projectionDigest: String
    public let changed: [ScarecrowLiveEntry]
    public let removed: [String]
    public let truncated: Bool
}

/// Decoded `recording_live` event payload (see scarecrow/native_runtime/live_publication.py).
public struct ScarecrowLiveUpdate: Equatable, Sendable {
    public enum Kind: String, Sendable { case delta, resync, rebind, rejected }
    public let kind: Kind
    public let recordingID: String
    public let address: String?
    public let seq: Int?
    public let generation: Int?
    public let count: Int?
    public let prefixDigest: String?
    public let baseCount: Int?
    public let basePrefixDigest: String?
    public let status: String?
    public let suppressedCount: Int
    public let delta: ScarecrowLiveDelta?
    public let reason: String?
    public let projectionDigest: String?

    /// Strict decode: any missing or mistyped field for the kind is an invalid frame.
    static func decode(_ payload: [String: Any]) throws -> ScarecrowLiveUpdate {
        let invalid = ScarecrowBridgeClientError.invalidFrame
        guard let rawKind = payload["kind"] as? String, let kind = Kind(rawValue: rawKind),
              let recordingID = payload["recording_id"] as? String, !recordingID.isEmpty else { throw invalid }
        func int(_ key: String) -> Int? { recordingWireInteger(payload[key]) }
        func string(_ key: String) -> String? { payload[key] as? String }
        if kind == .rejected {
            guard let reason = string("reason") else { throw invalid }
            return .init(kind: kind, recordingID: recordingID, address: nil, seq: nil, generation: nil,
                         count: nil, prefixDigest: nil, baseCount: nil, basePrefixDigest: nil, status: nil,
                         suppressedCount: 0, delta: nil, reason: reason, projectionDigest: nil)
        }
        guard let address = string("address"), let seq = int("seq"), seq >= 1,
              let generation = int("generation"), generation >= 0 else { throw invalid }
        var count: Int?, prefix: String?, baseCount: Int?, basePrefix: String?
        var delta: ScarecrowLiveDelta?
        var projectionDigest: String?
        switch kind {
        case .delta:
            guard let c = int("count"), let p = string("prefix_digest"), let bc = int("base_count"),
                  let bp = string("base_prefix_digest"), c >= 0, bc >= 0,
                  let raw = payload["delta"] as? [String: Any] else { throw invalid }
            count = c; prefix = p; baseCount = bc; basePrefix = bp
            delta = try decodeDelta(raw)
        case .resync:
            guard let c = int("count"), let p = string("prefix_digest"), c >= 0,
                  let d = string("projection_digest"), string("reason") != nil else { throw invalid }
            count = c; prefix = p; projectionDigest = d
        default: break
        }
        let suppressed = (payload["suppressed"] as? [Any])?.count ?? 0
        return .init(kind: kind, recordingID: recordingID, address: address, seq: seq, generation: generation,
                     count: count, prefixDigest: prefix, baseCount: baseCount, basePrefixDigest: basePrefix,
                     status: string("status"), suppressedCount: suppressed, delta: delta,
                     reason: string("reason"), projectionDigest: projectionDigest)
    }

    private static func decodeDelta(_ raw: [String: Any]) throws -> ScarecrowLiveDelta {
        let invalid = ScarecrowBridgeClientError.invalidFrame
        guard let digest = raw["projection_digest"] as? String,
              let changed = raw["changed"] as? [[String: Any]],
              let removed = raw["removed"] as? [String],
              let truncated = recordingWireBoolean(raw["truncated"]) else { throw invalid }
        return .init(baseProjectionDigest: raw["base_projection_digest"] as? String, projectionDigest: digest,
                     changed: try changed.map(decodeEntry), removed: removed, truncated: truncated)
    }

    private static func decodeElapsed(_ value: Any?) -> Double? {
        guard let number = value as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID() else { return nil }
        return number.doubleValue
    }

    /// Strict canonical entry decode shared by deltas and resync documents.
    static func decodeEntry(_ item: [String: Any]) throws -> ScarecrowLiveEntry {
        guard let id = item["entry_id"] as? String,
              let isDeleted = recordingWireBoolean(item["is_deleted"]),
              let json = try? JSONSerialization.data(withJSONObject: item, options: [.sortedKeys])
        else { throw ScarecrowBridgeClientError.invalidFrame }
        let source = item["source"] as? String
        let elapsed = decodeElapsed(item["elapsed"])
        return .init(entryID: id, entryType: item["entry_type"] as? String, source: source, elapsed: elapsed,
                     text: item["text"] as? String, words: decodeWords(item["words"]),
                     speaker: item["speaker"] as? String, isDeleted: isDeleted, canonicalJSON: json)
    }

    /// Lenient word-timing decode: absent or malformed word arrays read as nil.
    private static func decodeWords(_ value: Any?) -> [ScarecrowLiveWord]? {
        guard let raw = value as? [Any] else { return nil }
        var words: [ScarecrowLiveWord] = []
        words.reserveCapacity(raw.count)
        for item in raw {
            guard let triple = item as? [Any], triple.count == 3,
                  let start = decodeElapsed(triple[0]), let end = decodeElapsed(triple[1]),
                  let text = triple[2] as? String else { return nil }
            words.append(ScarecrowLiveWord(start: start, end: end, text: text))
        }
        return words
    }
}

/// Explicit consumer state: never a silent merge.
public enum ScarecrowLiveSyncState: Equatable, Sendable {
    case live
    /// Gap, mismatch, newer generation or reconnect: deltas are held back until a resync baseline arrives.
    case resyncRequired(reason: String)
}

public enum ScarecrowLiveOutcome: Equatable, Sendable {
    case applied
    case duplicate
    case stale
    case needsResync(reason: String)
    case rejected(reason: String)
    case addressRebound
}

/// Per-recording ordered mirror of the runtime's live projection stream.
public struct ScarecrowLiveMirror: Equatable, Sendable {
    public let recordingID: String
    public private(set) var address: String
    public private(set) var staleAddresses: [String] = []
    public private(set) var lastSeq = 0
    public private(set) var generation = 0
    public private(set) var count = 0
    public private(set) var prefixDigest: String?
    public private(set) var projectionDigest: String?
    public private(set) var state: ScarecrowLiveSyncState = .live
    public private(set) var entries: [String: ScarecrowLiveEntry] = [:]
    public private(set) var order: [String] = []
    public private(set) var lastRejection: String?
    /// A document read that arrived before its `resync` event (separate wire queues).
    public private(set) var pendingDocument: PendingDocument?

    public struct PendingDocument: Equatable, Sendable {
        public let projectionDigest: String
        public let entries: [ScarecrowLiveEntry]
    }

    public init(recordingID: String, address: String) {
        self.recordingID = recordingID
        self.address = address
    }

    public var orderedEntries: [ScarecrowLiveEntry] { order.compactMap { entries[$0] } }
    public func isStale(address candidate: String) -> Bool { staleAddresses.contains(candidate) }

    /// A reconnect replays or drops events; the baseline can no longer be trusted.
    public mutating func markReconnected() {
        if state == .live { state = .resyncRequired(reason: "reconnect") }
    }

    public mutating func apply(_ update: ScarecrowLiveUpdate) -> ScarecrowLiveOutcome {
        if update.kind == .rejected {
            lastRejection = update.reason
            return .rejected(reason: update.reason ?? "rejected")
        }
        guard let seq = update.seq, let generation = update.generation, let address = update.address else {
            return .rejected(reason: "malformed")
        }
        if generation < self.generation { return .stale }
        if seq <= lastSeq, generation == self.generation { return .duplicate }
        let newerGeneration = generation > self.generation
        switch update.kind {
        case .resync:
            adoptBaseline(update, seq: seq, generation: generation, address: address)
            return .applied
        case .rebind:
            rebind(to: address)
            if newerGeneration { return requireResync("generation") }
            if seq != lastSeq + 1 { return requireResync("gap") }
            lastSeq = seq
            return .addressRebound
        default:
            if newerGeneration { return requireResync("generation") }
            if seq != lastSeq + 1 { return requireResync("gap") }
            return applyDelta(update, seq: seq)
        }
    }

    private mutating func requireResync(_ reason: String) -> ScarecrowLiveOutcome {
        state = .resyncRequired(reason: reason)
        return .needsResync(reason: reason)
    }

    private mutating func rebind(to newAddress: String) {
        if newAddress != address {
            if !staleAddresses.contains(address) { staleAddresses.append(address) }
            staleAddresses.removeAll { $0 == newAddress }
            address = newAddress
        }
    }

    private mutating func adoptBaseline(_ update: ScarecrowLiveUpdate, seq: Int, generation: Int, address: String) {
        rebind(to: address)
        lastSeq = seq
        self.generation = generation
        count = update.count ?? 0
        prefixDigest = update.prefixDigest
        projectionDigest = update.projectionDigest
        // Accepted entries stay visible (stale, never empty) until the caller's
        // document read at this projection digest replaces them.
        state = .live
        if let pending = pendingDocument, pending.projectionDigest == projectionDigest {
            replaceEntries(pending.entries)
        }
        pendingDocument = nil
    }

    /// Replaces the entries with a complete document read, only when it is the
    /// projection this mirror's baseline names. A read that lands before its
    /// `resync` event is held and applied by that event's baseline.
    @discardableResult
    public mutating func adoptDocument(entries document: [ScarecrowLiveEntry], projectionDigest digest: String) -> Bool {
        guard state == .live else {
            pendingDocument = .init(projectionDigest: digest, entries: document)
            return false
        }
        guard digest == projectionDigest else { return false }
        replaceEntries(document)
        return true
    }

    private mutating func replaceEntries(_ document: [ScarecrowLiveEntry]) {
        entries = Dictionary(document.map { ($0.entryID, $0) }, uniquingKeysWith: { $1 })
        order = []
        for entry in document where !order.contains(entry.entryID) { order.append(entry.entryID) }
    }

    private mutating func applyDelta(_ update: ScarecrowLiveUpdate, seq: Int) -> ScarecrowLiveOutcome {
        guard state == .live else { return requireResync("awaiting_resync") }
        guard let delta = update.delta, let newCount = update.count, let baseCount = update.baseCount else {
            return requireResync("malformed")
        }
        // A prefix we never saw (first event of a fresh mirror) is only valid at count 0.
        let prefixMatches = baseCount == count && (prefixDigest == nil ? count == 0 : update.basePrefixDigest == prefixDigest)
        if !prefixMatches { return requireResync("prefix_mismatch") }
        if delta.truncated { return requireResync("truncated") }
        if delta.baseProjectionDigest != projectionDigest { return requireResync("projection_mismatch") }
        for entry in delta.changed {
            if entries[entry.entryID] == nil { order.append(entry.entryID) }
            entries[entry.entryID] = entry
        }
        for id in delta.removed { entries[id] = nil }
        order.removeAll { entries[$0] == nil }
        lastSeq = seq
        count = newCount
        prefixDigest = update.prefixDigest
        projectionDigest = delta.projectionDigest
        return .applied
    }
}

/// One live speaker entity in a session snapshot.
public struct ScarecrowLiveSpeaker: Equatable, Sendable, Identifiable {
    public let id: String
    public let name: String
    public let isHuman: Bool
    public let colorIndex: Int
    public let isDefault: Bool
    public let isProvisional: Bool

    public init(id: String, name: String, isHuman: Bool, colorIndex: Int, isDefault: Bool = false, isProvisional: Bool = false) {
        self.id = id
        self.name = name
        self.isHuman = isHuman
        self.colorIndex = colorIndex
        self.isDefault = isDefault
        self.isProvisional = isProvisional
    }

    public static func decode(_ dict: [String: Any]) throws -> ScarecrowLiveSpeaker {
        guard let id = dict["id"] as? String, !id.isEmpty,
              let name = dict["name"] as? String,
              let human = dict["human"] as? Bool,
              let colorIndex = (dict["color_index"] as? NSNumber)?.intValue else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        return ScarecrowLiveSpeaker(id: id, name: name, isHuman: human, colorIndex: colorIndex,
            isDefault: dict["default"] as? Bool ?? false, isProvisional: dict["provisional"] as? Bool ?? false)
    }
}

/// Decoded live speakers snapshot payload emitted by live_speakers events and live_speaker_op responses.
public struct ScarecrowLiveSpeakers: Equatable, Sendable {
    public let sessionID: String?
    public let speakers: [ScarecrowLiveSpeaker]
    public let assignments: [String: String]
    /// Word indexes at which each parent entry is split into `~k` sub-entries.
    public let splits: [String: [Int]]
    public let notices: Int
    public let isTruncated: Bool
    public let opID: String?

    public init(
        sessionID: String? = nil,
        speakers: [ScarecrowLiveSpeaker],
        assignments: [String: String],
        splits: [String: [Int]] = [:],
        notices: Int = 0,
        isTruncated: Bool = false,
        opID: String? = nil
    ) {
        self.sessionID = sessionID
        self.speakers = speakers
        self.assignments = assignments
        self.splits = splits
        self.notices = notices
        self.isTruncated = isTruncated
        self.opID = opID
    }

    public static func decode(_ payload: [String: Any]) throws -> ScarecrowLiveSpeakers {
        guard let rawSpeakers = payload["speakers"] as? [[String: Any]],
              let rawAssignments = payload["assignments"] as? [String: String] else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        let speakers = try rawSpeakers.map(ScarecrowLiveSpeaker.decode)
        let notices = (payload["notices"] as? NSNumber)?.intValue ?? 0
        let truncated = (payload["truncated"] as? Bool) ?? false
        let sessionID = payload["session_id"] as? String
        let opID = payload["op_id"] as? String
        return ScarecrowLiveSpeakers(
            sessionID: sessionID,
            speakers: speakers,
            assignments: rawAssignments,
            splits: decodeSplits(payload["splits"]),
            notices: notices,
            isTruncated: truncated,
            opID: opID
        )
    }

    /// Lenient split decode: a key with any non-integer index is dropped entirely.
    private static func decodeSplits(_ value: Any?) -> [String: [Int]] {
        guard let raw = value as? [String: Any] else { return [:] }
        var splits: [String: [Int]] = [:]
        for (entryID, entrySplits) in raw {
            guard let items = entrySplits as? [Any] else { continue }
            var indexes: [Int] = []
            indexes.reserveCapacity(items.count)
            var isValid = true
            for item in items {
                guard let number = item as? NSNumber, CFGetTypeID(number) != CFBooleanGetTypeID() else {
                    isValid = false
                    break
                }
                indexes.append(number.intValue)
            }
            if isValid { splits[entryID] = indexes }
        }
        return splits
    }

    /// Allocate the next opaque live speaker ID ("ls:<n>").
    public func nextSpeakerID() -> String {
        var maxN = 0
        for speaker in speakers {
            if speaker.id.hasPrefix("ls:"), let num = Int(speaker.id.dropFirst(3)) {
                maxN = max(maxN, num)
            }
        }
        for (_, sid) in assignments {
            if sid.hasPrefix("ls:"), let num = Int(sid.dropFirst(3)) {
                maxN = max(maxN, num)
            }
        }
        return "ls:\(maxN + 1)"
    }
}

/// Client operation targeting the live speaker journal across the bridge.
public enum ScarecrowLiveSpeakerOp: Equatable, Sendable {
    public enum SplitScope: String, Equatable, Sendable {
        case turn
        case following
    }

    case detect(entryID: String, speakerID: String, name: String?, confidence: Double, opID: String? = nil, ts: Double? = nil)
    case label(speakerID: String, name: String, opID: String? = nil, ts: Double? = nil)
    case assign(entryID: String, speakerID: String, scope: SplitScope, opID: String? = nil, ts: Double? = nil)
    case createAssignment(entryID: String, scope: SplitScope)
    case unsplit(entryID: String, opID: String? = nil, ts: Double? = nil)
    case merge(fromSpeakerID: String, intoSpeakerID: String, opID: String? = nil, ts: Double? = nil)
    case undo(targetOpID: String, opID: String? = nil, ts: Double? = nil)
    case snapshot(opID: String? = nil, ts: Double? = nil)

    public func encoded() -> [String: Any] {
        var dict: [String: Any] = [:]
        switch self {
        case let .detect(entryID, speakerID, name, confidence, opID, ts):
            dict["op"] = "detect"
            if let opID { dict["op_id"] = opID }
            if let ts { dict["ts"] = ts }
            dict["entry_id"] = entryID
            dict["speaker_id"] = speakerID
            if let name { dict["name"] = name }
            dict["confidence"] = confidence
        case let .label(speakerID, name, opID, ts):
            dict["op"] = "label"
            if let opID { dict["op_id"] = opID }
            if let ts { dict["ts"] = ts }
            dict["speaker_id"] = speakerID
            dict["name"] = name
        case let .assign(entryID, speakerID, scope, opID, ts):
            dict["op"] = "assign"
            if let opID { dict["op_id"] = opID }
            if let ts { dict["ts"] = ts }
            dict["entry_id"] = entryID
            dict["speaker_id"] = speakerID
            dict["scope"] = scope.rawValue
        case let .createAssignment(entryID, scope):
            dict["op"] = "assign"
            dict["entry_id"] = entryID
            dict["scope"] = scope.rawValue
            dict["create_new"] = true
        case let .unsplit(entryID, opID, ts):
            dict["op"] = "unsplit"
            if let opID { dict["op_id"] = opID }
            if let ts { dict["ts"] = ts }
            dict["entry_id"] = entryID
        case let .merge(fromSpeakerID, intoSpeakerID, opID, ts):
            dict["op"] = "merge"
            if let opID { dict["op_id"] = opID }
            if let ts { dict["ts"] = ts }
            dict["from_speaker_id"] = fromSpeakerID
            dict["into_speaker_id"] = intoSpeakerID
        case let .undo(targetOpID, opID, ts):
            dict["op"] = "undo"
            if let opID { dict["op_id"] = opID }
            if let ts { dict["ts"] = ts }
            dict["target_op_id"] = targetOpID
        case let .snapshot(opID, ts):
            dict["op"] = "snapshot"
            if let opID { dict["op_id"] = opID }
            if let ts { dict["ts"] = ts }
        }
        return dict
    }
}

