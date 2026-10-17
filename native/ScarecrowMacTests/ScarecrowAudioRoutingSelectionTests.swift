import AppKit
import SwiftUI
import XCTest
@testable import ScarecrowMac

/// Synthetic bridge and mounted production Audio view; no recorder or hardware.
@MainActor
final class ScarecrowAudioRoutingSelectionTests: XCTestCase {
    func testNegotiatedPreferencesMountAllRoutingChoicesWithoutOptionalDetails() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        try await bridge.hydrate(model)
        XCTAssertFalse(model.supportsRoutingDetails)
        let host = NSHostingView(rootView: ScarecrowCaptureAudioPopover(model: model))
        host.frame = NSRect(x: 0, y: 0, width: 380, height: 560)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        defer { window.contentView = nil; window.close() }
        await ScarecrowHostingAccessibility.drain(host)
        let buttons = descendants(host).compactMap { $0 as? ScarecrowCaptureAction.Button }
        for mode in ["all", "include", "exclude"] {
            let button = buttons.first { $0.identifier?.rawValue == "scarecrow.audio.routing.\(mode)" }
            XCTAssertNotNil(button, "Negotiated capture preferences must mount routing choice \(mode)")
            XCTAssertEqual(button?.isEnabled, true)
        }
        attachRender(host, named: "audio-routing-basic-choices.png")
    }

    func testMissingSnapshotRetainsEveryModeAndWaitsForOneReadBeforeUpdate() async throws {
        for mode in [ScarecrowCaptureRoutingMode.all, .include, .exclude] {
            let bridge = CaptureFakeBridge()
            let model = CaptureFakeBridge.model(bridge)
            model.selectRoutingMode(mode)
            XCTAssertEqual(model.captureIntent.routingMode, mode)
            XCTAssertEqual(model.queuedCaptureEdit?.routingMode, mode)
            // A failure on the original implementation must not leave an awaited barrier.
            guard model.queuedCaptureEdit?.routingMode == mode else { continue }
            await bridge.dispatched(0)
            XCTAssertEqual(bridge.calls.map(\.name), ["capture_snapshot"])
            XCTAssertNil(bridge.calls[0].payload["expected_revision"])
            XCTAssertNil(model.captureSnapshot)
            XCTAssertFalse(model.canSetGain)
            XCTAssertTrue(model.canSendMute)
            XCTAssertFalse(model.captureRoutingLabel.contains("active"))
            bridge.reply(try CaptureFakeBridge.snapshot(revision: 7), command: "capture_snapshot")
            bridge.finish(0)
            await bridge.dispatched(1)
            XCTAssertEqual(bridge.calls[1].name, "capture_preferences_update")
            XCTAssertEqual(bridge.calls[1].payload["expected_revision"], "7")
            XCTAssertEqual(try changes(bridge, at: 1)["routing_mode"] as? String, mode.rawValue)
            XCTAssertEqual(try changes(bridge, at: 1).count, 1, "Only the new routing choice is drafted")
            bridge.reply(try CaptureFakeBridge.snapshot(revision: 8, routingMode: mode.rawValue), command: "capture_preferences_update")
            bridge.finish(1)
            await model.automaticMetadataRefreshTask?.value
            XCTAssertEqual(bridge.calls.count, 2)
            XCTAssertNil(model.queuedCaptureEdit)
        }
    }

    func testRepeatedUnknownChoicesCoalesceAndDoNotQueueDuplicateReads() async throws {
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        model.selectRoutingMode(.include)
        guard model.queuedCaptureEdit != nil else { return XCTFail("Routing draft missing") }
        await bridge.dispatched(0)
        model.selectRoutingMode(.all)
        model.selectRoutingMode(.exclude)
        model.selectRoutingMode(.include)
        XCTAssertEqual(bridge.calls.count, 1)
        XCTAssertFalse(model.pendingCaptureRead)
        XCTAssertEqual(model.desiredRoutingMode, .include)
        bridge.reply(try emptySnapshot(revision: 12), command: "capture_snapshot")
        bridge.finish(0)
        await bridge.dispatched(1)
        XCTAssertEqual(bridge.calls[1].payload["expected_revision"], "12")
        XCTAssertEqual(try changes(bridge, at: 1)["routing_mode"] as? String, "include")
        XCTAssertEqual(model.selectedCaptureApps(mode: .include), [])
        XCTAssertNil(try changes(bridge, at: 1)["include_bundle_ids"])
        XCTAssertNil(model.captureSnapshot?.routing?.applied)
        XCTAssertEqual(model.captureRoutingLabel, "Updating app selection…")
        bridge.reply(try emptySnapshot(revision: 13, mode: "include"), command: "capture_preferences_update")
        bridge.finish(1)
        await model.automaticMetadataRefreshTask?.value
        XCTAssertEqual(bridge.calls.count, 2)
        XCTAssertEqual(model.selectedCaptureApps(mode: .include), [])
        XCTAssertFalse(model.captureRoutingLabel.contains("active"))
    }

    func testSnapshotFailureKeepsDraftUnknownUntilExplicitRefresh() async throws {
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        model.selectRoutingMode(.exclude)
        guard model.queuedCaptureEdit != nil else { return XCTFail("Routing draft missing") }
        await bridge.dispatched(0)
        bridge.reply(nil, command: "capture_snapshot", ok: false)
        bridge.finish(0, error: ScarecrowBridgeClientError.commandFailed("synthetic read failure"))
        await model.automaticMetadataRefreshTask?.value
        XCTAssertEqual(model.desiredRoutingMode, .exclude)
        XCTAssertEqual(model.queuedCaptureEdit?.routingMode, .exclude)
        XCTAssertTrue(model.captureRefreshRequired)
        XCTAssertTrue(model.captureRoutingLabel.contains("unknown"))
        XCTAssertEqual(bridge.calls.count, 1)
        model.requestCaptureSnapshot()
        await bridge.dispatched(1)
        bridge.reply(try CaptureFakeBridge.snapshot(revision: 4), command: "capture_snapshot")
        bridge.finish(1)
        await bridge.dispatched(2)
        XCTAssertEqual(bridge.calls[2].payload["expected_revision"], "4")
        bridge.reply(try CaptureFakeBridge.snapshot(revision: 5, routingMode: "exclude"), command: "capture_preferences_update")
        bridge.finish(2)
        await model.automaticMetadataRefreshTask?.value
        XCTAssertEqual(bridge.calls.count, 3)
    }

    func testFailedReadbackWithOldSnapshotRequiresFreshCASAndKeepsGainEligibility() async throws {
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        try await bridge.hydrate(model)
        model.captureRefreshRequired = true
        let gainEligibility = model.canSetGain
        let muteEligibility = model.canSendMute
        model.selectRoutingMode(.exclude)
        await bridge.dispatched(1)
        XCTAssertEqual(bridge.calls[1].name, "capture_snapshot")
        XCTAssertEqual(model.captureSnapshot?.preferences?.revision, 0)
        XCTAssertEqual(model.canSetGain, gainEligibility)
        XCTAssertEqual(model.canSendMute, muteEligibility)
        bridge.reply(try CaptureFakeBridge.snapshot(revision: 6), command: "capture_snapshot")
        bridge.finish(1)
        await bridge.dispatched(2)
        XCTAssertEqual(bridge.calls[2].payload["expected_revision"], "6")
        XCTAssertEqual(try changes(bridge, at: 2).count, 1)
        bridge.reply(try CaptureFakeBridge.snapshot(revision: 7, routingMode: "exclude"), command: "capture_preferences_update")
        bridge.finish(2)
        await model.automaticMetadataRefreshTask?.value
        XCTAssertEqual(bridge.calls.count, 3)
        XCTAssertNil(model.queuedCaptureEdit)
    }

    func testRevisionlessSnapshotCannotReleaseRoutingDraftOrGainEdit() async throws {
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        model.selectRoutingMode(.include)
        guard model.queuedCaptureEdit != nil else { return XCTFail("Routing draft missing") }
        model.setGain(source: "mic", preset: "high")
        XCTAssertNil(model.captureIntent.micGain)
        await bridge.dispatched(0)
        let partial = try JSONDecoder().decode(ScarecrowCaptureSnapshot.self,
            from: Data(#"{"preferences":{"schema_version":1,"routing_mode":"all"}}"#.utf8))
        bridge.reply(partial, command: "capture_snapshot")
        bridge.finish(0)
        await model.automaticMetadataRefreshTask?.value
        XCTAssertEqual(bridge.calls.count, 1)
        XCTAssertEqual(model.desiredRoutingMode, .include)
        XCTAssertFalse(model.canSetGain)
        model.selectRoutingMode(.exclude)
        await bridge.dispatched(1)
        bridge.reply(try CaptureFakeBridge.snapshot(revision: 2), command: "capture_snapshot")
        bridge.finish(1)
        await bridge.dispatched(2)
        XCTAssertEqual(bridge.calls[2].payload["expected_revision"], "2")
        XCTAssertEqual(try changes(bridge, at: 2)["routing_mode"] as? String, "exclude")
        bridge.reply(try CaptureFakeBridge.snapshot(revision: 3, routingMode: "exclude"), command: "capture_preferences_update")
        bridge.finish(2)
        await model.automaticMetadataRefreshTask?.value
        XCTAssertEqual(bridge.calls.count, 3)
        XCTAssertNil(model.queuedCaptureEdit)
    }

    func testFailedUpdateReadsBackBeforeLatestRoutingChoice() async throws {
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        try await bridge.hydrate(model)
        model.selectRoutingMode(.include)
        await bridge.dispatched(1)
        model.selectRoutingMode(.exclude)
        bridge.reply(nil, command: "capture_preferences_update", ok: false)
        bridge.finish(1, error: ScarecrowBridgeClientError.commandFailed("stale"))
        await bridge.dispatched(2)
        XCTAssertEqual(bridge.calls[2].name, "capture_snapshot")
        XCTAssertTrue(model.captureRefreshRequired)
        XCTAssertEqual(model.desiredRoutingMode, .exclude)
        bridge.reply(try CaptureFakeBridge.snapshot(revision: 9), command: "capture_snapshot")
        bridge.finish(2)
        await bridge.dispatched(3)
        XCTAssertEqual(bridge.calls[3].payload["expected_revision"], "9")
        XCTAssertEqual(try changes(bridge, at: 3)["routing_mode"] as? String, "exclude")
        bridge.reply(try CaptureFakeBridge.snapshot(revision: 10, routingMode: "exclude"), command: "capture_preferences_update")
        bridge.finish(3)
        await model.automaticMetadataRefreshTask?.value
        XCTAssertEqual(bridge.calls.count, 4)
    }

    func testStaleReadCannotReleaseDraftAndNewGenerationStillAbandonsOldIntent() async throws {
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        try await bridge.hydrate(model)
        model.captureRefreshRequired = true
        model.selectRoutingMode(.include)
        await bridge.dispatched(1)
        bridge.reply(try CaptureFakeBridge.snapshot(generation: 40), command: "capture_snapshot")
        bridge.finish(1)
        await model.automaticMetadataRefreshTask?.value
        XCTAssertEqual(bridge.calls.count, 2)
        XCTAssertTrue(model.captureRefreshRequired)
        XCTAssertEqual(model.captureSnapshot?.captureGeneration, 41)
        XCTAssertEqual(model.desiredRoutingMode, .include)
        model.requestCaptureSnapshot()
        await bridge.dispatched(2)
        bridge.reply(try CaptureFakeBridge.snapshot(revision: 3, generation: 42), command: "capture_snapshot")
        bridge.finish(2)
        await model.automaticMetadataRefreshTask?.value
        XCTAssertEqual(bridge.calls.count, 3)
        XCTAssertNil(model.queuedCaptureEdit)
        XCTAssertNil(model.captureIntent.routingMode)
        XCTAssertEqual(model.captureSnapshot?.captureGeneration, 42)
    }

    func testEmptyIncludeMountedHintAndUnknownDraftAreVisible() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        model.captureSnapshot = try emptySnapshot(revision: 0, mode: "include")
        let host = NSHostingView(rootView: ScarecrowCaptureAudioPopover(model: model))
        host.frame = NSRect(x: 0, y: 0, width: 380, height: 700)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        defer { window.contentView = nil; window.close() }
        await ScarecrowHostingAccessibility.drain(host)
        let hint = try XCTUnwrap(descendants(host).compactMap { $0 as? NSTextField }.first {
            $0.identifier?.rawValue == "scarecrow.audio.routing.empty"
        })
        XCTAssertEqual(hint.stringValue, "Choose apps or select All to include system audio.")
        XCTAssertTrue(try ScarecrowRenderedText.read(host).contains("Choose apps or select All"))
        XCTAssertEqual(model.selectedCaptureApps(mode: .include), [])
        attachRender(host, named: "audio-routing-empty-include.png")
        model.captureSnapshot = nil
        model.selectRoutingMode(.exclude)
        await bridge.dispatched(0)
        await ScarecrowHostingAccessibility.drain(host)
        let buttons = descendants(host).compactMap { $0 as? ScarecrowCaptureAction.Button }
        let exclude = try XCTUnwrap(buttons.first { $0.identifier?.rawValue == "scarecrow.audio.routing.exclude" })
        XCTAssertTrue(exclude.isEnabled)
        XCTAssertTrue(exclude.isSelected)
        XCTAssertNil(model.captureSnapshot)
        bridge.reply(nil, command: "capture_snapshot", ok: false)
        bridge.finish(0)
        await model.automaticMetadataRefreshTask?.value
        await ScarecrowHostingAccessibility.drain(host)
        let draftStatus = ScarecrowHostingAccessibility.text(in: host)
        XCTAssertTrue(draftStatus.contains("Selection pending; app audio status unknown; refresh required"))
        attachRender(host, named: "audio-routing-draft-unknown.png")
    }

    func testUnnegotiatedRoutingSelectionDoesNotCreateDraftOrWrite() {
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        model.capabilities = ["mute", "gain"]
        model.selectRoutingMode(.include)
        XCTAssertNil(model.captureIntent.routingMode)
        XCTAssertNil(model.queuedCaptureEdit)
        XCTAssertEqual(bridge.calls.count, 0)
        XCTAssertTrue(model.canSetGain)
        XCTAssertTrue(model.canSendMute)
    }

    func testExplicitUnsupportedSnapshotDisablesChoicesAndExplainsAvailability() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        let bridge = CaptureFakeBridge()
        let model = CaptureFakeBridge.model(bridge)
        model.captureSnapshot = try JSONDecoder().decode(ScarecrowCaptureSnapshot.self, from: Data("{}".utf8))
        model.selectRoutingMode(.include)
        XCTAssertNil(model.queuedCaptureEdit)
        XCTAssertNil(model.captureIntent.routingMode)
        XCTAssertEqual(bridge.calls.count, 0)
        let host = NSHostingView(rootView: ScarecrowCaptureAudioPopover(model: model))
        host.frame = NSRect(x: 0, y: 0, width: 380, height: 560)
        let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        window.contentView = host
        defer { window.contentView = nil; window.close() }
        await ScarecrowHostingAccessibility.drain(host)
        let buttons = descendants(host).compactMap { $0 as? ScarecrowCaptureAction.Button }.filter {
            $0.identifier?.rawValue.hasPrefix("scarecrow.audio.routing.") == true
        }
        XCTAssertEqual(buttons.count, 3)
        XCTAssertTrue(buttons.allSatisfy { !$0.isEnabled })
        XCTAssertTrue(ScarecrowHostingAccessibility.text(in: host).contains("App routing preferences unavailable on this recorder"))
        XCTAssertFalse(model.captureRoutingLabel.contains("saved"))
    }

    func testFailedReadbackCannotEnableUnsupportedSnapshotOrOfferEmptyIncludeGuidance() async throws {
        ScarecrowHostingAccessibility.enable(for: self)
        for payload in ["{}", #"{"preferences":{"routing_mode":"include","include_bundle_ids":[]}}"#] {
            let bridge = CaptureFakeBridge()
            let model = CaptureFakeBridge.model(bridge)
            model.captureSnapshot = try JSONDecoder().decode(ScarecrowCaptureSnapshot.self, from: Data(payload.utf8))
            model.captureRefreshRequired = true
            XCTAssertFalse(model.canSelectCaptureRoutingMode)
            XCTAssertEqual(model.captureRoutingLabel, "App routing preferences unavailable on this recorder")
            let host = NSHostingView(rootView: ScarecrowCaptureAudioPopover(model: model))
            host.frame = NSRect(x: 0, y: 0, width: 380, height: 700)
            let window = NSWindow(contentRect: host.bounds, styleMask: [.borderless], backing: .buffered, defer: false)
            window.isReleasedWhenClosed = false
            window.contentView = host
            defer { window.contentView = nil; window.close() }
            await ScarecrowHostingAccessibility.drain(host)
            let buttons = descendants(host).compactMap { $0 as? ScarecrowCaptureAction.Button }.filter {
                $0.identifier?.rawValue.hasPrefix("scarecrow.audio.routing.") == true
            }
            XCTAssertEqual(buttons.count, 3)
            XCTAssertTrue(buttons.allSatisfy { !$0.isEnabled })
            XCTAssertFalse(descendants(host).contains { $0.identifier?.rawValue == "scarecrow.audio.routing.empty" })
            XCTAssertTrue(ScarecrowHostingAccessibility.text(in: host).contains("App routing preferences unavailable on this recorder"))
            model.selectRoutingMode(.include)
            XCTAssertNil(model.queuedCaptureEdit)
            XCTAssertNil(model.captureIntent.routingMode)
            XCTAssertFalse(model.pendingCaptureRead)
            await ScarecrowHostingAccessibility.drain(host)
            XCTAssertEqual(bridge.calls.count, 0, "Unsupported readback cannot schedule a read or write from routing selection")
            // Release the original implementation's unexpected read so the regression fails without hanging.
            if !bridge.calls.isEmpty {
                bridge.reply(nil, command: "capture_snapshot", ok: false)
                bridge.finish(0)
                await model.automaticMetadataRefreshTask?.value
            }
        }
    }

    private func emptySnapshot(revision: Int, mode: String = "all") throws -> ScarecrowCaptureSnapshot {
        let data = try JSONEncoder().encode(CaptureFakeBridge.snapshot(revision: revision, routingMode: mode))
        var payload = try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
        var preferences = try XCTUnwrap(payload["preferences"] as? [String: Any])
        preferences["include_bundle_ids"] = [String]()
        payload["preferences"] = preferences
        return try JSONDecoder().decode(ScarecrowCaptureSnapshot.self, from: JSONSerialization.data(withJSONObject: payload))
    }

    private func changes(_ bridge: CaptureFakeBridge, at index: Int) throws -> [String: Any] {
        let data = Data(try XCTUnwrap(bridge.calls[index].payload["changes"]).utf8)
        return try XCTUnwrap(JSONSerialization.jsonObject(with: data) as? [String: Any])
    }

    private func descendants(_ view: NSView) -> [NSView] {
        [view] + view.subviews.flatMap(descendants)
    }

    private func attachRender(_ host: NSView, named name: String) {
        host.layoutSubtreeIfNeeded()
        guard let bitmap = host.bitmapImageRepForCachingDisplay(in: host.bounds) else {
            XCTFail("Cannot create synthetic render"); return
        }
        host.cacheDisplay(in: host.bounds, to: bitmap)
        guard let png = bitmap.representation(using: .png, properties: [:]) else {
            XCTFail("Cannot encode synthetic render"); return
        }
        let attachment = XCTAttachment(data: png, uniformTypeIdentifier: "public.png")
        attachment.name = name
        attachment.lifetime = .keepAlways
        add(attachment)
    }
}
