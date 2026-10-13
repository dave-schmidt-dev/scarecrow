import AppKit
import XCTest
@testable import ScarecrowMac

/// Drives the real `Anchor` inside a real flipped `NSScrollView` (like SwiftUI's), headlessly:
/// owner input is simulated with the same notifications AppKit posts, and positions are read
/// from the `NSClipView` bounds, never the accessibility tree.
@MainActor
final class ScarecrowScrollFollowObserverTests: XCTestCase {
    private typealias Anchor = ScarecrowScrollFollowObserver.Anchor

    private final class FlippedView: NSView { override var isFlipped: Bool { true } }

    private final class Recorder {
        var scrolls: [Bool] = []
        var viewport: [(scrolling: Bool, atBottom: Bool)] = []
        var programmatic = 0
    }

    private struct Pane {
        let window: NSWindow
        let scroll: NSScrollView
        let document: NSView
        let anchor: Anchor
        let recorder: Recorder
        var clip: NSClipView { scroll.contentView }
    }

    private func makePane(_ paneID: String, documentHeight: CGFloat = 900) -> Pane {
        let window = NSWindow(contentRect: .init(x: 0, y: 0, width: 300, height: 300),
                              styleMask: [.borderless], backing: .buffered, defer: false)
        window.isReleasedWhenClosed = false
        let scroll = NSScrollView(frame: .init(x: 0, y: 0, width: 300, height: 300))
        let document = FlippedView(frame: .init(x: 0, y: 0, width: 300, height: documentHeight))
        let anchor = Anchor(frame: document.bounds)
        anchor.paneID = paneID
        let recorder = Recorder()
        anchor.onScroll = { recorder.scrolls.append($0) }
        anchor.onViewportScroll = { recorder.viewport.append(($0, $1)) }
        anchor.onProgrammaticScroll = { recorder.programmatic += 1 }
        document.addSubview(anchor)
        scroll.documentView = document
        window.contentView = scroll
        addTeardownBlock { @MainActor in window.contentView = nil; window.close() }
        return Pane(window: window, scroll: scroll, document: document, anchor: anchor, recorder: recorder)
    }

    private func move(_ pane: Pane, to y: CGFloat) {
        pane.clip.scroll(to: .init(x: 0, y: y))
        pane.scroll.reflectScrolledClipView(pane.clip)
    }

    private func post(_ name: Notification.Name, _ pane: Pane) {
        NotificationCenter.default.post(name: name, object: pane.scroll)
    }

    /// Lets the anchor's queued main-queue restore run, well inside the 250 ms input window.
    private func drain() async {
        for _ in 0..<5 {
            spin()
            try? await Task.sleep(for: .milliseconds(2))
        }
    }

