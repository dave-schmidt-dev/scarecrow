import XCTest
@testable import ScarecrowMac

@MainActor
final class ScarecrowVersionLabelTests: XCTestCase {
    func testLabelShowsVersionAndBuild() {
        let info: [String: Any] = ["CFBundleShortVersionString": "0.4.1", "CFBundleVersion": "7"]
        XCTAssertEqual(ScarecrowMacContentView.versionLabel(info: info), "0.4.1 (7)")
    }

    func testLabelDegradesWithoutBuildOrInfo() {
        XCTAssertEqual(ScarecrowMacContentView.versionLabel(info: ["CFBundleShortVersionString": "0.4.1"]), "0.4.1")
        XCTAssertEqual(ScarecrowMacContentView.versionLabel(info: nil), "?")
    }
}
