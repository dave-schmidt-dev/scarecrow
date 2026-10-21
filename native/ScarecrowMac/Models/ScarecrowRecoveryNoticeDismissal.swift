import CryptoKit
import Foundation

/// The set of interrupted recordings whose Capture banner the owner put away.
///
/// The banner stays hidden while every recording that needs recovery is in this
/// set, so trashing or recovering one never brings it back; only a recording
/// that was not there when it was dismissed does.
public struct ScarecrowRecoveryNoticeDismissal: Equatable, Sendable {
    /// Oldest ids are forgotten past this many; names are timestamps, so the newest survive.
    static let limit = 500

    public private(set) var dismissedIDs: Set<String>

    public init(dismissedIDs: Set<String> = []) {
        self.dismissedIDs = dismissedIDs
    }

    /// True when there is something to hide and all of it was dismissed before.
    public func hides(_ current: Set<String>) -> Bool {
        !current.isEmpty && current.isSubset(of: dismissedIDs)
    }

    public mutating func dismiss(_ current: Set<String>) {
        dismissedIDs.formUnion(current)
        if dismissedIDs.count > Self.limit {
            dismissedIDs = Set(dismissedIDs.sorted().suffix(Self.limit))
        }
    }
}

/// Keeps one library's dismissed set in `UserDefaults`, keyed by its folder.
public struct ScarecrowRecoveryNoticeDismissalStore {
    private let defaults: UserDefaults
    private let key: String

    public init(defaults: UserDefaults, root: URL) {
        self.defaults = defaults
        let digest = SHA256.hash(data: Data(root.standardizedFileURL.path.utf8))
        key = "scarecrow.recoveryNotice.dismissed.v1."
            + digest.prefix(8).map { String(format: "%02x", $0) }.joined()
    }

    public func load() -> ScarecrowRecoveryNoticeDismissal {
        let stored = defaults.stringArray(forKey: key) ?? []
        return .init(dismissedIDs: Set(stored))
    }

    public func save(_ dismissal: ScarecrowRecoveryNoticeDismissal) {
        defaults.set(dismissal.dismissedIDs.sorted(), forKey: key)
    }
}
