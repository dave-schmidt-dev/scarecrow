import CryptoKit
import Foundation
import SwiftUI
import XCTest
@testable @_spi(Testing) import ScarecrowMac
@_spi(Testing) import ScarecrowShared

final class ScarecrowCaptureSidebarCollapseTests: XCTestCase {
    func testCaptureRootMeasuresTheHostingWindowProposalRatherThanChildFittingWidth() {
        // The old preference lived below the content tree, so a 390pt pane and
        // its intrinsic detail could report a fitting width wider than this
        // hosting window. The root measurement must retain the real proposal.
        let ownerWindowWidth: CGFloat = 1150
        XCTAssertEqual(
            ScarecrowMacContentView.captureContentWidth(windowProposal: ownerWindowWidth),
            ownerWindowWidth)

        let minimumWindowWidth: CGFloat = 720
        XCTAssertEqual(
            ScarecrowMacContentView.captureContentWidth(windowProposal: minimumWindowWidth),
            minimumWindowWidth)
    }

    func testParticipantsShowNoNoteSyntaxToTheOwner() {
        // Rows replace the old `mic:… sys:…` example: the owner sees names and a side choice.
        let speakers = ScarecrowMacAnnotationCategory.speakers
        XCTAssertEqual(speakers.prompt, "Name")
        for copy in [speakers.prompt, speakers.purpose, ScarecrowParticipantRow.sidesHelp] {
            XCTAssertFalse(copy.contains("mic:") || copy.contains("sys:"), copy)
        }
    }

    func testSidebarToggleSwitchesBetweenRailAndLabeledWidthNeverHiding() {
        let rail = ScarecrowMacContentView.sidebarRailWidth
        XCTAssertEqual(ScarecrowMacContentView.toggledSidebarWidth(current: 208, lastLabeled: 208), rail)
        XCTAssertEqual(ScarecrowMacContentView.toggledSidebarWidth(current: rail, lastLabeled: 190), 190)
        XCTAssertEqual(ScarecrowMacContentView.toggledSidebarWidth(current: rail, lastLabeled: 10),
                       ScarecrowMacContentView.sidebarLabelThreshold)
        XCTAssertEqual(ScarecrowMacContentView.toggledSidebarWidth(current: rail, lastLabeled: 900),
                       ScarecrowMacContentView.sidebarMaxWidth)
        XCTAssertEqual(ScarecrowMacContentView.resolvedSidebarWidth(stored: 100), rail)
    }

