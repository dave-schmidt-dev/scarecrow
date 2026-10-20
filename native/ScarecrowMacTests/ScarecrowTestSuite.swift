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

    /// Remove every key in `suite`, flush it to disk, then delete its plist.
    ///
    /// - Parameters:
    ///   - defaults: The defaults object the test opened for the suite.
    ///   - suite: The suite (preference domain) name.
    static func remove(_ defaults: UserDefaults, suite: String) {
        defaults.removePersistentDomain(forName: suite)
        defaults.synchronize()
        try? FileManager.default.removeItem(at: plistURL(for: suite))
    }
}
