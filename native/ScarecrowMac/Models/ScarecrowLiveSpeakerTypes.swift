import Foundation
import CoreFoundation

/// One live speaker entity in a session snapshot.
public struct ScarecrowLiveSpeaker: Equatable, Sendable, Identifiable {
    public let id: String
    public let name: String
    public let isHuman: Bool
    public let colorIndex: Int
    public let isDefault: Bool
    /// True when this is the configured per-session microphone source fallback.
    public let isConfigured: Bool
    public let isProvisional: Bool
    /// True for an unmatched voice retained as a placeholder in roster mode.
    public let isPlaceholder: Bool
    /// True for a participant the owner declared; only present while a roster is active.
    public let isRoster: Bool

    public init(
        id: String, name: String, isHuman: Bool, colorIndex: Int,
        isDefault: Bool = false, isProvisional: Bool = false, isRoster: Bool = false,
        isPlaceholder: Bool = false, isConfigured: Bool = false
    ) {
        self.id = id
        self.name = name
        self.isHuman = isHuman
        self.colorIndex = colorIndex
        self.isDefault = isDefault
        self.isConfigured = isConfigured
        self.isProvisional = isProvisional
        self.isPlaceholder = isPlaceholder
        self.isRoster = isRoster
    }

    public static func decode(_ dict: [String: Any]) throws -> ScarecrowLiveSpeaker {
        guard let id = dict["id"] as? String, !id.isEmpty,
              let name = dict["name"] as? String,
              let human = dict["human"] as? Bool,
              let colorIndex = (dict["color_index"] as? NSNumber)?.intValue else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        return ScarecrowLiveSpeaker(id: id, name: name, isHuman: human, colorIndex: colorIndex,
            isDefault: dict["default"] as? Bool ?? false, isProvisional: dict["provisional"] as? Bool ?? false,
            isRoster: dict["roster"] as? Bool ?? false,
            isPlaceholder: dict["placeholder"] as? Bool ?? false,
            isConfigured: dict["configured"] as? Bool ?? false)
    }
}

/// One declared participant of the closed-set roster, in roster order.
public struct ScarecrowRosterMember: Equatable, Sendable, Identifiable {
    public let id: String
    public let name: String
    /// Which audio side the owner placed the participant on: `mic`, `sys` or `any`.
    public let home: String
    public let colorIndex: Int

    public init(id: String, name: String, home: String = "any", colorIndex: Int) {
        self.id = id
        self.name = name
        self.home = home
        self.colorIndex = colorIndex
    }

    /// The speaker-list form of this member, so one picker model serves both modes.
    public var asSpeaker: ScarecrowLiveSpeaker {
        ScarecrowLiveSpeaker(id: id, name: name, isHuman: false, colorIndex: colorIndex, isRoster: true)
    }

    /// Lenient decode: a malformed member is dropped rather than failing the snapshot.
    static func decode(_ dict: [String: Any], position: Int) -> ScarecrowRosterMember? {
        guard let id = dict["id"] as? String, !id.isEmpty,
              let name = dict["name"] as? String, !name.isEmpty else { return nil }
        let colorIndex = (dict["color_index"] as? NSNumber)?.intValue ?? position
        return ScarecrowRosterMember(id: id, name: name, home: dict["home"] as? String ?? "any",
                                     colorIndex: colorIndex)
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
    /// The declared participants. Empty means open-set; non-empty closes the set.
    public let roster: [ScarecrowRosterMember]
    /// Fallback member id per audio source (`mic`, `sys`) while a roster is active.
    public let rosterPrior: [String: String]
    /// Transcript entries the owner removed. Absent from the snapshot when none.
    public let excluded: [String]

    public init(
        sessionID: String? = nil,
        speakers: [ScarecrowLiveSpeaker],
        assignments: [String: String],
        splits: [String: [Int]] = [:],
        notices: Int = 0,
        isTruncated: Bool = false,
        opID: String? = nil,
        roster: [ScarecrowRosterMember] = [],
        rosterPrior: [String: String] = [:],
        excluded: [String] = []
    ) {
        self.sessionID = sessionID
        self.speakers = speakers
        self.assignments = assignments
        self.splits = splits
        self.notices = notices
        self.isTruncated = isTruncated
        self.opID = opID
        self.roster = roster
        self.rosterPrior = rosterPrior
        self.excluded = excluded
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
            opID: opID,
            roster: decodeRoster(payload["roster"]),
            rosterPrior: (payload["roster_prior"] as? [String: String]) ?? [:],
            excluded: (payload["excluded"] as? [Any])?.compactMap { $0 as? String } ?? []
        )
    }

