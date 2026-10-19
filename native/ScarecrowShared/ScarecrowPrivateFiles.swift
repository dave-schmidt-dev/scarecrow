import Foundation

/// Owner-only file creation. Recordings, import stages and logs hold private
/// audio and transcripts, so directories this app creates are 0700 and files
/// it writes are 0600, whatever the process umask.
public enum ScarecrowPrivateFiles {
    public static let directoryPermissions = 0o700
    public static let filePermissions = 0o600

    /// Creates `url`, and any missing parents when `withIntermediateDirectories`
    /// is true, as owner-only. A directory that already exists keeps its mode:
    /// it may be a folder the owner chose and shares on purpose.
    public static func createDirectory(at url: URL, withIntermediateDirectories: Bool = true) throws {
        try FileManager.default.createDirectory(
            at: url,
            withIntermediateDirectories: withIntermediateDirectories,
            attributes: [.posixPermissions: directoryPermissions])
    }

    /// Creates an empty owner-only file if none exists; returns false on failure.
    @discardableResult
    public static func createFile(at url: URL) -> Bool {
        FileManager.default.createFile(
            atPath: url.path, contents: nil, attributes: [.posixPermissions: filePermissions])
    }

    /// Restricts a file this app owns to its owner.
    public static func restrictFile(at url: URL) throws {
        try FileManager.default.setAttributes([.posixPermissions: filePermissions], ofItemAtPath: url.path)
    }
}

public extension Data {
    /// Writes atomically, then restricts the file to its owner. Between the
    /// rename and the chmod the file briefly has the umask mode, so private
    /// contents belong inside an owner-only directory.
    func writeOwnerOnly(to url: URL) throws {
        try write(to: url, options: .atomic)
        try ScarecrowPrivateFiles.restrictFile(at: url)
    }
}
