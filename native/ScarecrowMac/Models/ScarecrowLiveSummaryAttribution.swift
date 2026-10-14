import Foundation

/// Explicit speaker metadata used only to group adjacent live-summary items.
public struct ScarecrowLiveSummaryAttribution: Equatable, Sendable {
    static let maximumSpeakerCount = 16
    static let maximumSpeakerIDBytes = 128
    static let maximumLabelBytes = 512
    static let maximumBodyBytes = 32 * 1024

    /// Canonical speaker IDs in the order that labels this summary item.
    public let speakerIDs: [String]
    /// Resolved display label shown once above a consecutive group.
    public let label: String
    /// Marker-free item body shown as the bullet while the complete text is retained.
    public let body: String

    /// Accept metadata only when it faithfully describes the complete stored item.
    static func decode(_ value: Any?, fullText: String) -> Self? {
        guard let object = value as? [String: Any],
              Set(object.keys) == Set(["speaker_ids", "label", "body"]),
              let rawIDs = object["speaker_ids"] as? [Any],
              !rawIDs.isEmpty, rawIDs.count <= maximumSpeakerCount,
              let label = object["label"] as? String,
              let body = object["body"] as? String,
              valid(label, maximumBytes: maximumLabelBytes),
              valid(body, maximumBytes: maximumBodyBytes),
              !body.hasPrefix("'s"), !body.hasPrefix("’s"),
              let speakerIDs = speakerIDs(from: rawIDs),
              Set(speakerIDs).count == speakerIDs.count,
              fullText == "\(label): \(body)" || fullText == "\(label) \(body)" else {
            return nil
        }
        return Self(speakerIDs: speakerIDs, label: label, body: body)
    }

    private static func speakerIDs(from values: [Any]) -> [String]? {
        var result: [String] = []
        for value in values {
            guard let id = value as? String, valid(id, maximumBytes: maximumSpeakerIDBytes),
                  id == id.trimmingCharacters(in: .whitespacesAndNewlines) else { return nil }
            result.append(id)
        }
        return result
    }

    private static func valid(_ value: String, maximumBytes: Int) -> Bool {
        !value.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            && value.utf8.count <= maximumBytes
    }
}
