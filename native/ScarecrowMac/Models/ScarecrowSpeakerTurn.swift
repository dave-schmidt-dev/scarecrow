import Foundation

/// Value type representing one speaker turn rendered in Capture's live transcript.
public struct ScarecrowSpeakerTurn: Identifiable, Equatable, Sendable {
    public let id: String
    public let elapsed: Double?
    public let source: String?
    public let text: String
    public let speakerID: String?
    public let speakerName: String
    public let isHumanLabel: Bool

    public init(
        id: String,
        elapsed: Double?,
        source: String?,
        text: String,
        speakerID: String?,
        speakerName: String,
        isHumanLabel: Bool = false
    ) {
        self.id = id
        self.elapsed = elapsed
        self.source = source
        self.text = text
        self.speakerID = speakerID
        self.speakerName = speakerName
        self.isHumanLabel = isHumanLabel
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
    /// Preserves mirror order; excludes deleted and non-transcript entries. Explicit non-empty
    /// speaker fields take precedence; otherwise sources receive sticky first-appearance default
    /// labels ("Speaker 1", "Speaker 2", ...), customizable via the optional `speakers` map.
    public static func turns(
        from entries: [ScarecrowLiveEntry],
        speakers: [String: String] = [:],
        journalAssignments: [String: (speakerID: String, name: String)] = [:]
    ) -> [ScarecrowSpeakerTurn] {
        var turns: [ScarecrowSpeakerTurn] = []
        turns.reserveCapacity(entries.count)

        var stickySourceMap: [String: String] = [:]
        var nextSpeakerIndex = 1

        for entry in entries {
            if entry.isDeleted { continue }
            if let entryType = entry.entryType, entryType != "transcript" { continue }

            let sourceKey = entry.source ?? ""
            let rawSpeaker = entry.speaker?.trimmingCharacters(in: .whitespacesAndNewlines)
            let speakerID: String?
            let speakerName: String
            let isHumanLabel: Bool

            if let journal = journalAssignments[entry.entryID] {
                speakerID = journal.speakerID
                speakerName = journal.name
                isHumanLabel = true
            } else if let raw = rawSpeaker, !raw.isEmpty {
                speakerID = raw
                speakerName = speakers[raw] ?? raw
                isHumanLabel = false
            } else if let mapped = speakers[sourceKey], !mapped.isEmpty {
                speakerID = mapped
                speakerName = mapped
                isHumanLabel = false
            } else {
                // A default number is spent only when a default is actually shown.
                let name = stickySourceMap[sourceKey] ?? "Speaker \(nextSpeakerIndex)"
                if stickySourceMap[sourceKey] == nil {
                    stickySourceMap[sourceKey] = name
                    nextSpeakerIndex += 1
                }
                speakerID = nil
                speakerName = name
                isHumanLabel = false
            }

            turns.append(
                ScarecrowSpeakerTurn(
                    id: entry.entryID,
                    elapsed: entry.elapsed,
                    source: entry.source,
                    text: entry.text ?? "",
                    speakerID: speakerID,
                    speakerName: speakerName,
                    isHumanLabel: isHumanLabel
                )
            )
        }

        return turns
    }
}
