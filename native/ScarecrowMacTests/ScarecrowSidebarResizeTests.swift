import XCTest
@_spi(Testing) @testable import ScarecrowMac

/// The sidebar divider drag decides its drawn width and its resting width with
/// pure functions. Before 1bf5a81 the drag read the snapped width, so crossing
/// the 150 pt label threshold mid-gesture jumped the sidebar to the 64 pt rail
/// under a cursor still at 149 and bounced it back on the next delta.
@MainActor
final class ScarecrowSidebarResizeTests: XCTestCase {
    private typealias View = ScarecrowMacContentView

    /// Plays one drag the way the gesture handler does: the start width is the
    /// drawn width when the first delta arrives; every delta sets the live
    /// width; release snaps once.
    private func drag(from stored: CGFloat, translations: [CGFloat])
        -> (drawn: [CGFloat], released: CGFloat) {
        var live: CGFloat?
        var start: CGFloat?
        var drawn: [CGFloat] = []
        for translation in translations {
            let begin = start ?? View.drawnSidebarWidth(stored: stored, dragging: live)
            start = begin
            live = View.liveSidebarDragWidth(start: begin, translation: translation)
            drawn.append(View.drawnSidebarWidth(stored: stored, dragging: live))
        }
        let finished = live ?? View.drawnSidebarWidth(stored: stored, dragging: nil)
        return (drawn, View.releasedSidebarWidth(finished: finished))
    }

    func testDragAcrossLabelThresholdTracksTheCursorWithoutSnappingMidGesture() {
        let threshold = View.sidebarLabelThreshold
        XCTAssertEqual(threshold, 150)
        // 208 -> 151 -> 150 -> 149 -> 100 -> 149 -> 151 in cumulative translations.
        let translations: [CGFloat] = [-30, -57, -58, -59, -108, -59, -57]
        let result = drag(from: 208, translations: translations)
        XCTAssertEqual(result.drawn, [178, 151, 150, 149, 100, 149, 151],
                       "The drawn width must equal the live width at every delta")
        for width in result.drawn {
            XCTAssertNotEqual(width, View.sidebarRailWidth,
                              "Mid-drag width snapped to the rail at \(width)")
        }
        zip(result.drawn, result.drawn.dropFirst()).forEach { previous, next in
            XCTAssertLessThan(abs(next - previous), 60, "Sidebar jumped between deltas: \(previous) -> \(next)")
        }
        XCTAssertEqual(result.released, 151, "Released above the threshold keeps the dragged width")
    }

    func testReleaseSnapsToRailOnlyBelowTheThreshold() {
        XCTAssertEqual(drag(from: 208, translations: [-59]).released, View.sidebarRailWidth)
        XCTAssertEqual(drag(from: 208, translations: [-100, -58]).released, 150)
        XCTAssertEqual(View.releasedSidebarWidth(finished: 149.9), View.sidebarRailWidth)
        XCTAssertEqual(View.releasedSidebarWidth(finished: 150), 150)
    }

    func testDragOutOfTheRailIsNotSnappedBackAndStaysClamped() {
        let fromRail = drag(from: View.sidebarRailWidth, translations: [20, 60, 85, 86, 400])
        XCTAssertEqual(fromRail.drawn, [84, 124, 149, 150, View.sidebarMaxWidth],
                       "A drag out of the rail must follow the cursor through the threshold")
        XCTAssertEqual(fromRail.released, View.sidebarMaxWidth)
        let intoRail = drag(from: 208, translations: [-500])
        XCTAssertEqual(intoRail.drawn, [View.sidebarRailWidth])
    }

    func testWithoutADragTheStoredWidthStillResolvesAndSnaps() {
        XCTAssertEqual(View.drawnSidebarWidth(stored: 100, dragging: nil), View.sidebarRailWidth)
        XCTAssertEqual(View.drawnSidebarWidth(stored: 180, dragging: nil), 180)
        XCTAssertEqual(View.drawnSidebarWidth(stored: 100, dragging: 149), 149,
                       "An in-flight drag overrides the snapped stored width")
    }
}
