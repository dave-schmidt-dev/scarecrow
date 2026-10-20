import Foundation

/// Teardown for throwaway `UserDefaults` suites created by Mac unit tests.
///
/// `removePersistentDomain(forName:)` empties a suite but leaves its (empty)
/// plist in `~/Library/Preferences`, so every run adds one file per suite.
/// `remove(_:suite:)` also deletes that plist; tests call it instead of
/// `removePersistentDomain` directly.
enum ScarecrowTestSuite {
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
    }
}
