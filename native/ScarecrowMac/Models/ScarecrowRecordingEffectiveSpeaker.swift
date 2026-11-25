import Foundation

/// Display-only speaker part projected onto a parent transcript entry.
public struct ScarecrowRecordingEffectiveSpeakerPart: Equatable, Sendable {
    /// The attributed speaker, or `nil` when the projection has no name.
    public let speaker: String?

    /// The projected text, while edits remain bound to the parent entry.
    public let text: String

    /// Creates a display-only speaker part.
    public init(speaker: String?, text: String) {
        self.speaker = speaker
        self.text = text
    }
}

struct ScarecrowRecordingEffectiveSpeakerProjection {
    let speaker: String?
    let isResolved: Bool
    let parts: [ScarecrowRecordingEffectiveSpeakerPart]

    static func decode(_ dict: [String: Any]) -> Self? {
        if dict["effective_speaker_resolved"] != nil
            && recordingWireBoolean(dict["effective_speaker_resolved"]) == nil { return nil }
        let speaker: String?
        if let raw = dict["effective_speaker"], !(raw is NSNull) {
            guard let value = raw as? String,
                  !value.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return nil }
            speaker = value
        } else {
            speaker = nil
        }
        var parts: [ScarecrowRecordingEffectiveSpeakerPart] = []
        if let rawParts = dict["effective_speaker_parts"] {
            guard let rows = rawParts as? [[String: Any]], (1...4).contains(rows.count) else { return nil }
            for row in rows {
                guard Set(row.keys) == Set(["speaker", "text"]),
                      let text = row["text"] as? String,
                      !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return nil }
                let partSpeaker: String?
                if let rawSpeaker = row["speaker"], !(rawSpeaker is NSNull) {
                    guard let value = rawSpeaker as? String,
                          !value.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return nil }
                    partSpeaker = value
                } else {
                    partSpeaker = nil
                }
                parts.append(.init(speaker: partSpeaker, text: text))
            }
        }
        let resolved = recordingWireBoolean(dict["effective_speaker_resolved"]) ?? false
        guard resolved || (speaker == nil && parts.isEmpty) else { return nil }
        return .init(speaker: speaker, isResolved: resolved, parts: parts)
    }
}
