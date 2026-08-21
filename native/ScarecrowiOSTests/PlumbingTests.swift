import XCTest

/// Proves the iOS target plumbing before any capture code exists: the shared
/// `SessionModel` source compiles into an unhosted iOS test bundle and runs on
/// the simulator.  If this fails, nothing further about iOS is trustworthy.
final class PlumbingTests: XCTestCase {
    @MainActor
    func testSharedSessionModelCompilesAndStartsReady() {
        let model = SessionModel()
        XCTAssertEqual(model.phase, .ready)
        XCTAssertTrue(model.canStart)
        XCTAssertFalse(model.canStop)
    }
}
