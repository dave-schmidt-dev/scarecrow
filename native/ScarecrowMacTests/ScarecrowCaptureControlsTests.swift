import Foundation
import XCTest
@testable import ScarecrowMac

/// Synthetic 21.1 wire receipts only. No bridge process, GUI host, or audio runtime.
@MainActor
final class ScarecrowCaptureControlsTests: XCTestCase {
    func testTypedEditReachesRealFrameEncoderAsObjectAndInteger() throws {
        let edit = ScarecrowCapturePreferenceEdit(
            routingMode: .include,
            includeBundleIDs: ["test.synthetic.music", "test.synthetic.absent"],
            micGain: .high)
        let data = try ScarecrowBridgeFrameParser.command(
            "capture_preferences_update", payload: edit.payload(expectedRevision: 0), requestID: "fake-edit")
        let actual = try dictionary(data)
        let expected = try XCTUnwrap(fixtures()["typed_edit"] as? [String: Any])
        XCTAssertEqual(actual as NSDictionary, expected as NSDictionary)
        let payload = try XCTUnwrap(actual["payload"] as? [String: Any])
        XCTAssertEqual(ScarecrowCaptureWire.integer(payload["expected_revision"]), 0)
        XCTAssertNil(ScarecrowCaptureWire.boolean(payload["expected_revision"]))
        let changes = try XCTUnwrap(payload["changes"] as? [String: Any])
        XCTAssertEqual(changes["mic_gain"] as? String, "high")
        XCTAssertEqual(changes["include_bundle_ids"] as? [String], ["test.synthetic.music", "test.synthetic.absent"])
    }

