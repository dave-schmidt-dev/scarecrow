import AppKit
import SwiftUI
import XCTest
@testable import ScarecrowMac

/// CLEAR-MAC-5: Accept answers the review and leaves Capture selected, ready for another
/// recording, while the saved recording reaches the refreshed library without a landing.
extension ScarecrowLandOnRecordingTests {
    func testAcceptKeepsCaptureSelectedWithStartReadyAndRefreshesTheCatalog() async throws {
        enableAccessibility()
        let mounted = try mount()
        await drain(mounted.host)
        try replayToSummaryReview(mounted.bridge)
        try mounted.bridge.emit("decision_request", state: "processing", LandingWire.summaryReview())
        await drain(mounted.host)
        XCTAssertTrue(LandingAccessibility(mounted.host).identifiers.contains("scarecrow.summary-review"))

        mounted.model.acceptReview()
        XCTAssertEqual(mounted.model.reviewSubmission, .accept)
        let answered = await waitUntil(mounted.host) { mounted.bridge.decisions.count == 1 }
        XCTAssertTrue(answered, "Accept sends exactly one review answer")
        XCTAssertEqual(mounted.bridge.decisions.first?.id, "synthetic-summary-review")

        try finishReview(mounted.bridge, address: LandingWire.folder, reviewTimedOut: false)
        let refreshStarted = await waitUntil(mounted.host) { mounted.gate.loads == 1 }
        XCTAssertTrue(refreshStarted, "Completion starts one catalog refresh")
        mounted.gate.release()
        let refreshed = await waitUntil(mounted.host) {
            !mounted.recordings.isRefreshing
                && mounted.recordings.rows.contains { $0.id == LandingWire.folder }
        }
        XCTAssertTrue(refreshed, "The accepted recording appears in the refreshed catalog")
        await drain(mounted.host)

        let tree = LandingAccessibility(mounted.host)
        XCTAssertTrue(tree.identifiers.contains("scarecrow.page.capture"), tree.diagnostic)
        XCTAssertFalse(tree.identifiers.contains("scarecrow.page.recordings"), tree.diagnostic)
        XCTAssertFalse(tree.identifiers.contains("scarecrow.summary-review"), tree.diagnostic)
        XCTAssertNil(mounted.model.pendingDecision)
        XCTAssertNil(mounted.model.startGateReason.map(\.message), "Start must not be gated after Accept")
        XCTAssertTrue(mounted.model.canStart)
        let ring = await ScarecrowHostingAccessibility.element("scarecrow.captureRing", in: mounted.host)
        let startControl = try XCTUnwrap(ring, tree.diagnostic)
        XCTAssertEqual(ScarecrowHostingAccessibility.isEnabled(startControl), true)
        XCTAssertEqual(mounted.model.finishedRecordingAddress, LandingWire.folder)
        XCTAssertNil(mounted.recordings.openRequest, "Accept must not request a library landing")
        XCTAssertTrue(mounted.bridge.documentReads.isEmpty, "No recording document opens on Accept")
    }
}
