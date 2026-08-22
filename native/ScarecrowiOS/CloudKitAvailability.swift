import Foundation

/// Whether this build may talk to CloudKit at all, decided before anything
/// tries to.
///
/// This exists because of one measured fact: `CKContainer(identifier:)` with an
/// id the entitlements do not carry **crashes** at `__allocating_init`.  It does
/// not return nil and it does not throw, so there is no recovering from asking
/// wrongly — the question has to be settled before the ask.
///
/// On iOS there is no runtime way to settle it.  `SecTaskCopyValueForEntitlement`
/// is macOS-only (it does not exist in the iOS SDK — a build error, not a
/// deprecation), and the embedded entitlements are not readable from the bundle.
/// So the signal is build-time: an Info.plist key set by the same configuration
/// that adds the entitlement.
///
/// That makes the two settings a pair that can disagree, and a disagreement in
/// one direction crashes on launch.  A key with no entitlement is therefore not
/// left to discipline: `tests/test_cloudkit_entitlement_pairing.py` fails the
/// gate if the project declares one without the other.
public enum CloudKitAvailability {
    /// The Info.plist key the build sets alongside the entitlement.
    public static let containerKey = "ScarecrowCloudKitContainer"

    /// The container identifier this build may use, or nil.
    ///
    /// Takes the lookup as a parameter rather than reading `Bundle.main`
    /// directly, because in a test target `Bundle.main` is the *test* bundle:
    /// a function that read it internally would be asking about the wrong
    /// bundle in every test and could only ever return nil, which is one of the
    /// two answers.  A test that cannot distinguish "correct" from "always nil"
    /// is not testing anything.
    public static func containerIdentifier(
        lookup: (String) -> Any? = { Bundle.main.object(forInfoDictionaryKey: $0) }
    ) -> String? {
        guard let raw = lookup(containerKey) as? String else { return nil }
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        // An empty or whitespace-only value is what an unsubstituted build
        // setting leaves behind (`INFOPLIST_KEY_X = ""` or `$(UNSET_VAR)`), and
        // handing that to `CKContainer` is the crash this type exists to avoid.
        // "Present but blank" is not a container id; it is the absence of one.
        return trimmed.isEmpty ? nil : trimmed
    }
}