    /// Lenient roster decode: absent or malformed reads as empty, which is open-set.
    private static func decodeRoster(_ value: Any?) -> [ScarecrowRosterMember] {
        guard let raw = value as? [[String: Any]] else { return [] }
        return raw.enumerated().compactMap { ScarecrowRosterMember.decode($0.element, position: $0.offset) }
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

    /// True while the owner's participants close the set of speakers.
    public var isRosterActive: Bool { !roster.isEmpty }

    /// The speakers a picker offers, keeping a configured Mic fallback separate from roster members.
    public var pickerSpeakers: [ScarecrowLiveSpeaker] {
        guard isRosterActive else { return speakers }
        let configuredMic = speakers.filter { $0.id == "ls:mic" && $0.isConfigured }
        return roster.map(\.asSpeaker) + configuredMic
    }

    /// Badge color index per speaker id; a roster member's own index wins.
    public var colorIndexes: [String: Int] {
        var indexes: [String: Int] = [:]
        for member in roster { indexes[member.id] = member.colorIndex }
        for speaker in speakers where indexes[speaker.id] == nil { indexes[speaker.id] = speaker.colorIndex }
        return indexes
    }

    /// The member standing in for lines with no assignment on this audio source.
    public func priorMember(forSource source: String?) -> ScarecrowRosterMember? {
        // Same source spellings as ScarecrowTranscriptLane, kept Foundation-only so this file
        // compiles without the view layer.
        let key: String
        switch (source ?? "mic").lowercased() {
        case "mic", "microphone": key = "mic"
        case "sys", "system": key = "sys"
        default: return nil
        }
        guard let id = rosterPrior[key] else { return nil }
        return roster.first { $0.id == id }
    }

    /// Allocate the next opaque live speaker ID ("ls:<n>").
    public func nextSpeakerID() -> String {
        var maxN = 0
        for id in speakers.map(\.id) + roster.map(\.id) + Array(assignments.values) {
            if id.hasPrefix("ls:"), let num = Int(id.dropFirst(3)) {
                maxN = max(maxN, num)
            }
        }
        return "ls:\(maxN + 1)"
    }
}

/// A line the owner just removed, kept so the notice can offer to bring it back.
public struct ScarecrowRemovedLine: Equatable, Sendable {
    public let entryID: String
    /// The `exclude` op id, the target of the `undo` that restores the line.
    public let opID: String

    public init(entryID: String, opID: String) {
        self.entryID = entryID
        self.opID = opID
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
    /// Moves the line (or the line onward) to a new numbered speaker; a non-empty `name`
    /// labels that new speaker in the same transaction.
    case createAssignment(entryID: String, scope: SplitScope, name: String? = nil)
    case unsplit(entryID: String, opID: String? = nil, ts: Double? = nil)
    case merge(fromSpeakerID: String, intoSpeakerID: String, opID: String? = nil, ts: Double? = nil)
    case undo(targetOpID: String, opID: String? = nil, ts: Double? = nil)
    /// Hides one transcript line everywhere; `undo` brings it back.
    case exclude(entryID: String, opID: String? = nil, ts: Double? = nil)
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
        case let .createAssignment(entryID, scope, name):
            dict["op"] = "assign"
            dict["entry_id"] = entryID
            dict["scope"] = scope.rawValue
            dict["create_new"] = true
            if let name, !name.isEmpty { dict["name"] = name }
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
        case let .exclude(entryID, opID, ts):
            dict["op"] = "exclude"
            if let opID { dict["op_id"] = opID }
            if let ts { dict["ts"] = ts }
            dict["entry_id"] = entryID
        case let .snapshot(opID, ts):
            dict["op"] = "snapshot"
            if let opID { dict["op_id"] = opID }
            if let ts { dict["ts"] = ts }
        }
        return dict
    }
}
