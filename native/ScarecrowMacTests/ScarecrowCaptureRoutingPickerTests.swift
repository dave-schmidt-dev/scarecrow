import Foundation
import XCTest
@testable import ScarecrowMac

/// Synthetic bridge payloads for the picker (REAL-ROUTE M5). Identifiers are the Slack ids the
/// M1 hardware receipt observed: the parent plus a `.helper` process inside its bundle.
enum RoutingPickerPayload {
    static let parent = "com.tinyspeck.slackmacgap"
    static let helper = "com.tinyspeck.slackmacgap.helper"
    static let quiet = "com.example.quiet"
    static let gone = "com.example.gone"

    static var slackRow: [String: Any] {
        ["bundle_id": parent, "name": "Slack", "pids": [61698, 61709], "running": true,
         "output_active": true, "selectable": true, "helper_bundle_ids": [helper]]
    }
    static var defaultApps: [[String: Any]] {
        [slackRow,
         ["bundle_id": quiet, "pids": [7], "running": true, "selectable": true, "helper_bundle_ids": [String]()],
         ["bundle_id": "com.zerodelta.scarecrow.mac", "pids": [1], "running": true, "selectable": false]]
    }

    /// A `capture_snapshot` payload. `active` carries the receipt and timing the wire validator demands.
    static func payload(mode: String = "include", state: String, selected: [String] = [parent],
                        applied: [String]? = nil, apps: [[String: Any]]? = nil,
                        availability: String = "available") -> [String: Any] {
        let include = mode == "include" ? selected : []
        let exclude = mode == "exclude" ? selected : []
        let selection: [String: Any] = ["routing_mode": mode, "include_bundle_ids": include, "exclude_bundle_ids": exclude]
        var routing: [String: Any] = ["desired": selection, "applied": NSNull(), "state": state,
                                      "error": state == "active" ? NSNull() : "App selection is unavailable",
                                      "receipt": NSNull(), "binding": ["state": "unavailable"]]
        if state == "active" {
            let pick = applied ?? selected
            routing["applied"] = ["routing_mode": mode, "include_bundle_ids": mode == "include" ? pick : [],
                                  "exclude_bundle_ids": mode == "exclude" ? pick : []]
            routing["receipt"] = ["candidate_id": "c1", "tap_id": 3, "tap_uuid": "tap", "aggregate_id": 4,
                                  "preferences_revision": 5, "inventory_revision": 7, "inventory_generation": 3,
                                  "capture_generation": 9, "restoration_verified": true,
                                  "evidence_kind": "catap-readback", "operation_id": "op", "operation_generation": 1]
            routing["timing"] = ["availability": "available", "evidence_kind": "archive_write_ack",
                                 "capture_generation": 9, "routing_revision": "5", "clock_epoch_id": "epoch",
                                 "sample_rate": 48000, "sample_count": 480, "archive_sample_start": 0,
                                 "monotonic_start_ns": 1, "monotonic_end_ns": 2]
        } else {
            routing["timing"] = ["availability": "unavailable", "unknown_reason": "source clock receipts unavailable"]
        }
        return ["routing_details_version": 1, "recording": true, "paused": false, "capture_generation": 9,
                "preferences": selection.merging(["schema_version": 1, "revision": 5, "mic_gain": "normal",
                                                  "sys_gain": "normal"]) { _, new in new },
                "inventory": ["availability": availability, "revision": 7, "generation": 3,
                              "apps": apps ?? defaultApps, "error": NSNull()],
                "routing": routing]
    }

    static func frame(_ payload: [String: Any]) -> [String: Any] {
        ["protocol": "scarecrow.native.bridge", "version": 1, "type": "response", "command": "capture_snapshot",
         "request_id": "r1", "ok": true, "state": "recording", "payload": payload]
    }

    /// Decoded through the same bounded validator the live bridge uses.
    static func snapshot(mode: String = "include", state: String, selected: [String] = [parent],
                         applied: [String]? = nil, apps: [[String: Any]]? = nil,
                         availability: String = "available") throws -> ScarecrowCaptureSnapshot {
        let body = payload(mode: mode, state: state, selected: selected, applied: applied, apps: apps,
                           availability: availability)
        // Not XCTUnwrap: it records an issue when the validator rightly refuses a frame.
        guard let decoded = try ScarecrowCaptureWire.snapshot(from: frame(body)) else {
            throw ScarecrowBridgeClientError.invalidFrame
        }
        return decoded
    }
}

@MainActor
final class ScarecrowCaptureRoutingPickerTests: XCTestCase {
    private func makeModel(_ snapshot: ScarecrowCaptureSnapshot?) -> ScarecrowLocalRecorderViewModel {
        let model = CaptureFakeBridge.model(CaptureFakeBridge())
        model.captureSnapshot = snapshot
        return model
    }

    func testStatusLineReadsAppliedUpdatingOrFailedWithSystemAudioOff() throws {
        let expected: [(String, String, ScarecrowCaptureControlsModel.RoutingStatusKind)] = [
            ("active", "App selection applied", .applied),
            ("pending", "Updating app selection…", .updating),
            ("failed", "App selection failed: system audio off", .failed)]
        for (state, text, kind) in expected {
            let model = makeModel(try RoutingPickerPayload.snapshot(state: state))
            XCTAssertEqual(model.captureRoutingStatus.text, text, state)
            XCTAssertEqual(model.captureRoutingStatus.kind, kind, state)
            XCTAssertEqual(model.captureRoutingLabel, text, "The older label accessor reports the same line")
        }
    }

