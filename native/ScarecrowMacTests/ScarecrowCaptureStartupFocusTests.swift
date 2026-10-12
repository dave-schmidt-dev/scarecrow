import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowCaptureStartupFocusTests: XCTestCase {
    // SwiftUI resolves defaultFocus when macOS activates a window. This
    // headless regression checks the production target policy without making
    // a fixture window key or disturbing the user's foreground app.
    func testReadyCaptureDefaultsToTheStartActionInsteadOfTheResizeDivider() {
        XCTAssertEqual(
            ScarecrowMacContentView.initialCaptureFocusTarget(canStart: true),
            .startAction)
        XCTAssertNotEqual(
            ScarecrowMacContentView.initialCaptureFocusTarget(canStart: true),
            .summaryResize)
    }

    func testCaptureWhileConnectingDefaultsToNavigationInsteadOfTheResizeDivider() {
        XCTAssertEqual(
            ScarecrowMacContentView.initialCaptureFocusTarget(canStart: false),
            .captureNavigation)
        XCTAssertNotEqual(
            ScarecrowMacContentView.initialCaptureFocusTarget(canStart: false),
            .summaryResize)
    }

    func testSidebarDestinationsHaveDistinctNavigationFocusTargets() {
        let destinations = ScarecrowMacContentView.availableDestinations
        let targets = destinations.map(ScarecrowMacContentView.navigationFocusTarget(for:))

        XCTAssertEqual(Set(targets).count, destinations.count)
        XCTAssertEqual(ScarecrowMacContentView.navigationFocusTarget(for: .capture), .captureNavigation)
        XCTAssertEqual(ScarecrowMacContentView.navigationFocusTarget(for: .recordings), .otherNavigation(.recordings))
        XCTAssertEqual(ScarecrowMacContentView.navigationFocusTarget(for: .settings), .otherNavigation(.settings))
    }
}
