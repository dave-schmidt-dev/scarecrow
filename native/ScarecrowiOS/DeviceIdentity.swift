import Foundation

/// Where the recordings live.
///
/// Application Support, not Documents, and explicitly excluded from backup:
/// R6 forbids a session directory inside a sync container, and on iOS the
/// Documents directory is exactly what iCloud Backup and Files sync reach into.
/// A synchronisation daemon relocating a file under an open writer is INV-5 with
/// the operating system as the offending tool.
enum RecordingsLocation {
    /// Until First Unlock, pinned rather than inherited.
    ///
    /// This is already what iOS gives an app that declares nothing, so pinning
    /// it changes no behaviour today.  It is written down because the default
    /// is the platform's to change and this one is a decision: a recorder that
    /// took Complete Protection would stop recording when the screen locked,
    /// and would lose unattended upload outright, because the CloudKit daemon
    /// reads the archive at a time of its choosing with nobody holding the
    /// phone.  The cost accepted in exchange is that a powered-on phone, taken
    /// after its owner has unlocked it once, has readable recordings.
    ///
    /// Set on the directory rather than per file: on iOS the protection class
    /// of a directory is the default for files created inside it, so this
    /// reaches the transcript, the WAVs, and the `.active` marker without
    /// putting a `setAttributes` call in a write path.
    static let fileProtection: FileProtectionType = .completeUntilFirstUserAuthentication

    static let directoryAttributes: [FileAttributeKey: Any] = [
        .posixPermissions: 0o700,
        .protectionKey: fileProtection,
    ]

    /// The same class, for a file rather than a directory.  `0o600` and not the
    /// directory's `0o700`: an execute bit on a WAV or a chunk is meaningless,
    /// and a permission nobody needs is one nobody notices is there.
    static let fileAttributes: [FileAttributeKey: Any] = [
        .posixPermissions: 0o600,
        .protectionKey: fileProtection,
    ]

    static func root() throws -> URL {
        let base = try FileManager.default.url(
            for: .applicationSupportDirectory,
            in: .userDomainMask,
            appropriateFor: nil,
            create: true
        )
        var root = base.appendingPathComponent("Recordings", isDirectory: true)
        try FileManager.default.createDirectory(
            at: root,
            withIntermediateDirectories: true,
            attributes: directoryAttributes
        )
        // Also applied to a root that already exists, so a container created by
        // a build that pinned nothing is corrected rather than left inheriting
        // whatever the default was on the day it was made.
        try? FileManager.default.setAttributes(
            [.protectionKey: fileProtection],
            ofItemAtPath: root.path
        )
        var values = URLResourceValues()
        values.isExcludedFromBackup = true
        try? root.setResourceValues(values)
        return root
    }
}

/// A per-install opaque identifier.
///
/// Not IDFV, not a serial, not an account id, and deliberately not stored
/// anywhere that survives a reinstall — the contract rules that class out, and a
/// reinstall producing a new id is harmless because the launch sweep does not
/// depend on the id to decide liveness.
///
/// Returns nil when a new id could not be *confirmed* on disk.  R4.1: an id
/// that exists only in this process's memory matches nothing on a later read,
/// which under INV-5's protect-when-unsure bias makes every session recorded
/// during the outage permanently unevaluable — not merely uncleanable but
/// invisible to recovery, reporting and cleanup at once.  A missing id degrades
/// to the legacy shape and is evaluated locally, which is the truthful reading.
enum DeviceIdentity {
    private static let key = "dev.zdelta.scarecrow.device-id"

    static func stableID(defaults: UserDefaults = .standard) -> String? {
        if let existing = defaults.string(forKey: key) { return existing }
        let generated = UUID().uuidString
        defaults.set(generated, forKey: key)
        // `set` reports nothing and `string(forKey:)` would be answered from the
        // in-memory cache, so neither on its own can tell a persisted id from a
        // volatile one.  `synchronize()` is the only call that reports whether
        // the store actually reached disk; it is discouraged for routine use and
        // used here for exactly the reason it still exists.
        guard defaults.synchronize(), defaults.string(forKey: key) == generated else {
            // Take the unconfirmed value back out.  We only reach here having
            // found no existing id, so this can remove nothing but our own —
            // and leaving it would let a half-written id become the answer to a
            // question we just decided we could not answer.
            defaults.removeObject(forKey: key)
            return nil
        }
        return generated
    }
}
