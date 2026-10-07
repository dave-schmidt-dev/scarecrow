import Foundation

/// A read-only shadow candidate published beside a live entry
/// (`scarecrow/live_speaker_reconciliation.py`, schema `live_suggestion_v1`).
/// It is evidence for the owner to read: it never carries an applied name or a
/// hidden state, and a payload that claims otherwise is not decoded.
public struct ScarecrowShadowSuggestion: Equatable, Sendable, Identifiable {
    public enum Kind: String, Sendable { case speaker, echo }
    public enum Status: String, Sendable { case suggested, withheld, unavailable, superseded }

    public let kind: Kind
    public let status: Status
    public let reason: String
    public let label: String?
    public let score: Double?
    public let visibilityPinned: Bool

    public var id: String { kind.rawValue }

    /// Fixed wording shared by the badge and its accessibility label.
    public static let notApplied = "not applied"

    /// Short owner-facing headline; always read together with `notApplied`.
    public var headline: String {
        switch (kind, status) {
        case (.speaker, .suggested): return "Suggestion: \(label ?? "a known voice")"
        case (.speaker, .superseded): return "Suggestion: \(label ?? "a known voice") (your name is kept)"
        case (.echo, .suggested): return "Suggestion: possible echo"
        case (.echo, .superseded): return "Suggestion: possible echo (your choice is kept)"
        case (_, .withheld): return "No suggestion"
        case (_, .unavailable): return "Suggestion unavailable"
        }
    }

    /// Plain-language reason for the popover.
    public var reasonText: String {
        switch reason {
        case "reference_match": return "This voice resembles a confirmed reference."
        case "possible_echo_duplicate": return "This turn closely matches what the other source captured."
        case "human_speaker_precedence", "human_edit_race": return "You already named this speaker, so your name stays."
        case "restored_by_user": return "You restored this turn; it stays visible."
        case "overlap": return "People spoke at the same time, so nothing is suggested."
        case "different_voice": return "The voice is not close enough to any reference."
        case "deliberate_repeat": return "A repeated phrase is not treated as an echo."
        case "no_active_reference": return "No confirmed voice reference is active yet."
        case "missing_clock": return "The recording clock for this turn is unavailable."
        case "missing_aec": return "Echo-cancellation evidence is unavailable for this turn."
        case "source_span_unavailable": return "The audio for this turn is not available to analyze."
        default: return "Voice analysis could not finish; the transcript is unaffected."
        }
    }

    /// Strict decode of one `suggestion` / `echo_suggestion` value.
    static func decode(_ raw: Any?, kind: Kind) -> ScarecrowShadowSuggestion? {
        guard let value = raw as? [String: Any],
              value["schema"] as? String == "live_suggestion_v1",
              value["kind"] as? String == kind.rawValue,
              let status = (value["status"] as? String).flatMap(Status.init(rawValue:)),
              let reason = value["reason"] as? String, !reason.isEmpty,
              recordingWireBoolean(value["applied"]) == false,
              (value["visibility"] as? String ?? "visible") == "visible"
        else { return nil }
        return .init(kind: kind, status: status, reason: reason, label: value["label"] as? String,
                     score: (value["score"] as? NSNumber)?.doubleValue,
                     visibilityPinned: recordingWireBoolean(value["visibility_pinned"]) ?? false)
    }
}

extension ScarecrowLiveEntry {
    /// Shadow candidates carried by this entry's canonical JSON, speaker first.
    public var shadowSuggestions: [ScarecrowShadowSuggestion] {
        guard let object = try? JSONSerialization.jsonObject(with: canonicalJSON) as? [String: Any] else { return [] }
        return [
            ScarecrowShadowSuggestion.decode(object["suggestion"], kind: .speaker),
            ScarecrowShadowSuggestion.decode(object["echo_suggestion"], kind: .echo),
        ].compactMap { $0 }
    }
}