    func testTimelineMergesTranscriptBucketsAndSavedAnnotationsWithEqualTimeOrderAndEmptyFlagRendering() {
        // Transcript buckets at 0s, 5s, 15s (late arrival of 10s will happen later)
        let bucket0 = ScarecrowTranscriptBucket(index: 0, microphone: ["Hello world"])
        let bucket1 = ScarecrowTranscriptBucket(index: 1, microphone: ["Second slice"])
        let bucket3 = ScarecrowTranscriptBucket(index: 3, microphone: ["Fourth slice"])

        // Annotations:
        // 1. Equal-time at 0s: Context empty (moment flagged)
        let contextEmpty = ScarecrowMacSavedAnnotation(
            id: UUID(), command: "context", text: "", elapsed: 0.0)
        // 2. Annotation at 3.0s: Note
        let noteMid = ScarecrowMacSavedAnnotation(
            id: UUID(), command: "note", text: "Team aligned", elapsed: 3.0)
        // 3. Equal-time at 5.0s: Task empty (moment flagged)
        let taskEmpty = ScarecrowMacSavedAnnotation(
            id: UUID(), command: "task", text: "", elapsed: 5.0)
        // 4. Equal-time at 5.0s: Task nonempty
        let taskFull = ScarecrowMacSavedAnnotation(
            id: UUID(), command: "task", text: "Send slides", elapsed: 5.0)
        // 5. Annotation at 12.0s: Speakers
        let speakersAnn = ScarecrowMacSavedAnnotation(
            id: UUID(), command: "speaker", text: "mic:Dave sys:Mike", elapsed: 12.0)

        // Empty flag rendering checks
        XCTAssertEqual(contextEmpty.categoryTag, "[CONTEXT]")
        XCTAssertEqual(contextEmpty.displayBody, "Moment flagged")
        XCTAssertEqual(contextEmpty.displayLine, "[CONTEXT] Moment flagged")

        XCTAssertEqual(taskEmpty.categoryTag, "[TASK]")
        XCTAssertEqual(taskEmpty.displayBody, "Moment flagged")
        XCTAssertEqual(taskEmpty.displayLine, "[TASK] Moment flagged")

        XCTAssertEqual(taskFull.categoryTag, "[TASK]")
        XCTAssertEqual(taskFull.displayBody, "Send slides")
        XCTAssertEqual(taskFull.displayLine, "[TASK] Send slides")

        XCTAssertEqual(noteMid.categoryTag, "[NOTE]")
        XCTAssertEqual(noteMid.displayBody, "Team aligned")

        XCTAssertEqual(speakersAnn.categoryTag, "[SPEAKERS]")
        XCTAssertEqual(speakersAnn.displayBody, "mic:Dave sys:Mike")

        // Non-flag category with empty text does NOT render "Moment flagged"
        let emptyNote = ScarecrowMacSavedAnnotation(
            id: UUID(), command: "note", text: "", elapsed: 1.0)
        XCTAssertEqual(emptyNote.displayBody, "")

        // Timeline merge before late bucket arrives
        let initialBuckets = [bucket0, bucket1, bucket3]
        let allAnnotations = [contextEmpty, noteMid, taskEmpty, taskFull, speakersAnn]

        let timeline = ScarecrowMacTimelineItem.merge(
            buckets: initialBuckets, annotations: allAnnotations)

        // Expected order:
        // 0.0s: contextEmpty (annotation before bucket in equal-time order)
        // 0.0s: bucket0
        // 3.0s: noteMid
        // 5.0s: taskEmpty (annotations before bucket in equal-time order, keeping annotation order)
        // 5.0s: taskFull
        // 5.0s: bucket1
        // 12.0s: speakersAnn
        // 15.0s: bucket3
        XCTAssertEqual(timeline.count, 8)
        XCTAssertEqual(timeline[0].id, "annotation-\(contextEmpty.id.uuidString)")
        XCTAssertEqual(timeline[1].id, "bucket-0")
        XCTAssertEqual(timeline[2].id, "annotation-\(noteMid.id.uuidString)")
        XCTAssertEqual(timeline[3].id, "annotation-\(taskEmpty.id.uuidString)")
        XCTAssertEqual(timeline[4].id, "annotation-\(taskFull.id.uuidString)")
        XCTAssertEqual(timeline[5].id, "bucket-1")
        XCTAssertEqual(timeline[6].id, "annotation-\(speakersAnn.id.uuidString)")
        XCTAssertEqual(timeline[7].id, "bucket-3")

        // Now simulate a late-arriving transcript line at elapsed 10.0s (bucket 2)
        let bucket2Late = ScarecrowTranscriptBucket(index: 2, microphone: ["Late third slice"])
        let updatedBuckets = [bucket0, bucket1, bucket2Late, bucket3]

        let timelineWithLateArrival = ScarecrowMacTimelineItem.merge(
            buckets: updatedBuckets, annotations: allAnnotations)

        // bucket2 is at 10.0s, which is BEFORE speakersAnn at 12.0s!
        // Chronological order is strictly preserved with saved annotations.
        XCTAssertEqual(timelineWithLateArrival.count, 9)
        XCTAssertEqual(timelineWithLateArrival[6].id, "bucket-2")
        XCTAssertEqual(timelineWithLateArrival[7].id, "annotation-\(speakersAnn.id.uuidString)")
        XCTAssertEqual(timelineWithLateArrival[8].id, "bucket-3")
    }
}