    func testUnknownAndSavedOnlyStatesGiveNoVerdictAndAnUnacknowledgedEditIsUpdating() throws {
        let model = makeModel(try RoutingPickerPayload.snapshot(state: "active"))
        XCTAssertEqual(model.captureRoutingStatus.kind, .applied)
        // A queued selection is not yet the applied one, whatever the last readback said.
        model.queuedCaptureEdit = .init(includeBundleIDs: [RoutingPickerPayload.quiet])
        XCTAssertEqual(model.captureRoutingStatus.kind, .updating)
        model.queuedCaptureEdit = nil
        model.captureRefreshRequired = true
        XCTAssertEqual(model.captureRoutingStatus.kind, .other)
        XCTAssertTrue(model.captureRoutingStatus.text.contains("refresh required"))
        let unsupported = makeModel(try RoutingPickerPayload.snapshot(state: "unsupported"))
        XCTAssertEqual(unsupported.captureRoutingStatus.kind, .other)
        XCTAssertEqual(unsupported.captureRoutingStatus.text, "Selection saved; app filtering unavailable")
    }

    func testHelperGroupedRowIsOneNamedAppAndSelectingItSendsOnlyTheTopLevelIdentity() throws {
        let model = makeModel(try RoutingPickerPayload.snapshot(state: "pending", selected: []))
        let rows = model.captureApps
        XCTAssertEqual(rows.filter { $0.bundleID == RoutingPickerPayload.parent }.count, 1)
        let slack = try XCTUnwrap(rows.first { $0.bundleID == RoutingPickerPayload.parent })
        XCTAssertFalse(rows.contains { $0.bundleID == RoutingPickerPayload.helper }, "Helpers never get their own row")
        XCTAssertEqual(slack.displayName, "Slack")
        XCTAssertEqual(slack.helperBundleIDs, [RoutingPickerPayload.helper])
        XCTAssertEqual(model.captureAppCaption(slack), "Playing audio at last check · includes 1 helper")
        model.selectCaptureApp(slack, selected: true)
        XCTAssertEqual(model.captureIntent.includeBundleIDs, [RoutingPickerPayload.parent])
    }

    func testRowsKeepMissingSelectionsUnknownActivityAndUnavailableApps() throws {
        let model = makeModel(try RoutingPickerPayload.snapshot(
            state: "pending", selected: [RoutingPickerPayload.parent, RoutingPickerPayload.gone]))
        let byID = Dictionary(uniqueKeysWithValues: model.captureApps.compactMap { app in app.bundleID.map { ($0, app) } })
        let gone = try XCTUnwrap(byID[RoutingPickerPayload.gone])
        XCTAssertEqual(gone.displayName, RoutingPickerPayload.gone, "Without a name the row shows its identifier")
        XCTAssertEqual(model.captureAppCaption(gone), "Not running")
        let quiet = try XCTUnwrap(byID[RoutingPickerPayload.quiet])
        XCTAssertEqual(model.captureAppCaption(quiet), "Audio activity unknown")
        XCTAssertEqual(model.captureAppCaption(.init(bundleID: "x", pids: [2], running: true,
                                                      outputActive: false, selectable: true)), "Silent at last check")
        let own = try XCTUnwrap(byID["com.zerodelta.scarecrow.mac"])
        XCTAssertFalse(own.isSelectable)
        XCTAssertEqual(model.selectedCaptureApps(mode: .include).sorted(),
                       [RoutingPickerPayload.gone, RoutingPickerPayload.parent])
        // A remembered missing app can be removed but never manufactures eligibility.
        model.selectCaptureApp(gone, selected: false)
        XCTAssertEqual(model.captureIntent.includeBundleIDs, [RoutingPickerPayload.parent])
    }

    func testActivityIsNeverWordedAsLiveAndTheFreshnessNoteNeedsAnAvailableList() throws {
        let live = makeModel(try RoutingPickerPayload.snapshot(state: "pending"))
        XCTAssertEqual(live.captureInventoryLabel, "Apps playing audio at last check")
        XCTAssertEqual(live.captureInventoryFreshnessNote, "Activity updates when an app starts or quits.")
        for text in [live.captureInventoryLabel, live.captureInventoryFreshnessNote ?? ""]
        where text.lowercased().contains("live") { XCTFail("Implies liveness: \(text)") }
        let stale = makeModel(try RoutingPickerPayload.snapshot(state: "pending", availability: "stale"))
        XCTAssertNil(stale.captureInventoryFreshnessNote)
        XCTAssertTrue(stale.captureInventoryLabel.hasPrefix("App inventory stale"))
        XCTAssertNil(makeModel(nil).captureInventoryFreshnessNote)
    }

    func testEchoDisclosureIsOneShortLine() {
        let text = ScarecrowCaptureControlsModel.routingEchoDisclosure
        XCTAssertEqual(text, "Playback left out of system audio may echo into the microphone.")
        XCTAssertFalse(text.contains("\n"))
        XCTAssertLessThanOrEqual(text.count, 70)
    }
}
