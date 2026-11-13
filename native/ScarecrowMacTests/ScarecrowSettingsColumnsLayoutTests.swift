import CoreGraphics
@testable import ScarecrowMac
import XCTest

final class ScarecrowSettingsColumnsLayoutTests: XCTestCase {
    private let layout = ScarecrowSettingsColumnsLayout(
        minimumColumnWidth: 380, maximumColumnWidth: 660, maximumColumns: 3, spacing: 20)

    func testShortCardIsFollowedDirectlyByTheNextCardInItsColumn() {
        // Short Appearance card beside a tall Recording defaults card: the
        // third card goes under the short one with no row gap.
        let result = layout.arrange(width: 800, count: 3) { _ in [120, 900, 300] }
        XCTAssertEqual(result.columnsUsed, 2)
        XCTAssertEqual(result.origins[0], CGPoint(x: 0, y: 0))
        XCTAssertEqual(result.origins[1], CGPoint(x: result.columnWidth + 20, y: 0))
        XCTAssertEqual(result.origins[2], CGPoint(x: 0, y: 140))
        XCTAssertEqual(result.height, 900)
    }

    func testColumnCountFollowsWidthWithinLimits() {
        XCTAssertEqual(layout.columnCount(for: 300), 1)
        XCTAssertEqual(layout.columnCount(for: 779), 1)
        XCTAssertEqual(layout.columnCount(for: 780), 2)
        XCTAssertEqual(layout.columnCount(for: 1180), 3)
        XCTAssertEqual(layout.columnCount(for: 5000), 3)
    }

    func testColumnWidthIsCappedAndOneNarrowColumnFillsTheWindow() {
        XCTAssertEqual(layout.arrange(width: 5000, count: 1) { _ in [10] }.columnWidth, 660)
        XCTAssertEqual(layout.arrange(width: 300, count: 1) { _ in [10] }.columnWidth, 300)
    }

    func testEmptyCardTakesNoSpace() {
        let result = layout.arrange(width: 380, count: 3) { _ in [100, 0, 50] }
        XCTAssertEqual(result.origins[2], CGPoint(x: 0, y: 120))
        XCTAssertEqual(result.height, 170)
    }
}
