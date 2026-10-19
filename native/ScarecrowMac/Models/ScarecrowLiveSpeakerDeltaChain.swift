import Foundation

/// Rebuilds full `live_speakers` frames from the `live_speakers_delta` frames the bridge sends
/// once the hello lists `live_speaker_deltas_v1` (`scarecrow/native_bridge/live_speaker_deltas.py`).
///
/// A full frame restarts the chain at revision 0. A delta applies only to the same session at
/// exactly its base revision. The first delta that does not breaks the chain: the caller asks once
/// for a fresh speaker snapshot, and later deltas are dropped until the next full frame.
struct ScarecrowLiveSpeakerDeltaChain {
    enum Outcome: Equatable {
        /// Not a delta: pass the frame on as it is.
        case unchanged
        /// A delta, rewritten as the full `live_speakers` frame it stands for.
        case rebuilt(Data)
        /// The first delta this chain cannot apply.
        case mismatch
        /// A delta after a mismatch, before the next full frame.
        case dropped
    }

    // The bridge writes compact, key-sorted JSON, so only these frames pay for a parse here.
    private static let marker = Data(#""event":"live_speakers"#.utf8)

    private var base: [String: Any]?
    private var revision = 0
    private var broken = false

    mutating func reset() {
        base = nil
        revision = 0
        broken = false
    }

    mutating func resolve(_ frame: Data) -> Outcome {
        guard frame.range(of: Self.marker) != nil,
              var object = try? JSONSerialization.jsonObject(with: frame) as? [String: Any],
              object["type"] as? String == "event",
              let name = object["event"] as? String else { return .unchanged }
        if name == "live_speakers" {
            base = object["payload"] as? [String: Any]
            revision = 0
            broken = false
            return .unchanged
        }
        guard name == "live_speakers_delta" else { return .unchanged }
        guard !broken else { return .dropped }
        guard let base, let delta = object["payload"] as? [String: Any],
              delta["session_id"] as? String == base["session_id"] as? String,
              recordingWireInteger(delta["base_revision"]) == revision,
              let next = recordingWireInteger(delta["revision"]),
              let payload = Self.apply(delta, to: base) else {
            breakChain()
            return .mismatch
        }
        object["event"] = "live_speakers"
        object["payload"] = payload
        guard var full = try? JSONSerialization.data(withJSONObject: object) else {
            breakChain()
            return .mismatch
        }
        self.base = payload
        revision = next
        full.append(0x0A)
        return .rebuilt(full)
    }

    private mutating func breakChain() {
        reset()
        broken = true
    }

    /// `base` with `delta` applied, or nil when the delta is malformed.
    static func apply(_ delta: [String: Any], to base: [String: Any]) -> [String: Any]? {
        guard let changes = delta["changes"] as? [String: Any],
              let removed = delta["removed"] as? [String],
              let patches = delta["patches"] as? [String: Any] else { return nil }
        var payload = base
        for key in removed { payload.removeValue(forKey: key) }
        for (key, raw) in patches {
            guard var value = base[key] as? [String: Any], let patch = raw as? [String: Any],
                  let set = patch["set"] as? [String: Any],
                  let unset = patch["unset"] as? [String] else { return nil }
            for member in unset { value.removeValue(forKey: member) }
            value.merge(set) { _, new in new }
            payload[key] = value
        }
        payload.merge(changes) { _, new in new }
        return payload
    }
}
