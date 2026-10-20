import XCTest

/// Pins the shared suite teardown: it must delete the plist a suite created,
/// not just empty it (A3-SUITE-PLIST-RESIDUE).
final class ScarecrowTestSuiteCleanupTests: XCTestCase {
    private func waitForPlist(_ url: URL, exists: Bool, timeout: TimeInterval) -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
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
        XCTAssertTrue(waitForPlist(url, exists: true, timeout: 5),
                      "Suite never wrote a plist; the test would prove nothing")

        ScarecrowTestSuite.remove(defaults, suite: suite)

        XCTAssertTrue(waitForPlist(url, exists: false, timeout: 5), "Teardown left \(url.lastPathComponent) behind")
        // cfprefsd rewrites a removed domain's empty plist on its next flush,
        // seconds later; the sweep deletes it again once cfprefsd is quiet.
        XCTAssertTrue(ScarecrowTestSuite.sweep(), "Recorded plists kept coming back")
        XCTAssertFalse(waitForPlist(url, exists: true, timeout: 1),
                       "\(url.lastPathComponent) reappeared after the sweep")
        XCTAssertNil(defaults.object(forKey: "key"))
    }

    func testOnlyUUIDSuffixedSuitesAreDeletedFromDisk() {
        XCTAssertTrue(ScarecrowTestSuite.isThrowaway("scarecrow-mac-pair-\(UUID().uuidString)"))
        XCTAssertTrue(ScarecrowTestSuite.isThrowaway("ScarecrowRecoveryNotice.\(UUID().uuidString)"))
        XCTAssertFalse(ScarecrowTestSuite.isThrowaway("com.zerodelta.scarecrow"))
        XCTAssertFalse(ScarecrowTestSuite.isThrowaway(UUID().uuidString), "A bare UUID has no test prefix")
        XCTAssertFalse(ScarecrowTestSuite.isThrowaway("ScarecrowMacSidebarWidth"))
    }

    func testPlainRemovePersistentDomainLeavesThePlistBehind() throws {
        // Guards the premise: if the system ever deletes the plist itself, the
        // helper is redundant and this test says so.
        let suite = "ScarecrowTestSuiteCleanup.\(UUID().uuidString)"
        let url = ScarecrowTestSuite.plistURL(for: suite)
        let defaults = try XCTUnwrap(UserDefaults(suiteName: suite))
        defer {
            try? FileManager.default.removeItem(at: url)
            ScarecrowTestSuite.record(suite)  // the bundle-end sweep catches the rewrite
        }
        defaults.set("value", forKey: "key")
        defaults.synchronize()
        XCTAssertTrue(waitForPlist(url, exists: true, timeout: 5))
        defaults.removePersistentDomain(forName: suite)
        defaults.synchronize()
        XCTAssertFalse(waitForPlist(url, exists: false, timeout: 1),
                       "removePersistentDomain now deletes the plist; drop ScarecrowTestSuite")
    }
}
