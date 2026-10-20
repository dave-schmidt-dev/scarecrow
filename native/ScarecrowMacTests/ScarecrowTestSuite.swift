import Foundation
import XCTest

/// Teardown for throwaway `UserDefaults` suites created by native unit tests.
///
/// `removePersistentDomain(forName:)` empties a suite but leaves its (empty)
/// plist in `~/Library/Preferences`, so every run adds one file per suite.
/// `remove(_:suite:)` also deletes that plist; tests call it instead of
/// `removePersistentDomain` directly.
///
/// cfprefsd writes a removed domain's empty plist once more on its next
/// flush, which can come seconds after the test ended, so a delete at
/// teardown alone does not stick. Every removed suite is therefore also
/// recorded, and `sweep` deletes the recorded plists again once cfprefsd has
/// been quiet for longer than a flush interval; it runs when the test bundle
/// finishes. A delete after that rewrite stays deleted.
enum ScarecrowTestSuite {
    // Guarded by `lock`.
    private static let lock = NSLock()
    nonisolated(unsafe) private static var recorded: Set<String> = []
    nonisolated(unsafe) private static var observing = false

    /// The plist file backing `suite` in the current user's preferences folder.
    static func plistURL(for suite: String) -> URL {
        FileManager.default.urls(for: .libraryDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("Preferences", isDirectory: true)
            .appendingPathComponent("\(suite).plist")
    }

    /// Whether `suite` is a throwaway test suite: its name ends in a UUID.
    ///
    /// Only such names are deleted from disk, so a mistyped call can never
    /// remove the app's real preference domain or another app's plist.
    static func isThrowaway(_ suite: String) -> Bool {
        suite.count > 36 && UUID(uuidString: String(suite.suffix(36))) != nil
    }

    /// Remove every key in `suite`, flush it to disk, then delete its plist.
    ///
    /// The plist is deleted only for throwaway (UUID-suffixed) suites; any
    /// other name is emptied exactly as `removePersistentDomain` would.
    ///
    /// - Parameters:
    ///   - defaults: The defaults object the test opened for the suite.
    ///   - suite: The suite (preference domain) name.
    static func remove(_ defaults: UserDefaults, suite: String) {
        defaults.removePersistentDomain(forName: suite)
        defaults.synchronize()
        guard isThrowaway(suite) else { return }
        try? FileManager.default.removeItem(at: plistURL(for: suite))
        record(suite)
    }

    /// Record a throwaway `suite` whose plist `sweep` deletes again later.
    static func record(_ suite: String) {
        guard isThrowaway(suite) else { return }
        lock.lock()
        defer { lock.unlock() }
        recorded.insert(suite)
        if !observing {
            observing = true
            XCTestObservationCenter.shared.addTestObserver(BundleSweeper())
        }
    }

    /// Delete every recorded plist until none has come back for `quiet`
    /// seconds, giving up after `limit` seconds.
    ///
    /// - Returns: Whether the recorded plists stayed deleted for `quiet`.
    @discardableResult
    static func sweep(quiet: TimeInterval = 12, limit: TimeInterval = 45) -> Bool {
        lock.lock()
        let urls = recorded.map(plistURL(for:))
        lock.unlock()
        let start = Date()
        var lastDelete = start
        while Date().timeIntervalSince(start) < limit {
            for url in urls where FileManager.default.fileExists(atPath: url.path) {
                try? FileManager.default.removeItem(at: url)
                lastDelete = Date()
            }
            if Date().timeIntervalSince(lastDelete) >= quiet { return true }
            Thread.sleep(forTimeInterval: 0.25)
        }
        return false
    }

    private final class BundleSweeper: NSObject, XCTestObservation {
        func testBundleDidFinish(_ testBundle: Bundle) {
            ScarecrowTestSuite.sweep()
        }
    }
}
