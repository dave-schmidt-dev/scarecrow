import Foundation

extension ScarecrowMacRecordingCatalog {
    private static let audioSuffixes = [".wav", ".flac", ".opus", ".m4a", ".mp3", ".incomplete", ".partial", ".tmp"]

    /// True when the session holds nothing audio-like, hidden files included.
    ///
    /// This mirrors `scarecrow.session.empty_capture`, the only gate that lets
    /// the backend move a dead capture to Trash, so the row never offers a move
    /// the backend would refuse. The count covers the state directory as well
    /// as the recording root, and a folder that cannot be listed — including a
    /// recording whose state directory is mid-migration — counts as having
    /// audio: never deletable.
    static func hasNoAudioFiles(in directory: URL) -> Bool {
        let entries: (root: [String], state: [String])
        do {
            entries = try ScarecrowSessionLayout.entryNames(in: directory)
        } catch {
            return false
        }
        return !(entries.root + entries.state).contains { name in
            let bare = String(name.lowercased().drop { $0 == "." })
            return bare.hasPrefix("audio") || bare.hasPrefix("aec_near")
                || audioSuffixes.contains { bare.hasSuffix($0) }
        }
    }

    /// The catalog row for a recording whose state directory is mid-migration.
    ///
    /// The recording stays listed but never as a normal complete or empty one:
    /// the row reuses the manual-interruption processing state and unavailable
    /// recovery disposition the catalog already uses for a recording it must
    /// not expose or mutate, and it offers no actions.
    func transitionRow(
        _ directory: URL,
        libraryRoot: URL,
        metadata: ScarecrowMacRecordingMetadata?,
        recordedAt: Date
    ) -> ScarecrowMacRecordingRow {
        let name = directory.lastPathComponent
        return .init(
            id: name,
            canonicalDirectoryName: name,
            displayTitle: metadata?.displayTitle ?? ScarecrowMacTypedRecordingName.read(session: directory),
            details: metadata?.details,
            recordedAt: recordedAt,
            source: .local,
            byteCount: nil,
            location: .mac,
            transferBadge: nil,
            enabledActions: [],
            audioURL: directory.appendingPathComponent("audio.wav"),
            audioInventory: ScarecrowMacRecordingAudioInventory.scan(session: directory, libraryRoot: libraryRoot),
            artifacts: canonicalArtifacts(in: directory),
            processingState: .interruptedRecordingManual,
            recoveryDisposition: .unavailable(
                reason: "This recording's state folder is being reorganized. Keep its files unchanged.")
        )
    }
}
