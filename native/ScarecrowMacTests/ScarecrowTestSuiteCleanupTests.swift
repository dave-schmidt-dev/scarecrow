import XCTest

/// Pins the shared suite teardown: it must delete the plist a suite created,
/// not just empty it (A3-SUITE-PLIST-RESIDUE).
final class ScarecrowTestSuiteCleanupTests: XCTestCase {
    private func waitForPlist(_ url: URL, exists: Bool) -> Bool {
        let deadline = Date().addingTimeInterval(5)
        while Date() < deadline {
            if FileManager.default.fileExists(atPath: url.path) == exists { return true }
            Thread.sleep(forTimeInterval: 0.05)
        }
        return FileManager.default.fileExists(atPath: url.path) == exists
    }

    func testRemoveDeletesThePlistTheSuiteCreated() throws {
        let suite = "ScarecrowTestSuiteCleanup.\(UUID().uuidString)"
        let url = ScarecrowTestSuite.plistURL(for: suite)
        XCTAssertFalse(FileManager.default.fileExists(atPath: url.path))
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defaults.set("value", forKey: "key")
        defaults.synchronize()
        XCTAssertTrue(waitForPlist(url, exists: true), "Suite never wrote a plist; the test would prove nothing")

        ScarecrowTestSuite.remove(defaults, suite: suite)

        XCTAssertTrue(waitForPlist(url, exists: false), "Teardown left \(url.lastPathComponent) behind")
        XCTAssertNil(defaults.object(forKey: "key"))
    }

    func testPlainRemovePersistentDomainLeavesThePlistBehind() throws {
        // Guards the premise: if the system ever deletes the plist itself, the
        // helper is redundant and this test says so.
        let suite = "ScarecrowTestSuiteCleanup.\(UUID().uuidString)"
        let url = ScarecrowTestSuite.plistURL(for: suite)
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defaults.set("value", forKey: "key")
        defaults.synchronize()
        XCTAssertTrue(waitForPlist(url, exists: true))
        defaults.removePersistentDomain(forName: suite)
        defaults.synchronize()
        defer { try? FileManager.default.removeItem(at: url) }
        XCTAssertFalse(waitForPlist(url, exists: false), "removePersistentDomain now deletes the plist; drop ScarecrowTestSuite")
    }
}
