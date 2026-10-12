import Foundation
import XCTest
@testable import ScarecrowMac

final class ScarecrowSummaryHistoryTests: XCTestCase {
    private func summary(_ points: [ScarecrowLiveSummaryItem]) -> ScarecrowLiveSummary {
        ScarecrowLiveSummary(sessionID: "s", revision: 1, updatedAt: Date(),
            keyPoints: points, decisions: points, actionItems: points, openQuestions: points)
    }

    func testRecentSixRetainCompleteOrderedOlderHistoryAndCommitments() {
        let points = (0..<20).map { ScarecrowLiveSummaryItem("Point \($0)", t: Double($0), id: "p\($0)") }
        let value = summary(points)
        XCTAssertEqual(value.recentKeyPoints, Array(points.suffix(6)))
        XCTAssertEqual(value.olderKeyPoints, Array(points.prefix(14)))
        XCTAssertEqual(value.keyPoints, points)
        XCTAssertEqual(value.decisions, points)
        XCTAssertEqual(value.actionItems, points)
        XCTAssertEqual(value.openQuestions, points)
        XCTAssertEqual(ScarecrowLiveSummary.itemIdentities(value.olderKeyPoints),
                       Array(ScarecrowLiveSummary.itemIdentities(points).prefix(14)))
    }

    func testEarlierNoteStampDoesNotDisplaceLatestConversationAndLegacyUsesArrival() {
        let points = (0..<8).map { ScarecrowLiveSummaryItem("Point \($0)", t: Double($0 + 100)) }
        let earlierNote = ScarecrowLiveSummaryItem("Earlier note", t: 4, id: "note")
        let value = summary(points + [earlierNote])
        XCTAssertEqual(value.recentKeyPoints, Array(points.suffix(6)))
        XCTAssertEqual(value.olderKeyPoints, Array(points.prefix(2)) + [earlierNote])
        let legacy = (0..<9).map { ScarecrowLiveSummaryItem("Legacy \($0)") }
        XCTAssertEqual(summary(legacy).recentKeyPoints, Array(legacy.suffix(6)))
    }

    func testOpeningOlderHistoryPausesFollowUntilExplicitJump() {
        var history = ScarecrowSummaryHistory()
        XCTAssertTrue(history.isFollowing)
        history.toggle()
        XCTAssertTrue(history.isExpanded)
        XCTAssertFalse(history.isFollowing)
        history.toggle()
        XCTAssertFalse(history.isExpanded)
        XCTAssertFalse(history.isFollowing)
        history.jumpToLatest()
        XCTAssertFalse(history.isExpanded)
        XCTAssertTrue(history.isFollowing)
    }

    @MainActor
    func testWarningsComposeAndAnnotationRefreshRemainsTruthful() throws {
        let value = try ScarecrowLiveSummary.decode([
            "session_id": "s", "revision": 3, "updated_at": 100,
            "warnings": ["summary_gap", "attribution_may_lag", "annotations_unavailable", "unknown"],
            "annotation_status": [["status": "pending"], ["status": "failed"]]])
        XCTAssertEqual(value.warnings, ["annotations_unavailable", "attribution_may_lag", "summary_gap"])
        XCTAssertTrue(value.annotationRefreshPending)
        XCTAssertTrue(value.annotationRefreshFailed)
        XCTAssertEqual(ScarecrowLiveSummaryPanel.annotationMessage(pending: true, failed: true),
                       "Some notes and tasks could not be folded in; others are waiting to refresh.")
        XCTAssertEqual(ScarecrowLiveSummaryPanel.annotationMessage(pending: false, failed: true),
                       "Some notes and tasks could not be folded in. Edit them to retry.")
        for warning in value.warnings { XCTAssertNotNil(ScarecrowLiveSummaryPanel.statusMessage(warning)) }
        let changed = ScarecrowLiveSummaryItem("Edited text", t: 3, id: "stable")
        XCTAssertEqual(ScarecrowLiveSummary.itemIdentities([changed]), ["id:stable#0"])
    }
    func testActivityOnlyDecodeRejectsContentAndUnboundedMetadata() throws {
        let frame: [String: Any] = ["session_id": "s", "revision": 1, "updated_at": 100, "activity_only": true,
            "status": "ok", "warnings": [] as [String], "annotation_status": [] as [[String: Any]], "activity": NSNull()]
        XCTAssertTrue(try ScarecrowLiveSummary.decode(frame).activityOnly)
        for key in ["sections", "stored_state", "history", "seed_sections", "summary_chunk", "summary_transport_error"] {
            var invalid = frame
            invalid[key] = [:] as [String: Any]
            XCTAssertThrowsError(try ScarecrowLiveSummary.decode(invalid))
        }
        var oversized = frame
        oversized["warnings"] = [String(repeating: "x", count: 8192)]
        XCTAssertThrowsError(try ScarecrowLiveSummary.decode(oversized))
        for key in ["status", "warnings", "annotation_status", "activity"] {
            var missing = frame
            missing.removeValue(forKey: key)
            XCTAssertThrowsError(try ScarecrowLiveSummary.decode(missing))
        }
        var invalidActivity = frame
        invalidActivity["activity"] = ["phase": "inference", "elapsed_seconds": -1]
        XCTAssertThrowsError(try ScarecrowLiveSummary.decode(invalidActivity))
        var invalidMarker = frame
        invalidMarker["activity_only"] = 1
        XCTAssertThrowsError(try ScarecrowLiveSummary.decode(invalidMarker))
    }

}
