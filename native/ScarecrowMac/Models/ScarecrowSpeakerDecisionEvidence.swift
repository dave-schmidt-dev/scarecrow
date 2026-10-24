import Foundation

/// What the owner needs to tell who an unnamed speaker is: how long they talked,
/// on which source, and a few of their transcript lines.
///
/// Decoded from a speaker `decision_request` context (`duration_s`, `source`,
/// `samples`). Every field is optional and bounded, so a malformed context shows
/// less, never fails the decision.
public struct ScarecrowSpeakerDecisionEvidence: Equatable, Sendable {
    public static let maxSamples = 3
    public static let maxSampleCharacters = 600

    public let talkSeconds: Double?
    public let source: String?
    public let samples: [String]

    public init(talkSeconds: Double?, source: String?, samples: [String]) {
        self.talkSeconds = talkSeconds
        self.source = source
        self.samples = samples
    }

    public static func decode(_ context: [String: Any]?) -> ScarecrowSpeakerDecisionEvidence? {
        guard let context else { return nil }
        let seconds = (context["duration_s"] as? NSNumber)?.doubleValue
        let talkSeconds = seconds.flatMap { $0.isFinite && $0 > 0 ? $0 : nil }
        let samples = (context["samples"] as? [Any] ?? [])
            .compactMap { ($0 as? String)?.trimmingCharacters(in: .whitespacesAndNewlines) }
            .filter { !$0.isEmpty }
            .prefix(maxSamples)
            .map { String($0.prefix(maxSampleCharacters)) }
        let evidence = Self(talkSeconds: talkSeconds, source: context["source"] as? String, samples: samples)
        return evidence.summaryLabel == nil && samples.isEmpty ? nil : evidence
    }

    /// "52 min of speech · System", or nil when neither part is known.
    public var summaryLabel: String? {
        let parts = [talkTimeLabel, sourceLabel].compactMap { $0 }
        return parts.isEmpty ? nil : parts.joined(separator: " · ")
    }

    var talkTimeLabel: String? {
        guard let talkSeconds else { return nil }
        let seconds = Int(talkSeconds.rounded())
        return seconds < 60 ? "\(max(seconds, 1)) s of speech" : "\(Int((talkSeconds / 60).rounded())) min of speech"
    }

    var sourceLabel: String? {
        switch source {
        case "sys": "System"
        case "mic": "Mic"
        default: nil
        }
    }
}
