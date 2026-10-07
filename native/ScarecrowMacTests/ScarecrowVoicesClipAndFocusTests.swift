import AppKit
import SwiftUI
import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowVoicesClipAndFocusTests: XCTestCase {
    private let source = ScarecrowVoiceClipSource(
        recordingID: "r", entryID: "e", expectedRevision: 1,
        expectedSourceSHA256: String(repeating: "c", count: 64), snapshotDigest: String(repeating: "d", count: 64))

    private func make() async -> (VoicesBridge, ScarecrowVoicesViewModel) {
        let bridge = VoicesBridge()
        let model = ScarecrowVoicesViewModel(client: ScarecrowVoiceClient(transport: bridge, requestDeadline: 5))
        await model.refresh()
        return (bridge, model)
    }

    func testCompletePCMEnablesConfirmAndConfirmSendsReaffirm() async {
        let (bridge, model) = await make()
        XCTAssertNotNil(model.confirmDisabledReason(for: "S1"))
        await model.loadClip(label: "S1", source: source)
        XCTAssertEqual(model.clipStates["S1"], .verified)
        XCTAssertNil(model.confirmDisabledReason(for: "S1"))
        await model.confirmTentative(label: "S1")
        XCTAssertTrue(bridge.mutatingCalls.contains("confirm"))
    }

    func testTruncatedOrFailedPCMKeepsConfirmDisabledWithReason() async {
        let (bridge, model) = await make()
        bridge.truncatePages = true
        await model.loadClip(label: "S1", source: source)
        guard case .incomplete = model.clipStates["S1"] else { return XCTFail("truncated clip must be incomplete") }
        XCTAssertTrue(model.confirmDisabledReason(for: "S1")?.contains(ScarecrowVoicesViewModel.incompleteReason) == true)
        bridge.truncatePages = false
        bridge.failOpen = true
        await model.loadClip(label: "S1", source: source)
        XCTAssertNotNil(model.confirmDisabledReason(for: "S1"))
        await model.confirmTentative(label: "S1")
        XCTAssertFalse(bridge.mutatingCalls.contains("confirm"))
    }

    func testReviewRememberComesFromCanonicalPreferenceUnlessToggled() async {
        let bridge = VoicesBridge()
        let client = ScarecrowVoiceClient(transport: bridge, requestDeadline: 5)
        let fresh = ScarecrowVoiceReviewViewModel(client: client, label: "S1")
        XCTAssertTrue(fresh.rememberOn)
        bridge.rememberOn = false
        await fresh.loadPreference()
        XCTAssertFalse(fresh.rememberOn, "explicit OFF in the store is adopted")
        let toggled = ScarecrowVoiceReviewViewModel(client: client, label: "S1")
        toggled.rememberOn = true
        await toggled.loadPreference()
        XCTAssertTrue(toggled.rememberOn, "a user toggle is never overwritten")
        bridge.rememberOn = true
        let on = ScarecrowVoiceReviewViewModel(client: client, label: "S2")
        await on.loadPreference()
        XCTAssertTrue(on.rememberOn)
    }

    func testKeyboardFocusOrderCoversEveryEnabledControl() async {
        let (_, model) = await make()
        let order = model.focusOrder(hasClipSource: true, hasHistoricalEntries: true)
        XCTAssertEqual(order.first, ScarecrowVoicesID.remember)
        XCTAssertEqual(Set(order).count, order.count, "focus order has no duplicates")
        for id in [ScarecrowVoicesID.color("S1"), ScarecrowVoicesID.name("S1"), ScarecrowVoicesID.load("S1"),
                   ScarecrowVoicesID.reassign("S1"), ScarecrowVoicesID.remove("S1"), ScarecrowVoicesID.importPreview] {
            XCTAssertTrue(order.contains(id), id)
        }
        XCTAssertFalse(order.contains(ScarecrowVoicesID.play("S1")), "playback disabled without receipt is skipped")
        XCTAssertFalse(order.contains(ScarecrowVoicesID.confirm("S1")), "Confirm disabled until PCM verifies")
        XCTAssertLessThan(order.firstIndex(of: ScarecrowVoicesID.name("S1"))!, order.firstIndex(of: ScarecrowVoicesID.name("S2"))!)
        XCTAssertEqual(order.last, ScarecrowVoicesID.importPreview)
        XCTAssertEqual(model.focusOrder(hasClipSource: false, hasHistoricalEntries: false).contains(ScarecrowVoicesID.load("S1")), false)
        await model.loadClip(label: "S1", source: source)
        XCTAssertTrue(model.focusOrder(hasClipSource: true, hasHistoricalEntries: false)
            .contains(ScarecrowVoicesID.confirm("S1")))
    }

    func testCardLaysOutWithinNormalAndNarrowWidths() async {
        let (_, model) = await make()
        for width in [720, 380] {
            let host = NSHostingView(rootView: ScarecrowVoicesView(model: model, clipSource: { _ in self.source }))
            host.frame = NSRect(x: 0, y: 0, width: width, height: 900)
            host.layoutSubtreeIfNeeded()
            XCTAssertGreaterThan(host.fittingSize.height, 0)
            XCTAssertLessThanOrEqual(host.fittingSize.width, CGFloat(width) + 1, "width \(width)")
        }
    }
}