    private func spin() {
        _ = RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.005))
    }

    /// The anchor's reading position is 100 and no owner input is active.
    private func idleAt100(_ paneID: String) -> Pane {
        let pane = makePane(paneID)
        pane.anchor.preservePosition = true
        move(pane, to: 100)
        post(NSScrollView.willStartLiveScrollNotification, pane)
        post(NSScrollView.didEndLiveScrollNotification, pane)
        return pane
    }

    // MARK: F1: restore versus the owner's gesture

    func testRestoreNeverSnapsBackToAStaleOriginMidGesture() async {
        let pane = makePane("observer-mid-gesture")
        pane.anchor.preservePosition = true
        move(pane, to: 100)
        post(NSScrollView.willStartLiveScrollNotification, pane)
        // A live append's updateNSView queues a restore; live-scroll ticks keep moving the clip.
        pane.anchor.restoreReadingPositionAfterLayout()
        move(pane, to: 200)
        post(NSScrollView.didLiveScrollNotification, pane)
        await drain()
        XCTAssertEqual(pane.clip.bounds.origin.y, 200, accuracy: 0.5,
                       "A restore queued before the gesture's later ticks must not pull the clip back")
    }

    func testRestoreQueuedMidGestureUsesTheCurrentOriginAfterTheGestureEnds() async {
        let pane = makePane("observer-ended-gesture")
        pane.anchor.preservePosition = true
        move(pane, to: 100)
        post(NSScrollView.willStartLiveScrollNotification, pane)
        pane.anchor.restoreReadingPositionAfterLayout()
        move(pane, to: 200)
        post(NSScrollView.didLiveScrollNotification, pane)
        post(NSScrollView.didEndLiveScrollNotification, pane)
        await drain()
        XCTAssertEqual(pane.clip.bounds.origin.y, 200, accuracy: 0.5,
                       "The restore targets where the owner left the reading position, not where it was queued")
    }

    func testRestoreStillReturnsALayoutShiftedClipToTheReadingPosition() async {
        let pane = idleAt100("observer-idle-restore")
        move(pane, to: 160)   // layout above the reader changed; no owner input
        pane.anchor.restoreReadingPositionAfterLayout()
        await drain()
        XCTAssertEqual(pane.clip.bounds.origin.y, 100, accuracy: 0.5)
    }

    func testRestoresLateBoundsNotificationIsNeverOwnerInput() async {
        let pane = idleAt100("observer-late-notification")
        move(pane, to: 160)
        pane.anchor.restoreReadingPositionAfterLayout()
        await drain()
        XCTAssertEqual(pane.clip.bounds.origin.y, 100, accuracy: 0.5)
        // The owner starts a gesture before the restore's own notification is delivered.
        pane.anchor.noteUserInput()
        let reports = (pane.recorder.scrolls.count, pane.recorder.viewport.count)
        NotificationCenter.default.post(name: NSView.boundsDidChangeNotification, object: pane.clip)
        XCTAssertEqual(pane.recorder.scrolls.count, reports.0, "The restore's own move is not a scroll")
        XCTAssertEqual(pane.recorder.viewport.count, reports.1)
        // A real owner move off the restored origin is still input.
        move(pane, to: 140)
        XCTAssertGreaterThan(pane.recorder.scrolls.count, reports.0)
    }

    func testOwnerMoveOntoAnOldRestoredOriginIsStillInput() async {
        let pane = idleAt100("observer-old-restore")
        move(pane, to: 160)
        pane.anchor.restoreReadingPositionAfterLayout()
        await drain()   // restored to 100
        move(pane, to: 180)   // layout moves the clip off the restored origin while idle
        pane.anchor.noteUserInput()
        let reports = pane.recorder.scrolls.count
        move(pane, to: 100)   // the owner scrolls back onto exactly that origin
        XCTAssertGreaterThan(pane.recorder.scrolls.count, reports)
    }

    // MARK: F2: owner move after the document grew mid-gesture

    private func gestureAtBottom(_ paneID: String) -> Pane {
        let pane = makePane(paneID)
        move(pane, to: 600)
        XCTAssertTrue(ScarecrowScrollFollowObserver.isAtBottom(pane.scroll))
        pane.anchor.noteUserInput()
        XCTAssertEqual(pane.recorder.viewport.count, 1)
        XCTAssertEqual(pane.recorder.viewport[0].atBottom, true, "Input starts while the clip is still at the bottom")
        return pane
    }

    func testOwnerMoveAwayFromTheBottomPausesFollowEvenAfterTheDocumentGrew() {
        let pane = gestureAtBottom("observer-grew-then-moved")
        pane.document.setFrameSize(.init(width: 300, height: 1100))   // an append resized the document
        move(pane, to: 400)
        let moved = pane.recorder.viewport.count
        XCTAssertGreaterThan(moved, 1, "The owner's move must be reported")
        XCTAssertEqual(pane.recorder.viewport.last?.scrolling, true)
        XCTAssertEqual(pane.recorder.viewport.last?.atBottom, false)
        XCTAssertFalse(ScarecrowTranscriptFollow.next(
            isFollowing: true, atBottom: false, userIsScrolling: true))
        // The accepted move refreshes the layout baseline, so later ticks are ordinary input.
        move(pane, to: 350)
        XCTAssertGreaterThan(pane.recorder.viewport.count, moved)
        XCTAssertEqual(pane.recorder.viewport.last?.atBottom, false)
    }

    func testDocumentResizeWithoutAnOriginChangeIsNotOwnerInput() {
        let pane = gestureAtBottom("observer-resize-only")
        pane.document.setFrameSize(.init(width: 300, height: 1100))
        NotificationCenter.default.post(name: NSView.boundsDidChangeNotification, object: pane.clip)
        XCTAssertEqual(pane.recorder.viewport.count, 1)
        XCTAssertEqual(pane.recorder.scrolls.count, 1)
    }

    func testKnownProgrammaticScrollIsNotOwnerInputAfterTheDocumentGrew() {
        let pane = gestureAtBottom("observer-programmatic")
        pane.document.setFrameSize(.init(width: 300, height: 1100))
        ScarecrowScrollFollowObserver.scrollProgrammatically(paneID: "observer-programmatic") {
            move(pane, to: 800)
        }
        XCTAssertEqual(pane.recorder.programmatic, 1)
        XCTAssertEqual(pane.recorder.viewport.count, 1, "Follow's own scroll never reports as the owner")
        XCTAssertEqual(pane.recorder.scrolls.count, 1)
    }
}