    func testFullInitialSnapshotHasOwnerReceiptsAndResponseCorrelation() throws {
        let data = try frame("initial")
        let event = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(data))
        let snapshot = try XCTUnwrap(event.captureSnapshot)
        XCTAssertEqual(event.name, "command_response")
        XCTAssertEqual(event.responseCommand, "capture_snapshot")
        XCTAssertEqual(event.requestID, "fake-read-41")
        XCTAssertEqual(event.success, true)
        XCTAssertNil(event.errorCode)
        XCTAssertEqual(event.state, .recording)
        XCTAssertEqual(event.activeInputID, 7)
        XCTAssertEqual(snapshot.captureGeneration, 41)
        XCTAssertEqual(snapshot.activeDeviceID, 7)
        XCTAssertEqual(snapshot.recording, true)
        XCTAssertEqual(snapshot.paused, false)
        XCTAssertEqual(snapshot.preferences?.schemaVersion, 1)
        XCTAssertEqual(snapshot.preferences?.revision, 0)
        XCTAssertEqual(snapshot.preferences?.routingMode, .all)
        XCTAssertEqual(snapshot.preferences?.micGain, .normal)
        XCTAssertEqual(snapshot.gain?.mic?.desired, 1)
        XCTAssertEqual(snapshot.gain?.mic?.applied, 1)
        XCTAssertEqual(snapshot.mute?.mic?.applied, false)
        XCTAssertEqual(snapshot.inventory?.revision, 1)
        XCTAssertEqual(snapshot.inventory?.generation, 1)
        XCTAssertEqual(snapshot.inventory?.availability, "available")
        XCTAssertEqual(snapshot.inventory?.apps?.first?.pids, [103])
        XCTAssertEqual(snapshot.routing?.state, "unsupported")
        XCTAssertNil(snapshot.routing?.applied)
        XCTAssertEqual(snapshot.routing?.timing?.availability, "unavailable")
        XCTAssertEqual(snapshot.routing?.timing?.unknownReason, "source clock receipts unavailable")
        XCTAssertNil(event.micLevel)
        XCTAssertNil(event.systemLevel)
    }

    func testSuccessfulUpdateKeepsTypedAppliedGainWithoutGrantingRouting() throws {
        let event = try parse(snapshot: "acknowledged_gain", command: "capture_preferences_update", requestID: "fake-edit")
        XCTAssertEqual(event.responseCommand, "capture_preferences_update")
        XCTAssertEqual(event.requestID, "fake-edit")
        XCTAssertEqual(event.success, true)
        XCTAssertEqual(event.captureSnapshot?.preferences?.revision, 1)
        XCTAssertEqual(event.captureSnapshot?.preferences?.micGain, .high)
        XCTAssertEqual(event.captureSnapshot?.gain?.mic?.state, "applied")
        XCTAssertEqual(event.captureSnapshot?.gain?.mic?.applied, 2)
        XCTAssertEqual(event.captureSnapshot?.routing?.desired?.routingMode, .include)
        XCTAssertEqual(event.captureSnapshot?.routing?.state, "unsupported")
        XCTAssertNil(event.captureSnapshot?.routing?.applied)
        XCTAssertTrue(event.capabilities.isEmpty)
    }

    func testRejectedReplyPreservesCommandRequestAndError() throws {
        let data = try frame("rejection")
        let event = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(data))
        XCTAssertEqual(event.name, "command_error")
        XCTAssertEqual(event.responseCommand, "capture_snapshot")
        XCTAssertEqual(event.requestID, "fake-edit-41")
        XCTAssertEqual(event.success, false)
        XCTAssertEqual(event.errorCode, "stale")
        XCTAssertEqual(event.text, "stale preferences revision")
        XCTAssertNil(event.captureSnapshot)
        let response = try XCTUnwrap(ScarecrowBridgeFrameParser.response(from: data))
        XCTAssertEqual(response.requestID, event.requestID)
        XCTAssertEqual(response.succeeded, false)
        XCTAssertEqual(response.errorCode, "stale")
        var update = try dictionary(data)
        update["command"] = "capture_preferences_update"
        let rejectedUpdate = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(encode(update)))
        XCTAssertEqual(rejectedUpdate.responseCommand, "capture_preferences_update")
        XCTAssertEqual(rejectedUpdate.requestID, "fake-edit-41")
        XCTAssertEqual(rejectedUpdate.errorCode, "stale")
        XCTAssertNil(rejectedUpdate.captureSnapshot)
    }

    func testPendingFixtureAndNullAppliedRemainDistinctFromDesired() throws {
        let pending = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(frame("unknown_apply")))
        XCTAssertEqual(pending.requestID, "fake-read-unknown")
        XCTAssertEqual(pending.captureSnapshot?.gain?.mic?.state, "pending")
        XCTAssertEqual(pending.captureSnapshot?.gain?.mic?.desired, 2)
        XCTAssertEqual(pending.captureSnapshot?.gain?.mic?.applied, 1)
        let nulls = try parsePayloadJSON(#"{"capture_generation":null,"active_device_id":null,"gain":{"mic":{"state":"pending","desired":2.0,"applied":null,"error":null}},"mute":{"mic":{"state":"pending","desired":true,"applied":null,"error":null}},"routing":{"desired":{"routing_mode":"include","include_bundle_ids":["test.synthetic.absent"],"exclude_bundle_ids":[]},"applied":null,"state":"unsupported","error":"routing capability receipts unavailable","timing":null}}"#)
        XCTAssertNil(nulls.captureSnapshot?.captureGeneration)
        XCTAssertNil(nulls.activeInputID)
        XCTAssertNil(nulls.captureSnapshot?.activeDeviceID)
        XCTAssertNil(nulls.captureSnapshot?.gain?.mic?.applied)
        XCTAssertNil(nulls.captureSnapshot?.mute?.mic?.applied)
        XCTAssertNil(nulls.captureSnapshot?.routing?.applied)
        XCTAssertNil(nulls.captureSnapshot?.routing?.timing)
        XCTAssertEqual(nulls.captureSnapshot?.gain?.mic?.desired, 2)
        XCTAssertEqual(nulls.captureSnapshot?.mute?.mic?.desired, true)
    }

    func testEveryFullSnapshotRoundTripsThroughActualFrameParser() throws {
        let snapshots = try XCTUnwrap(fixtures()["snapshots"] as? [String: [String: Any]])
        XCTAssertEqual(snapshots.count, 5)
        for (name, original) in snapshots {
            let event = try parse(snapshot: name)
            let snapshot = try XCTUnwrap(event.captureSnapshot)
            let encoded = try JSONEncoder().encode(snapshot)
            let second = try parsePayloadJSON(String(decoding: encoded, as: UTF8.self))
            XCTAssertEqual(second.captureSnapshot, snapshot, name)
            // Compare all original fields, independently of Equatable; absent encoded null is unknown.
            try assertWireFields(original, in: dictionary(encoded), path: name)
        }
        let stale = try parse(snapshot: "stale_inventory")
        XCTAssertEqual(stale.captureSnapshot?.inventory?.availability, "stale")
        XCTAssertEqual(stale.captureSnapshot?.inventory?.error, "app inventory changed; refresh required")
    }

    func testNewAndLateGenerationsAreRetainedAsEvidenceWithoutWireOwnerPolicy() throws {
        let fresh = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(frame("new_generation")))
        let late = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(frame("late_old_generation")))
        XCTAssertEqual(fresh.requestID, "fake-read-42")
        XCTAssertEqual(fresh.captureSnapshot?.captureGeneration, 42)
        XCTAssertEqual(fresh.captureSnapshot?.preferences?.revision, 2)
        XCTAssertEqual(fresh.captureSnapshot?.activeDeviceID, 8)
        XCTAssertEqual(fresh.captureSnapshot?.gain?.mic?.applied, 0.5)
        XCTAssertEqual(late.requestID, "fake-read-old")
        XCTAssertEqual(late.captureSnapshot?.captureGeneration, 41)
        XCTAssertEqual(late.captureSnapshot?.gain?.mic?.applied, 2)
    }

    func testRememberedMissingAndSelfRowsDoNotBecomeRoutingSupport() throws {
        let snapshot = try XCTUnwrap(parse(snapshot: "pending_edit").captureSnapshot)
        let rows = snapshot.selectionApps
        XCTAssertEqual(rows.map(\.bundleID), ["com.zerodelta.scarecrow.mac", "test.synthetic.meeting",
                                             "test.synthetic.music", "test.synthetic.absent"])
        let selfRow = try XCTUnwrap(rows.first)
        XCTAssertEqual(selfRow.selectable, false)
        XCTAssertFalse(selfRow.isSelectable)
        let absent = try XCTUnwrap(rows.last)
        XCTAssertEqual(absent.running, false)
        XCTAssertNil(absent.selectable)
        XCTAssertNil(absent.outputActive)
        XCTAssertNil(absent.pids)
        XCTAssertFalse(absent.isSelectable)
        XCTAssertEqual(snapshot.preferences?.includeBundleIDs, ["test.synthetic.absent", "test.synthetic.music"])
        XCTAssertEqual(snapshot.routing?.state, "unsupported")
        XCTAssertNil(snapshot.routing?.applied)
        let forgedSelf = try parsePayloadJSON(#"{"inventory":{"apps":[{"bundle_id":"com.zerodelta.scarecrow.mac","selectable":true}]}}"#)
        XCTAssertFalse(try XCTUnwrap(forgedSelf.captureSnapshot?.selectionApps.first).isSelectable)
    }

    func testOlderCapabilitiesAndMissingCaptureFieldsAreUnavailable() throws {
        let hello = try frame("older_peer")
        XCTAssertTrue(ScarecrowBridgeFrameParser.validatesHelloAcknowledgement(hello))
        let capabilities = ScarecrowBridgeFrameParser.capabilities(fromHelloAcknowledgement: hello)
        XCTAssertEqual(capabilities, ["input_devices", "switch_input", "mute", "gain"])
        XCTAssertFalse(capabilities.contains("capture_snapshot"))
        XCTAssertFalse(capabilities.contains("capture_preferences_update"))
        XCTAssertNil(try ScarecrowBridgeFrameParser.parse(hello))
        XCTAssertNil(try parsePayloadJSON("{}").captureSnapshot)
        let partial = try parsePayloadJSON(#"{"recording":true}"#)
        XCTAssertNil(partial.captureSnapshot?.preferences)
        XCTAssertNil(partial.captureSnapshot?.inventory)
        XCTAssertNil(partial.captureSnapshot?.gain)
        XCTAssertNil(partial.captureSnapshot?.mute)
        XCTAssertNil(partial.captureSnapshot?.routing)
        XCTAssertNil(partial.captureSnapshot?.paused)
        XCTAssertNil(partial.captureSnapshot?.captureGeneration)
        XCTAssertTrue(partial.capabilities.isEmpty)
        XCTAssertNil(try parsePayloadJSON(#"{"unknown_snapshot_format":22}"#).captureSnapshot)
        let malformedHello = Data(#"{"protocol":"scarecrow.native.bridge","version":1,"type":"hello_ack","capabilities":[true,"capture_snapshot"]}"#.utf8)
        XCTAssertFalse(ScarecrowBridgeFrameParser.validatesHelloAcknowledgement(malformedHello))
        XCTAssertTrue(ScarecrowBridgeFrameParser.capabilities(fromHelloAcknowledgement: malformedHello).isEmpty)
    }

    func testFixedMalformedSnapshotFieldsCannotBecomeAppliedEvidence() throws {
        let invalid = [
            #"{"preferences":{"schema_version":2}}"#,
            #"{"preferences":{"revision":true}}"#,
            #"{"preferences":{"revision":0.5}}"#,
            #"{"preferences":{"mic_gain":2}}"#,
            #"{"preferences":{"sys_gain":"maximum"}}"#,
            #"{"preferences":{"routing_mode":false}}"#,
            #"{"preferences":{"include_bundle_ids":[17]}}"#,
            #"{"preferences":{"exclude_bundle_ids":"test.synthetic.music"}}"#,
            #"{"capture_generation":false}"#,
            #"{"capture_generation":41.5}"#,
            #"{"active_device_id":true}"#,
            #"{"active_device_id":7.5}"#,
            #"{"recording":1}"#,
            #"{"paused":"false"}"#,
            #"{"inventory":{"revision":true}}"#,
            #"{"inventory":{"generation":1.5}}"#,
            #"{"inventory":{"apps":{}}}"#,
            #"{"inventory":{"apps":[{"bundle_id":"test","pids":[true]}]}}"#,
            #"{"inventory":{"apps":[{"bundle_id":"test","running":1}]}}"#,
            #"{"inventory":{"apps":[{"bundle_id":"test","output_active":"yes"}]}}"#,
            #"{"inventory":{"apps":[{"bundle_id":"test","selectable":1}]}}"#,
            #"{"mute":{"mic":{"state":"applied","applied":1}}}"#,
            #"{"gain":{"mic":{"state":"applied","applied":true}}}"#,
            #"{"gain":{"mic":{"desired":"high"}}}"#,
            #"{"gain":{"mic":{"applied":1.5}}}"#,
            #"{"gain":{"sys":{"desired":1e999}}}"#,
            #"{"gain":{"mic":{"desired":NaN}}}"#,
            #"{"routing":{"applied":{},"state":"applied"}}"#,
            #"{"routing":{"timing":{"availability":"available"}}}"#,
        ]
        for payload in invalid {
            XCTAssertThrowsError(try parsePayloadJSON(payload), payload)
        }
    }

    func testMalformedEnvelopeRejectsSnapshotWithoutLosingLegacyParsing() throws {
        for value in ["true", "1.5"] {
            let data = Data("{\"protocol\":\"scarecrow.native.bridge\",\"version\":\(value),\"type\":\"response\",\"command\":\"capture_snapshot\",\"request_id\":\"bad\",\"ok\":true,\"payload\":{\"recording\":true}}".utf8)
            XCTAssertThrowsError(try ScarecrowBridgeFrameParser.parse(data))
        }
        var object = try dictionary(frame("initial"))
        for bad in ["true" as Any, 1 as Any, NSNull() as Any] {
            object["ok"] = bad
            XCTAssertThrowsError(try ScarecrowBridgeFrameParser.parse(encode(object)))
        }
        object = try dictionary(frame("initial"))
        object["payload"] = []
        XCTAssertThrowsError(try ScarecrowBridgeFrameParser.parse(encode(object)))
        object["payload"] = NSNull()
        XCTAssertNil(try ScarecrowBridgeFrameParser.parse(encode(object))?.captureSnapshot)
    }

    func testInvalidUpdateRevisionAndChangesNeverLeaveAsStrings() throws {
        let valid = #"{"mic_gain":"high"}"#
        for revision in ["true", "false", "0.5", "1.0", "NaN", "-1", "", "999999999999999999999999999999999999"] {
            XCTAssertThrowsError(try ScarecrowBridgeFrameParser.command(
                "capture_preferences_update", payload: ["expected_revision": revision, "changes": valid], requestID: "bad"))
        }
        let invalidChanges = ["[]", "null", "{}", "true", "not-json", #"{"mic_gain":2}"#,
                              #"{"mic_gain":"NaN"}"#, #"{"mic_gain":NaN}"#, #"{"mic_gain":null}"#,
                              #"{"include_bundle_ids":[false]}"#, #"{"exclude_bundle_ids":{}}"#,
                              #"{"routing_mode":"enabled"}"#, #"{"recording":true}"#]
        for changes in invalidChanges {
            XCTAssertThrowsError(try ScarecrowBridgeFrameParser.command(
                "capture_preferences_update", payload: ["expected_revision": "0", "changes": changes], requestID: "bad"), changes)
        }
        XCTAssertThrowsError(try ScarecrowBridgeFrameParser.command(
            "capture_preferences_update", payload: ["changes": valid], requestID: "bad"))
        XCTAssertThrowsError(try ScarecrowCapturePreferenceEdit(micGain: .low).payload(expectedRevision: -1))
        XCTAssertThrowsError(try ScarecrowCapturePreferenceEdit().payload(expectedRevision: 0))
        XCTAssertThrowsError(try ScarecrowBridgeFrameParser.command(
            "capture_preferences_update",
            payload: ["expected_revision": "0", "changes": String(repeating: " ", count: 256 * 1024 + 1)], requestID: "bad"))
    }

    func testLegacyDeviceMuteGainAnnotationAndDocumentBehaviorRemains() throws {
        let mute = try dictionary(ScarecrowBridgeFrameParser.command("mute", payload: ["muted": "true"], requestID: "mute"))
        XCTAssertEqual((mute["payload"] as? [String: Any])?["muted"] as? Bool, true)
        let device = try dictionary(ScarecrowBridgeFrameParser.command("switch_input", payload: ["device_id": "7"], requestID: "device"))
        XCTAssertEqual((device["payload"] as? [String: Any])?["device_id"] as? Int, 7)
        let gain = try dictionary(ScarecrowBridgeFrameParser.command("gain", payload: ["value": "2.0"], requestID: "gain"))
        XCTAssertEqual((gain["payload"] as? [String: Any])?["value"] as? String, "2.0")
        let inputs = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(#"{"type":"response","command":"input_devices","request_id":"input","ok":true,"payload":{"devices":[{"id":7,"name":"Synthetic mic"}],"active_device_id":7}}"#.utf8)))
        XCTAssertEqual(inputs.name, "input_devices")
        XCTAssertEqual(inputs.inputDevices.first?.id, 7)
        XCTAssertEqual(inputs.activeInputID, 7)
        XCTAssertNil(inputs.captureSnapshot)
        let annotations = try XCTUnwrap(ScarecrowBridgeFrameParser.parse(Data(#"{"type":"response","command":"annotations","ok":true,"payload":{"annotations":[{"annotation_id":"a1","command":"note","text":"Synthetic","elapsed":3,"source":"mic"}],"revision":2,"session_id":"s1"}}"#.utf8)))
        XCTAssertEqual(annotations.name, "annotation_snapshot")
        XCTAssertEqual(annotations.annotations?.first?.text, "Synthetic")
        XCTAssertEqual(annotations.annotationRevision, 2)
        let document = Data(#"{"protocol":"scarecrow.native.bridge","version":1,"type":"response","command":"recording_document","request_id":"doc","ok":true,"state":"recording","payload":{}}"#.utf8)
        XCTAssertNil(try ScarecrowBridgeFrameParser.parse(document))
        XCTAssertEqual(try ScarecrowBridgeFrameParser.parseDocumentResponse(document)?.command, "recording_document")
        XCTAssertFalse(ScarecrowBridgeFrameParser.isDocumentReply(try dictionary(frame("initial"))))
    }

    func testVMEditKeepsAppliedInputMetersAndGainOwnerDerived() async throws {
        let bridge = CaptureFakeBridge(); let model = CaptureFakeBridge.model(bridge)
        try await bridge.hydrate(model)
        model.telemetry.update(micLevel: 0.3, systemLevel: 0.2, elapsed: nil, wordCount: nil)
        model.editCapturePreferences(.init(routingMode: .include, includeBundleIDs: ["test.synthetic.absent"], micGain: .high))
        await bridge.dispatched(1)
        XCTAssertEqual(bridge.calls[1].payload["expected_revision"], "0")
        let data = try ScarecrowBridgeFrameParser.command(bridge.calls[1].name, payload: bridge.calls[1].payload, requestID: "edit")
        let payload = try XCTUnwrap(dictionary(data)["payload"] as? [String: Any])
        XCTAssertEqual(ScarecrowCaptureWire.integer(payload["expected_revision"]), 0)
        XCTAssertNotNil(payload["changes"] as? [String: Any])
        XCTAssertEqual(model.desiredGain(source: "mic"), .high)
        XCTAssertEqual(model.appliedMicGain, 1); XCTAssertEqual(model.selectedInputID, 7)
        XCTAssertEqual(model.micLevel, 0.3)
        bridge.reply(try CaptureFakeBridge.snapshot(revision: 1, gain: "high", applied: nil), command: "capture_preferences_update", id: "current-edit")
        bridge.reply(try CaptureFakeBridge.snapshot(revision: 1, gain: "high", applied: 2), command: "capture_preferences_update", id: "unrelated-late-edit", state: .error)
        bridge.finish(1); await bridge.dispatched(2)
        XCTAssertEqual(bridge.calls[2].name, "capture_snapshot")
        XCTAssertEqual(model.appliedMicGain, 1); XCTAssertEqual(model.runtimeState, .recording)
        bridge.reply(try CaptureFakeBridge.snapshot(revision: 1, gain: "high", applied: nil), command: "capture_snapshot")
        bridge.finish(2); await model.automaticMetadataRefreshTask?.value
        XCTAssertNil(model.appliedMicGain); XCTAssertNil(model.captureSnapshot?.routing?.applied)
        XCTAssertEqual(model.micLevel, 0.3)
    }

    func testVMRejectedEditRefreshesBeforeLatestIntentRebase() async throws {
        let failures: [ScarecrowBridgeClientError] = [
            .commandFailed("stale"), .commandFailed("BUSY"), .commandFailed("capture_failure"), .responseTimeout]
        for failure in failures {
        let bridge = CaptureFakeBridge(); let model = CaptureFakeBridge.model(bridge)
        try await bridge.hydrate(model)
        model.setGain(source: "mic", preset: "low"); await bridge.dispatched(1)
        model.setGain(source: "mic", preset: "high")
        bridge.reply(nil, command: "capture_preferences_update", ok: false, state: .error)
        bridge.finish(1, error: failure)
        await bridge.dispatched(2)
        XCTAssertEqual(bridge.calls[2].name, "capture_snapshot")
        XCTAssertEqual(model.runtimeState, .recording); XCTAssertEqual(model.appliedMicGain, 1)
        bridge.reply(try CaptureFakeBridge.snapshot(revision: 3), command: "capture_snapshot")
        bridge.finish(2); await bridge.dispatched(3)
        XCTAssertEqual(bridge.calls[3].payload["expected_revision"], "3")
        XCTAssertTrue(bridge.calls[3].payload["changes"]?.contains("high") == true)
        bridge.reply(try CaptureFakeBridge.snapshot(revision: 4, gain: "high", applied: 2), command: "capture_preferences_update")
        bridge.finish(3); await model.automaticMetadataRefreshTask?.value
        XCTAssertEqual(bridge.calls.count, 4)
        }
    }

    func testVMReconnectAbandonsOldContinuationAndEarlyReply() async throws {
        let bridge = CaptureFakeBridge(); let model = CaptureFakeBridge.model(bridge)
        try await bridge.hydrate(model)
        model.setGain(source: "mic", preset: "high"); await bridge.dispatched(1)
        bridge.disconnect()
        bridge.onConnectionState?(.connected)
        // The existing reader still owns the suspended send until it is acknowledged.
        bridge.reply(try CaptureFakeBridge.snapshot(revision: 1, gain: "high", applied: 2), command: "capture_preferences_update", state: .error)
        bridge.finish(1, error: ScarecrowBridgeClientError.commandFailed("late failure"))
        await bridge.dispatched(2)
        bridge.reply(try CaptureFakeBridge.snapshot(revision: 2, generation: 42, gain: "low", applied: 0.5, device: 8), command: "capture_snapshot")
        bridge.finish(2); await model.automaticMetadataRefreshTask?.value
        XCTAssertEqual(model.appliedMicGain, 0.5); XCTAssertEqual(model.selectedInputID, 8)
        bridge.reply(try CaptureFakeBridge.snapshot(revision: 1, gain: "high", applied: 2), command: "capture_preferences_update", state: .error)
        XCTAssertEqual(model.appliedMicGain, 0.5); XCTAssertEqual(model.runtimeState, .recording)
        XCTAssertNil(model.queuedCaptureEdit); XCTAssertEqual(bridge.calls.count, 3)
        model.setMuted(source: "mic", muted: true); await bridge.dispatched(3)
        model.resetSessionTelemetry()
        model.requestCaptureSnapshot(); await bridge.dispatched(4)
        bridge.reply(try CaptureFakeBridge.snapshot(revision: 2, generation: 43, gain: "low", applied: 0.5, device: 9), command: "capture_snapshot")
        bridge.finish(4); await model.automaticMetadataRefreshTask?.value
        bridge.reply(nil, command: "mute", ok: false, state: .error)
        bridge.finish(3, error: ScarecrowBridgeClientError.commandFailed("old mute failure"))
        await bridge.completed(3)
        XCTAssertEqual(model.selectedInputID, 9); XCTAssertEqual(model.appliedMicGain, 0.5)
        XCTAssertFalse(model.micMuted); XCTAssertEqual(model.runtimeState, .recording)
        XCTAssertNil(model.captureNotice); XCTAssertEqual(bridge.calls.count, 5)

    }

    func testVMStaleGenerationRevisionAndUnknownGenerationCannotRepaint() async throws {
        let bridge = CaptureFakeBridge(); let model = CaptureFakeBridge.model(bridge)
        try await bridge.hydrate(model)
        model.requestCaptureSnapshot(); await bridge.dispatched(1)
        bridge.reply(try CaptureFakeBridge.snapshot(revision: 2, generation: 42, gain: "low", applied: 0.5, device: 8), command: "capture_snapshot")
        bridge.finish(1); await model.automaticMetadataRefreshTask?.value
        model.requestCaptureSnapshot(); await bridge.dispatched(2)
        bridge.reply(try CaptureFakeBridge.snapshot(revision: 1, generation: 41, gain: "high", applied: 2), command: "capture_snapshot", state: .error)
        bridge.finish(2); await model.automaticMetadataRefreshTask?.value
        XCTAssertEqual(model.captureSnapshot?.captureGeneration, 42); XCTAssertEqual(model.selectedInputID, 8)
        XCTAssertEqual(model.runtimeState, .recording)
        for (index, revision, inventory) in [(3, 1, 1), (4, 2, 0)] {
            model.requestCaptureSnapshot(); await bridge.dispatched(index)
            bridge.reply(try CaptureFakeBridge.snapshot(revision: revision, generation: 42, inventoryRevision: inventory), command: "capture_snapshot", state: .error)
            bridge.finish(index); await model.automaticMetadataRefreshTask?.value
            XCTAssertEqual(model.captureSnapshot?.preferences?.revision, 2)
            XCTAssertEqual(model.selectedInputID, 8); XCTAssertEqual(model.runtimeState, .recording)
        }
        model.requestCaptureSnapshot(); await bridge.dispatched(5)
        bridge.reply(try CaptureFakeBridge.snapshot(revision: 2, generation: nil, applied: nil), command: "capture_snapshot")
        bridge.finish(5); await model.automaticMetadataRefreshTask?.value
        XCTAssertNil(model.captureSnapshot?.captureGeneration); XCTAssertNil(model.appliedMicGain)
        model.requestCaptureSnapshot(); await bridge.dispatched(6)
        bridge.reply(try CaptureFakeBridge.snapshot(revision: 2, generation: 41), command: "capture_snapshot")
        bridge.finish(6); await model.automaticMetadataRefreshTask?.value
        XCTAssertNil(model.captureSnapshot?.captureGeneration)
        XCTAssertEqual(model.captureGenerationFloor, 42)
        bridge.onEvent?(.init(name: "levels", state: nil, text: nil, source: nil,
                             micLevel: 0.6, systemLevel: 0.4, elapsed: nil, decision: nil))
        XCTAssertEqual(model.micLevel, 0.6); XCTAssertEqual(model.systemLevel, 0.4)
    }

    func testVMGainCoalescesExactlyLatestDetentAtAcknowledgedRevision() async throws {
        let bridge = CaptureFakeBridge(); let model = CaptureFakeBridge.model(bridge)
        try await bridge.hydrate(model)
        model.setGain(source: "mic", preset: "low"); await bridge.dispatched(1)
        model.setGain(source: "mic", preset: "normal"); model.setGain(source: "mic", preset: "high")
        bridge.reply(try CaptureFakeBridge.snapshot(revision: 1, gain: "low", applied: 0.5), command: "capture_preferences_update")
        bridge.finish(1); await bridge.dispatched(2)
        XCTAssertEqual(bridge.calls[2].payload["expected_revision"], "1")
        XCTAssertEqual(bridge.calls[2].payload["changes"], #"{"mic_gain":"high"}"#)
        bridge.reply(try CaptureFakeBridge.snapshot(revision: 2, gain: "high", applied: 2), command: "capture_preferences_update")
        bridge.finish(2); await model.automaticMetadataRefreshTask?.value
        XCTAssertEqual(bridge.calls.map(\.name), ["capture_snapshot", "capture_preferences_update", "capture_preferences_update"])
        XCTAssertEqual(model.appliedMicGain, 2)
        model.setGain(source: "mic", preset: "low"); await bridge.dispatched(3)
        model.setGain(source: "mic", preset: "high")
        bridge.reply(try CaptureFakeBridge.snapshot(revision: 3, generation: 42, gain: "low", applied: 0.5), command: "capture_preferences_update")
        bridge.finish(3); await model.automaticMetadataRefreshTask?.value
        XCTAssertNil(model.queuedCaptureEdit); XCTAssertEqual(bridge.calls.count, 4)
        XCTAssertEqual(model.captureSnapshot?.captureGeneration, 42)

    }

    func testVMLegacyAndRememberedSelectionsStayCapabilityLimited() async throws {
        let bridge = CaptureFakeBridge(); let model = CaptureFakeBridge.model(bridge)
        try await bridge.hydrate(model)
        XCTAssertEqual(model.desiredRoutingMode, .all); XCTAssertEqual(bridge.calls.count, 1)
        model.selectRoutingMode(.include); await bridge.dispatched(1)
        model.selectRoutingMode(.exclude); model.selectRoutingMode(.include)
        XCTAssertEqual(model.selectedCaptureApps(mode: .include), ["test.synthetic.absent"])
        XCTAssertEqual(model.selectedCaptureApps(mode: .exclude), [])
        XCTAssertEqual(model.captureApps.last?.bundleID, "test.synthetic.absent")
        XCTAssertFalse(try XCTUnwrap(model.captureApps.first).isSelectable)
        bridge.reply(try CaptureFakeBridge.snapshot(revision: 1), command: "capture_preferences_update")
        bridge.finish(1); await bridge.dispatched(2)
        bridge.reply(try CaptureFakeBridge.snapshot(revision: 2), command: "capture_preferences_update")
        bridge.finish(2); await model.automaticMetadataRefreshTask?.value
        model.resetCaptureControls(); model.capabilities = ["input_devices", "switch_input", "mute", "gain"]
        model.editCapturePreferences(.init(micGain: .high))
        XCTAssertFalse(model.canEditCapturePreferences); XCTAssertNil(model.queuedCaptureEdit)
        model.setMuted(source: "mic", muted: true); await bridge.dispatched(3)
        XCTAssertEqual(bridge.calls[3].name, "mute"); XCTAssertFalse(model.micMuted)
        bridge.finish(3); await bridge.completed(3)
        // Acknowledgment alone grants no applied mute receipt.
        XCTAssertNil(model.captureSnapshot)
        model.capabilities = ["capture_snapshot", "capture_preferences_update"]
        model.captureSnapshot = try JSONDecoder().decode(ScarecrowCaptureSnapshot.self, from: Data("{}".utf8))
        model.selectRoutingMode(.include)
        XCTAssertFalse(model.canEditCapturePreferences); XCTAssertNil(model.queuedCaptureEdit)
        XCTAssertEqual(bridge.calls.count, 4)
    }

    func testINV3HeldRealStopResponseLeavesMainActorResponsiveAndFailureVisible() async throws {
        let transport = CaptureOriginTransport()
        let child = CaptureOriginChild()
        let dependencies = ScarecrowBridgeLifecycleDependencies(
            isExecutable: { _ in true }, endpointExists: { _ in true },
            launch: { _, _, _, _ in child }, connect: { _ in transport },
            sleep: { _ in await Task.yield() })
        let client = ScarecrowBridgeClient(
            socketPath: "/synthetic-unused.sock", bridgeCommand: ["synthetic"],
            environment: [:], maximumRestarts: 0, heartbeatInterval: 3600,
            ownerToken: "synthetic", dependencies: dependencies)
        defer { client.disconnect(); transport.close() }
        let connected = expectation(description: "actual client hello acknowledged")
        client.onConnectionState = { if $0 == .connected { connected.fulfill() } }
        await client.connect()
        await fulfillment(of: [connected], timeout: 2)
        let model = ScarecrowLocalRecorderViewModel(
            bridge: client, microphonePermission: CaptureFakePermission())
        model.connectionState = .connected
        model.runtimeState = .recording
        let written = expectation(description: "actual Stop frame written")
        transport.onCommand = { if $0["command"] as? String == "stop" { written.fulfill() } }
        let failed = expectation(description: "actual failed Stop waiter resumes")
        var succeeded = false
        model.command("stop", onFailure: { failed.fulfill() }, onSuccess: { succeeded = true })
        await fulfillment(of: [written], timeout: 2)
        let stop = try XCTUnwrap(transport.commands.first)
        let requestID = try XCTUnwrap(stop["request_id"] as? String)
        XCTAssertEqual(transport.commands.count, 1)
        let progressed = expectation(description: "MainActor advances while Stop response held")
        Task { @MainActor in
            model.telemetry.update(micLevel: 0.7, systemLevel: 0.2, elapsed: nil, wordCount: nil)
            progressed.fulfill()
        }
        await fulfillment(of: [progressed], timeout: 0.5)
        XCTAssertEqual(model.micLevel, 0.7)
        XCTAssertEqual(model.runtimeState, .recording)
        XCTAssertNil(model.errorMessage)
        XCTAssertFalse(succeeded)
        // Release only the external response boundary. Real reader/parser/awaiter
        // and VM command completion must expose the Python proof's failure shape.
        transport.deliver(try encode([
            "protocol": "scarecrow.native.bridge", "version": 1,
            "type": "response", "command": "stop", "request_id": requestID,
            "ok": false, "state": "error", "payload": [:],
            "error_code": "capture_failure", "error": "synthetic INV3 source close failure"]))
        await fulfillment(of: [failed], timeout: 2)
        XCTAssertFalse(succeeded)
        XCTAssertEqual(model.errorMessage, "synthetic INV3 source close failure")
        XCTAssertEqual(transport.commands.count, 1)
    }

    func testUnmatchedRealClientFrameCannotPoisonFreshAcknowledgedRead() async throws {
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        try await bridge.hydrate(model)
        model.requestCaptureSnapshot()
        await bridge.dispatched(1)
        bridge.reply(try CaptureFakeBridge.snapshot(revision: 0, generation: 41, gain: "low", applied: 0.5, device: 8),
                     command: "capture_snapshot", id: "actual-fresh-fixture")

        // A real client with no matching awaiter receives an old unseen frame.
        // Its parser must not publish it into another pending VM command.
        let client = ScarecrowBridgeClient(socketPath: "/synthetic-unused.sock", bridgeCommand: [],
                                          environment: [:], maximumRestarts: 0, ownerToken: "synthetic")
        var delivered = 0
        client.onEvent = { event in delivered += 1; bridge.onEvent?(event) }
        let old = try CaptureFakeBridge.snapshot(revision: 0, generation: 41, gain: "high", applied: 2, device: 7)
        let payload = try JSONSerialization.jsonObject(with: JSONEncoder().encode(old))
        let frame = try JSONSerialization.data(withJSONObject: [
            "protocol": "scarecrow.native.bridge", "version": 1, "type": "response",
            "command": "capture_snapshot", "request_id": "old-unseen-fixture",
            "ok": true, "state": "recording", "payload": payload])
        _ = try client.consume(frame)
        // Always release the deterministic held completion before assertions.
        bridge.finish(1)
        await model.automaticMetadataRefreshTask?.value
        XCTAssertFalse(model.captureRefreshRequired, "Unmatched frame poisoned a valid fresh acknowledged read")
        XCTAssertEqual(delivered, 0, "The real awaiter had no matching request ID")
        XCTAssertEqual(model.selectedInputID, 8, "Unmatched reply replaced the staged owner input")
        XCTAssertEqual(model.appliedMicGain, 0.5, "Unmatched reply replaced the staged owner gain")
    }

    func testRealClientSuppressesOnlyUnownedCaptureReplies() throws {
        let client = ScarecrowBridgeClient(socketPath: "/synthetic-unused.sock", bridgeCommand: [], environment: [:])
        var events: [ScarecrowBridgeEvent] = []
        client.onEvent = { events.append($0) }
        for command in ["capture_snapshot", "capture_preferences_update"] {
            var object = try dictionary(frame("initial"))
            object["command"] = command
            object["request_id"] = UUID().uuidString
            XCTAssertTrue(try client.consume(encode(object)))
            object["ok"] = false
            object["error"] = "synthetic rejection"
            XCTAssertTrue(try client.consume(encode(object)))
        }
        XCTAssertTrue(events.isEmpty)
        for command in ["inputs", "mute", "gain"] {
            var object = try dictionary(frame("initial"))
            object["command"] = command
            XCTAssertTrue(try client.consume(encode(object)))
        }
        XCTAssertEqual(events.map(\.responseCommand), ["inputs", "mute", "gain"])
    }

    func testMatchingRealSendCompletesAndRejectedUpdateRequiresReadback() async throws {
        let transport = CaptureOriginTransport()
        let child = CaptureOriginChild()
        let dependencies = ScarecrowBridgeLifecycleDependencies(
            isExecutable: { _ in true }, endpointExists: { _ in true },
            launch: { _, _, _, _ in child }, connect: { _ in transport }, sleep: { _ in await Task.yield() })
        let client = ScarecrowBridgeClient(socketPath: "/synthetic-unused.sock", bridgeCommand: ["synthetic"],
            environment: [:], maximumRestarts: 0, heartbeatInterval: 3600, responseTimeout: 0.5,
            ownerToken: "synthetic", dependencies: dependencies)
        defer { client.disconnect(); transport.close() }
        let connected = expectation(description: "synthetic hello acknowledged")
        client.onConnectionState = { if $0 == .connected { connected.fulfill() } }
        await client.connect()
        await fulfillment(of: [connected], timeout: 2)
        let model = ScarecrowLocalRecorderViewModel(bridge: client, microphonePermission: CaptureFakePermission())
        model.connectionState = .connected
        model.runtimeState = .recording
        model.capabilities = ["capture_snapshot", "capture_preferences_update"]
        model.inputDevices = [.init(id: 7, name: "Synthetic microphone"), .init(id: 8, name: "Synthetic alternate")]
        model.hasLoadedInputDevices = true
        var delivered: [ScarecrowBridgeEvent] = []
        let modelEvent = client.onEvent
        client.onEvent = { delivered.append($0); modelEvent?($0) }

        model.pendingCaptureRead = true
        let readWritten = expectation(description: "real snapshot send")
        transport.onCommand = { _ in readWritten.fulfill() }
        let read = Task { await model.drainCaptureCommand() }
        await fulfillment(of: [readWritten], timeout: 2)
        let request = try XCTUnwrap(transport.commands.last)
        let readID = try XCTUnwrap(request["request_id"] as? String)
        // Same command with a fresh but unowned UUID cannot resolve or publish.
        var old = try dictionary(frame("late_old_generation"))
        old["request_id"] = UUID().uuidString
        try client.consume(encode(old))
        XCTAssertTrue(delivered.isEmpty)
        var fresh = try dictionary(frame("new_generation"))
        fresh["request_id"] = readID
        try client.consume(encode(fresh))
        let didRead = await read.value
        XCTAssertTrue(didRead)
        XCTAssertEqual(delivered.map(\.requestID), [readID])
        XCTAssertFalse(model.captureRefreshRequired)
        XCTAssertEqual(model.selectedInputID, 8)
        XCTAssertEqual(model.appliedMicGain, 0.5)
        // Duplicate owned UUID is no longer owned after completion.
        try client.consume(encode(fresh))
        XCTAssertEqual(delivered.count, 1)

        model.queuedCaptureEdit = .init(micGain: .high)
        let updateWritten = expectation(description: "real update send")
        transport.onCommand = { _ in updateWritten.fulfill() }
        let update = Task { await model.drainCaptureCommand() }
        await fulfillment(of: [updateWritten], timeout: 2)
        let updateRequest = try XCTUnwrap(transport.commands.last)
        XCTAssertEqual(updateRequest["command"] as? String, "capture_preferences_update")
        let updateID = try XCTUnwrap(updateRequest["request_id"] as? String)
        var rejection = try dictionary(frame("rejection"))
        rejection["command"] = "capture_preferences_update"
        rejection["request_id"] = updateID
        try client.consume(encode(rejection))
        let didUpdate = await update.value
        XCTAssertTrue(didUpdate)
        XCTAssertEqual(delivered.last?.requestID, updateID)
        XCTAssertEqual(delivered.last?.success, false)
        XCTAssertTrue(model.captureRefreshRequired)
        XCTAssertTrue(model.pendingCaptureRead)
        XCTAssertEqual(model.appliedMicGain, 0.5)
        XCTAssertEqual(model.captureNotice, "Audio request failed; applied state requires fresh readback")

        let readbackWritten = expectation(description: "rejection fresh readback")
        transport.onCommand = { _ in readbackWritten.fulfill() }
        let readback = Task { await model.drainCaptureCommand() }
        await fulfillment(of: [readbackWritten], timeout: 2)
        let readbackRequest = try XCTUnwrap(transport.commands.last)
        XCTAssertEqual(readbackRequest["command"] as? String, "capture_snapshot")
        fresh["request_id"] = try XCTUnwrap(readbackRequest["request_id"] as? String)
        try client.consume(encode(fresh))
        let didReadback = await readback.value
        XCTAssertTrue(didReadback)
        XCTAssertFalse(model.captureRefreshRequired)
        XCTAssertFalse(model.pendingCaptureRead)
        XCTAssertNil(model.captureNotice)
    }

    func testRoutingDetailsAreTypedAndNegotiatedOnlyWhenAdvertised() async throws {
        for value in ["0", "2", "true", "1.0"] {
            XCTAssertThrowsError(try ScarecrowCaptureWire.snapshotPayload(["routing_details_version": value]))
            XCTAssertThrowsError(try ScarecrowCaptureWire.updatePayload(["expected_revision": "0", "changes": "{\"mic_gain\":\"high\"}", "routing_details_version": value]))
        }
        let encoded = try ScarecrowBridgeFrameParser.command("capture_snapshot", payload: ["routing_details_version": "1"], requestID: "typed")
        XCTAssertEqual(ScarecrowCaptureWire.integer(try dictionary(encoded)["payload"].flatMap { ($0 as? [String: Any])?["routing_details_version"] }), 1)
        let update = try ScarecrowCaptureWire.updatePayload(["expected_revision": "0", "changes": "{\"mic_gain\":\"high\"}", "routing_details_version": "1"])
        XCTAssertEqual(ScarecrowCaptureWire.integer(update["routing_details_version"]), 1)
        XCTAssertThrowsError(try ScarecrowCaptureWire.snapshotPayload(["extra": "1"]))
        let bridge = CaptureFakeBridge(); let model = CaptureFakeBridge.model(bridge)
        try await bridge.hydrate(model)
        XCTAssertNil(bridge.calls[0].payload["routing_details_version"])
        model.capabilities.insert("capture_routing_details_v1")
        model.requestCaptureSnapshot(); await bridge.dispatched(1)
        XCTAssertEqual(bridge.calls[1].payload["routing_details_version"], "1")
        bridge.reply(try CaptureFakeBridge.snapshot(), command: "capture_snapshot")
        bridge.finish(1); await model.automaticMetadataRefreshTask?.value
        model.selectRoutingMode(.all); await bridge.dispatched(2)
        XCTAssertEqual(bridge.calls[2].payload["routing_details_version"], "1")
        XCTAssertEqual(model.captureRoutingLabel, "Updating app selection…")
        XCTAssertTrue(bridge.calls[2].payload["changes"]?.contains("all") == true)
        bridge.reply(try CaptureFakeBridge.snapshot(revision: 1), command: "capture_preferences_update")
        bridge.finish(2); await model.automaticMetadataRefreshTask?.value
        XCTAssertNil(model.captureSnapshot?.routing?.applied)
    }

    private func fixtures() throws -> [String: Any] {
        try dictionary(Data(Self.synthetic21_1.utf8))
    }

    private func dictionary(_ data: Data) throws -> [String: Any] {
        try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
    }

    private func encode(_ object: [String: Any]) throws -> Data {
        try JSONSerialization.data(withJSONObject: object, options: [.sortedKeys])
    }

    private func frame(_ name: String) throws -> Data {
        let frames = try XCTUnwrap(fixtures()["frames"] as? [String: [String: Any]])
        return try encode(XCTUnwrap(frames[name]))
    }

    private func parse(snapshot name: String, command: String = "capture_snapshot", requestID: String = "roundtrip") throws -> ScarecrowBridgeEvent {
        let snapshots = try XCTUnwrap(fixtures()["snapshots"] as? [String: [String: Any]])
        let payload = try encode(XCTUnwrap(snapshots[name]))
        return try parsePayloadJSON(String(decoding: payload, as: UTF8.self), command: command, requestID: requestID)
    }

    private func parsePayloadJSON(_ payload: String, command: String = "capture_snapshot", requestID: String = "fixed") throws -> ScarecrowBridgeEvent {
        let frame = "{\"protocol\":\"scarecrow.native.bridge\",\"version\":1,\"type\":\"response\",\"command\":\"\(command)\",\"request_id\":\"\(requestID)\",\"ok\":true,\"state\":\"recording\",\"payload\":\(payload)}"
        let event = try ScarecrowBridgeFrameParser.parse(Data(frame.utf8))
        return try XCTUnwrap(event)
    }

    private func assertWireFields(_ expected: [String: Any], in actual: [String: Any], path: String) throws {
        for (key, value) in expected {
            if value is NSNull {
                XCTAssertTrue(actual[key] == nil || actual[key] is NSNull, "\(path).\(key)")
            } else if let nested = value as? [String: Any] {
                try assertWireFields(nested, in: XCTUnwrap(actual[key] as? [String: Any]), path: "\(path).\(key)")
            } else {
                XCTAssertEqual(value as? NSObject, actual[key] as? NSObject, "\(path).\(key)")
            }
        }
    }

    private static let synthetic21_1 = #"{"evidence_kind":"synthetic_fixture_only","runtime_capability":false,"capture22_1_producer":"absent; no fixture can enable real routing","producer":"verified21.1 CaptureControlsMixin with injected inventory/store/config; no hardware/session/capture runtime","snapshots":{"initial":{"preferences":{"schema_version":1,"revision":0,"routing_mode":"all","include_bundle_ids":[],"exclude_bundle_ids":[],"mic_gain":"normal","sys_gain":"normal"},"inventory":{"availability":"available","revision":1,"generation":1,"error":null,"apps":[{"bundle_id":"com.zerodelta.scarecrow.mac","pids":[103],"running":true,"output_active":true,"selectable":false},{"bundle_id":"test.synthetic.meeting","pids":[101],"running":true,"output_active":true,"selectable":true},{"bundle_id":"test.synthetic.music","pids":[],"running":false,"output_active":false,"selectable":true}]},"recording":true,"paused":false,"capture_generation":41,"active_device_id":7,"mute":{"mic":{"state":"applied","desired":false,"applied":false,"error":null},"sys":{"state":"applied","desired":false,"applied":false,"error":null}},"gain":{"mic":{"state":"applied","desired":1.0,"applied":1.0,"error":null},"sys":{"state":"applied","desired":1.0,"applied":1.0,"error":null}},"routing":{"desired":{"routing_mode":"all","include_bundle_ids":[],"exclude_bundle_ids":[]},"applied":null,"state":"unsupported","error":"routing capability receipts unavailable","timing":{"availability":"unavailable","unknown_reason":"source clock receipts unavailable"}}},"pending_edit":{"preferences":{"schema_version":1,"revision":1,"routing_mode":"include","include_bundle_ids":["test.synthetic.absent","test.synthetic.music"],"exclude_bundle_ids":[],"mic_gain":"high","sys_gain":"normal"},"inventory":{"availability":"available","revision":1,"generation":1,"error":null,"apps":[{"bundle_id":"com.zerodelta.scarecrow.mac","pids":[103],"running":true,"output_active":true,"selectable":false},{"bundle_id":"test.synthetic.meeting","pids":[101],"running":true,"output_active":true,"selectable":true},{"bundle_id":"test.synthetic.music","pids":[],"running":false,"output_active":false,"selectable":true}]},"recording":true,"paused":false,"capture_generation":41,"active_device_id":7,"mute":{"mic":{"state":"applied","desired":false,"applied":false,"error":null},"sys":{"state":"applied","desired":false,"applied":false,"error":null}},"gain":{"mic":{"state":"pending","desired":2.0,"applied":1.0,"error":null},"sys":{"state":"applied","desired":1.0,"applied":1.0,"error":null}},"routing":{"desired":{"routing_mode":"include","include_bundle_ids":["test.synthetic.absent","test.synthetic.music"],"exclude_bundle_ids":[]},"applied":null,"state":"unsupported","error":"routing capability receipts unavailable","timing":{"availability":"unavailable","unknown_reason":"source clock receipts unavailable"}}},"acknowledged_gain":{"preferences":{"schema_version":1,"revision":1,"routing_mode":"include","include_bundle_ids":["test.synthetic.absent","test.synthetic.music"],"exclude_bundle_ids":[],"mic_gain":"high","sys_gain":"normal"},"inventory":{"availability":"available","revision":1,"generation":1,"error":null,"apps":[{"bundle_id":"com.zerodelta.scarecrow.mac","pids":[103],"running":true,"output_active":true,"selectable":false},{"bundle_id":"test.synthetic.meeting","pids":[101],"running":true,"output_active":true,"selectable":true},{"bundle_id":"test.synthetic.music","pids":[],"running":false,"output_active":false,"selectable":true}]},"recording":true,"paused":false,"capture_generation":41,"active_device_id":7,"mute":{"mic":{"state":"applied","desired":false,"applied":false,"error":null},"sys":{"state":"applied","desired":false,"applied":false,"error":null}},"gain":{"mic":{"state":"applied","desired":2.0,"applied":2.0,"error":null},"sys":{"state":"applied","desired":1.0,"applied":1.0,"error":null}},"routing":{"desired":{"routing_mode":"include","include_bundle_ids":["test.synthetic.absent","test.synthetic.music"],"exclude_bundle_ids":[]},"applied":null,"state":"unsupported","error":"routing capability receipts unavailable","timing":{"availability":"unavailable","unknown_reason":"source clock receipts unavailable"}}},"new_generation":{"preferences":{"schema_version":1,"revision":2,"routing_mode":"include","include_bundle_ids":["test.synthetic.absent","test.synthetic.music"],"exclude_bundle_ids":[],"mic_gain":"low","sys_gain":"normal"},"inventory":{"availability":"available","revision":1,"generation":1,"error":null,"apps":[{"bundle_id":"com.zerodelta.scarecrow.mac","pids":[103],"running":true,"output_active":true,"selectable":false},{"bundle_id":"test.synthetic.meeting","pids":[101],"running":true,"output_active":true,"selectable":true},{"bundle_id":"test.synthetic.music","pids":[],"running":false,"output_active":false,"selectable":true}]},"recording":true,"paused":false,"capture_generation":42,"active_device_id":8,"mute":{"mic":{"state":"applied","desired":false,"applied":false,"error":null},"sys":{"state":"applied","desired":false,"applied":false,"error":null}},"gain":{"mic":{"state":"applied","desired":0.5,"applied":0.5,"error":null},"sys":{"state":"applied","desired":1.0,"applied":1.0,"error":null}},"routing":{"desired":{"routing_mode":"include","include_bundle_ids":["test.synthetic.absent","test.synthetic.music"],"exclude_bundle_ids":[]},"applied":null,"state":"unsupported","error":"routing capability receipts unavailable","timing":{"availability":"unavailable","unknown_reason":"source clock receipts unavailable"}}},"stale_inventory":{"preferences":{"schema_version":1,"revision":2,"routing_mode":"include","include_bundle_ids":["test.synthetic.absent","test.synthetic.music"],"exclude_bundle_ids":[],"mic_gain":"low","sys_gain":"normal"},"inventory":{"availability":"stale","revision":1,"generation":2,"error":"app inventory changed; refresh required","apps":[{"bundle_id":"com.zerodelta.scarecrow.mac","pids":[103],"running":true,"output_active":true,"selectable":false},{"bundle_id":"test.synthetic.meeting","pids":[101],"running":true,"output_active":true,"selectable":true},{"bundle_id":"test.synthetic.music","pids":[],"running":false,"output_active":false,"selectable":true}]},"recording":true,"paused":false,"capture_generation":42,"active_device_id":8,"mute":{"mic":{"state":"applied","desired":false,"applied":false,"error":null},"sys":{"state":"applied","desired":false,"applied":false,"error":null}},"gain":{"mic":{"state":"applied","desired":0.5,"applied":0.5,"error":null},"sys":{"state":"applied","desired":1.0,"applied":1.0,"error":null}},"routing":{"desired":{"routing_mode":"include","include_bundle_ids":["test.synthetic.absent","test.synthetic.music"],"exclude_bundle_ids":[]},"applied":null,"state":"unsupported","error":"routing capability receipts unavailable","timing":{"availability":"unavailable","unknown_reason":"source clock receipts unavailable"}}}},"frames":{"initial":{"protocol":"scarecrow.native.bridge","version":1,"type":"response","command":"capture_snapshot","request_id":"fake-read-41","state":"recording","ok":true,"payload":{"preferences":{"schema_version":1,"revision":0,"routing_mode":"all","include_bundle_ids":[],"exclude_bundle_ids":[],"mic_gain":"normal","sys_gain":"normal"},"inventory":{"availability":"available","revision":1,"generation":1,"error":null,"apps":[{"bundle_id":"com.zerodelta.scarecrow.mac","pids":[103],"running":true,"output_active":true,"selectable":false},{"bundle_id":"test.synthetic.meeting","pids":[101],"running":true,"output_active":true,"selectable":true},{"bundle_id":"test.synthetic.music","pids":[],"running":false,"output_active":false,"selectable":true}]},"recording":true,"paused":false,"capture_generation":41,"active_device_id":7,"mute":{"mic":{"state":"applied","desired":false,"applied":false,"error":null},"sys":{"state":"applied","desired":false,"applied":false,"error":null}},"gain":{"mic":{"state":"applied","desired":1.0,"applied":1.0,"error":null},"sys":{"state":"applied","desired":1.0,"applied":1.0,"error":null}},"routing":{"desired":{"routing_mode":"all","include_bundle_ids":[],"exclude_bundle_ids":[]},"applied":null,"state":"unsupported","error":"routing capability receipts unavailable","timing":{"availability":"unavailable","unknown_reason":"source clock receipts unavailable"}}}},"new_generation":{"protocol":"scarecrow.native.bridge","version":1,"type":"response","command":"capture_snapshot","request_id":"fake-read-42","state":"recording","ok":true,"payload":{"preferences":{"schema_version":1,"revision":2,"routing_mode":"include","include_bundle_ids":["test.synthetic.absent","test.synthetic.music"],"exclude_bundle_ids":[],"mic_gain":"low","sys_gain":"normal"},"inventory":{"availability":"available","revision":1,"generation":1,"error":null,"apps":[{"bundle_id":"com.zerodelta.scarecrow.mac","pids":[103],"running":true,"output_active":true,"selectable":false},{"bundle_id":"test.synthetic.meeting","pids":[101],"running":true,"output_active":true,"selectable":true},{"bundle_id":"test.synthetic.music","pids":[],"running":false,"output_active":false,"selectable":true}]},"recording":true,"paused":false,"capture_generation":42,"active_device_id":8,"mute":{"mic":{"state":"applied","desired":false,"applied":false,"error":null},"sys":{"state":"applied","desired":false,"applied":false,"error":null}},"gain":{"mic":{"state":"applied","desired":0.5,"applied":0.5,"error":null},"sys":{"state":"applied","desired":1.0,"applied":1.0,"error":null}},"routing":{"desired":{"routing_mode":"include","include_bundle_ids":["test.synthetic.absent","test.synthetic.music"],"exclude_bundle_ids":[]},"applied":null,"state":"unsupported","error":"routing capability receipts unavailable","timing":{"availability":"unavailable","unknown_reason":"source clock receipts unavailable"}}}},"late_old_generation":{"protocol":"scarecrow.native.bridge","version":1,"type":"response","command":"capture_snapshot","request_id":"fake-read-old","state":"recording","ok":true,"payload":{"preferences":{"schema_version":1,"revision":1,"routing_mode":"include","include_bundle_ids":["test.synthetic.absent","test.synthetic.music"],"exclude_bundle_ids":[],"mic_gain":"high","sys_gain":"normal"},"inventory":{"availability":"available","revision":1,"generation":1,"error":null,"apps":[{"bundle_id":"com.zerodelta.scarecrow.mac","pids":[103],"running":true,"output_active":true,"selectable":false},{"bundle_id":"test.synthetic.meeting","pids":[101],"running":true,"output_active":true,"selectable":true},{"bundle_id":"test.synthetic.music","pids":[],"running":false,"output_active":false,"selectable":true}]},"recording":true,"paused":false,"capture_generation":41,"active_device_id":7,"mute":{"mic":{"state":"applied","desired":false,"applied":false,"error":null},"sys":{"state":"applied","desired":false,"applied":false,"error":null}},"gain":{"mic":{"state":"applied","desired":2.0,"applied":2.0,"error":null},"sys":{"state":"applied","desired":1.0,"applied":1.0,"error":null}},"routing":{"desired":{"routing_mode":"include","include_bundle_ids":["test.synthetic.absent","test.synthetic.music"],"exclude_bundle_ids":[]},"applied":null,"state":"unsupported","error":"routing capability receipts unavailable","timing":{"availability":"unavailable","unknown_reason":"source clock receipts unavailable"}}}},"rejection":{"protocol":"scarecrow.native.bridge","version":1,"type":"response","command":"capture_snapshot","request_id":"fake-edit-41","state":"recording","ok":false,"payload":{},"error_code":"stale","error":"stale preferences revision"},"unknown_apply":{"protocol":"scarecrow.native.bridge","version":1,"type":"response","command":"capture_snapshot","request_id":"fake-read-unknown","state":"recording","ok":true,"payload":{"preferences":{"schema_version":1,"revision":1,"routing_mode":"include","include_bundle_ids":["test.synthetic.absent","test.synthetic.music"],"exclude_bundle_ids":[],"mic_gain":"high","sys_gain":"normal"},"inventory":{"availability":"available","revision":1,"generation":1,"error":null,"apps":[{"bundle_id":"com.zerodelta.scarecrow.mac","pids":[103],"running":true,"output_active":true,"selectable":false},{"bundle_id":"test.synthetic.meeting","pids":[101],"running":true,"output_active":true,"selectable":true},{"bundle_id":"test.synthetic.music","pids":[],"running":false,"output_active":false,"selectable":true}]},"recording":true,"paused":false,"capture_generation":41,"active_device_id":7,"mute":{"mic":{"state":"applied","desired":false,"applied":false,"error":null},"sys":{"state":"applied","desired":false,"applied":false,"error":null}},"gain":{"mic":{"state":"pending","desired":2.0,"applied":1.0,"error":null},"sys":{"state":"applied","desired":1.0,"applied":1.0,"error":null}},"routing":{"desired":{"routing_mode":"include","include_bundle_ids":["test.synthetic.absent","test.synthetic.music"],"exclude_bundle_ids":[]},"applied":null,"state":"unsupported","error":"routing capability receipts unavailable","timing":{"availability":"unavailable","unknown_reason":"source clock receipts unavailable"}}}},"older_peer":{"protocol":"scarecrow.native.bridge","version":1,"type":"hello_ack","capabilities":["input_devices","switch_input","mute","gain"]}},"typed_edit":{"protocol":"scarecrow.native.bridge","version":1,"type":"command","command":"capture_preferences_update","request_id":"fake-edit","payload":{"expected_revision":0,"changes":{"mic_gain":"high","routing_mode":"include","include_bundle_ids":["test.synthetic.music","test.synthetic.absent"]}}}}"#
}


/// Held synthetic read barrier, released on close; no socket, process, or sleep polling.
@MainActor
private final class CaptureOriginTransport: ScarecrowBridgeTransport {
    var commands: [[String: Any]] = []
    var onCommand: (([String: Any]) -> Void)?
    private var sentHello = false
    private var closed = false
    private var heldRead: CheckedContinuation<Data?, Never>?
    private var queuedFrames: [Data] = []
    func write(_ data: Data) throws {
        let object = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
        if object["type"] as? String == "command" { commands.append(object); onCommand?(object) }
    }
    func readFrame(timeout: TimeInterval) async throws -> Data? {
        if closed { return nil }
        if !sentHello {
            sentHello = true
            return Data(#"{"protocol":"scarecrow.native.bridge","version":1,"type":"hello_ack","owner_token":"synthetic","capabilities":["capture_snapshot","capture_preferences_update"]}"#.utf8)
        }
        if !queuedFrames.isEmpty { return queuedFrames.removeFirst() }
        return await withCheckedContinuation { heldRead = $0 }
    }
    func deliver(_ frame: Data) {
        if let read = heldRead {
            heldRead = nil
            read.resume(returning: frame)
        } else {
            queuedFrames.append(frame)
        }
    }
    func close() {
        closed = true
        let read = heldRead
        heldRead = nil
        read?.resume(returning: nil)
    }
}

@MainActor
private final class CaptureOriginChild: ScarecrowBridgeOwnedChild {
    var isRunning = true
    var exitStatus: Int32? { isRunning ? nil : 0 }
    func terminate() { isRunning = false }
    func forceKill() { isRunning = false }
}
