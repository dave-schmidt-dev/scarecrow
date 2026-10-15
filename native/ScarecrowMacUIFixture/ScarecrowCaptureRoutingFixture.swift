import Foundation

/// Synthetic visible-journey state only; never exported as live qualification.
@MainActor
final class CaptureRoutingFixture {
    private(set) var revision = 0
    private(set) var mode = "all"
    private(set) var included: [String] = []
    private(set) var excluded: [String] = []
    private(set) var state = "unsupported"
    private(set) var controlRequestID: String?
    private var commands: [[String: Any]] = []
    private let apps: Set<String> = ["test.synthetic.music", "test.synthetic.other"]

    var audit: [String: Any] {
        ["synthetic_only": true, "qualified": false, "live_audio": false,
         "revision": revision, "mode": mode, "included": included, "excluded": excluded,
         "state": state, "control_request_id": controlRequestID ?? NSNull(), "commands": commands]
    }

    func transition(_ operation: String, requestID: String) -> Bool {
        guard mode == "include", !included.isEmpty,
              (operation == "routing-active" && state == "pending")
                || (operation == "routing-failed" && state == "active") else { return false }
        state = operation == "routing-active" ? "active" : "failed"
        controlRequestID = requestID
        return true
    }

    func reply(command: String, payload: [String: String]) throws -> ScarecrowCaptureSnapshot {
        guard payload["routing_details_version"] == "1" else { throw ScarecrowBridgeClientError.invalidFrame }
        if command == "capture_preferences_update" {
            guard Set(payload.keys) == ["routing_details_version", "changes", "expected_revision"],
                  payload["expected_revision"] == String(revision),
                  let text = payload["changes"], text.utf8.count <= 4096,
                  let changes = try JSONSerialization.jsonObject(with: Data(text.utf8)) as? [String: Any],
                  !changes.isEmpty, Set(changes.keys).isSubset(of: ["routing_mode", "include_bundle_ids", "exclude_bundle_ids"])
            else { throw ScarecrowBridgeClientError.invalidFrame }
            if let value = changes["routing_mode"], !(value is String) { throw ScarecrowBridgeClientError.invalidFrame }
            let nextMode = changes["routing_mode"] as? String ?? mode
            guard ["all", "include", "exclude"].contains(nextMode) else { throw ScarecrowBridgeClientError.invalidFrame }
            var nextIncluded = included, nextExcluded = excluded
            for field in ["include_bundle_ids", "exclude_bundle_ids"] where changes[field] != nil {
                guard let ids = changes[field] as? [String], ids.count <= 2,
                      Set(ids).count == ids.count, Set(ids).isSubset(of: apps)
                else { throw ScarecrowBridgeClientError.invalidFrame }
                if field == "include_bundle_ids" { nextIncluded = ids } else { nextExcluded = ids }
            }
            mode = nextMode; included = nextIncluded; excluded = nextExcluded
            revision += 1
            state = mode == "all" ? "active" : "pending"
            commands.append(["changes": changes, "revision": revision])
            if commands.count > 32 { commands.removeFirst() }
        } else if command != "capture_snapshot" || Set(payload.keys) != ["routing_details_version"] {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        return try snapshot()
    }

    private func snapshot() throws -> ScarecrowCaptureSnapshot {
        let desired: [String: Any] = ["routing_mode": mode, "include_bundle_ids": included, "exclude_bundle_ids": excluded]
        var routing: [String: Any] = ["desired": desired, "state": state, "applied": NSNull(),
                                    "timing": ["availability": "unavailable"]]
        if state == "active" {
            routing["applied"] = ["routing_mode": mode,
                "include_bundle_ids": mode == "include" ? included : [],
                "exclude_bundle_ids": mode == "exclude" ? excluded : []]
            routing["receipt"] = ["candidate_id": "synthetic-ui-only", "tap_id": 31, "tap_uuid": "synthetic-ui-tap",
                "aggregate_id": 71, "preferences_revision": revision, "inventory_revision": 1, "inventory_generation": 1,
                "capture_generation": 41, "restoration_verified": true, "evidence_kind": "catap-readback",
                "operation_id": "synthetic-ui-\(revision)", "operation_generation": 1]
            routing["timing"] = ["availability": "available", "evidence_kind": "archive_write_ack",
                "capture_generation": 41, "routing_revision": String(revision), "clock_epoch_id": "synthetic-ui-epoch",
                "sample_rate": 48000, "sample_count": 48000, "archive_sample_start": 0,
                "monotonic_start_ns": 1, "monotonic_end_ns": 1000000001]
        }
        let payload: [String: Any] = ["routing_details_version": 1,
            "preferences": desired.merging(["schema_version": 1, "revision": revision, "mic_gain": "normal", "sys_gain": "normal"]) { _, new in new },
            "inventory": ["availability": "available", "revision": 1, "generation": 1, "apps": [
                ["bundle_id": "test.synthetic.music", "running": true, "output_active": true, "selectable": true],
                ["bundle_id": "test.synthetic.other", "running": true, "output_active": NSNull(), "selectable": true],
                ["bundle_id": "com.zerodelta.scarecrow.mac", "running": true, "selectable": false]]],
            "recording": true, "capture_generation": 41, "routing": routing]
        let frame: [String: Any] = ["protocol": "scarecrow.native.bridge", "version": 1, "type": "response",
            "command": "capture_snapshot", "request_id": "synthetic-routing-fixture", "ok": true, "payload": payload]
        let event = try ScarecrowBridgeFrameParser.parse(JSONSerialization.data(withJSONObject: frame))
        guard let snapshot = event?.captureSnapshot else { throw ScarecrowBridgeClientError.invalidFrame }
        return snapshot
    }
}
