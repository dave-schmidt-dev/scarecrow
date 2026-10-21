import Foundation

extension ScarecrowMacRecordingCatalog {
    private static let audioSuffixes = [".wav", ".flac", ".opus", ".m4a", ".mp3", ".incomplete", ".partial", ".tmp"]

    /// True when the session holds nothing audio-like, hidden files included.
    ///
    /// This mirrors `scarecrow.session.empty_capture`, the only gate that lets
    /// the backend move a dead capture to Trash, so the row never offers a move
    /// the backend would refuse. An unreadable folder counts as having audio.
    static func hasNoAudioFiles(in directory: URL) -> Bool {
        guard let names = try? FileManager.default.contentsOfDirectory(atPath: directory.path) else { return false }
        return !names.contains { name in
            let bare = String(name.lowercased().drop { $0 == "." })
            return bare.hasPrefix("audio") || bare.hasPrefix("aec_near")
                || audioSuffixes.contains { bare.hasSuffix($0) }
        }
    }
}
