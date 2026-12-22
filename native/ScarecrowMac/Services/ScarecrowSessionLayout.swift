import Darwin
import Foundation

/// Single owner of per-recording state-file names and where they live.
///
/// Every per-recording state file lives either flat in the recording directory
/// (the historical layout) or inside the recording's hidden `.scarecrow` state
/// directory. Callers never hardcode that choice: they ask for a state file's
/// URL with `url(_:in:)`, or for the state directory itself with
/// `stateDirectory(for:)`. A `.scarecrow.moving` sibling marks a recording whose
/// state directory is mid-migration; layout questions about such a recording
/// throw `LayoutError.inTransition` instead of guessing a location. This
/// mirrors the Python source of truth, `scarecrow/session_layout.py`.
public enum ScarecrowSessionLayout {
    /// The hidden directory that holds a recording's state after migration.
    public static let stateDirectoryName = ".scarecrow"

    /// The sibling that marks a recording whose state directory is mid-migration.
    public static let transitionMarkerName = ".scarecrow.moving"

    /// The asset-id prefix whose audio is state rather than capture content.
    static let supportAudioPrefix = "aec_near_input"

    /// A recording's state directory is being migrated between layouts.
    public enum LayoutError: Error {
        /// The recording whose state directory is mid-migration.
        case inTransition(URL)
    }

    /// One named per-recording state file whose location this type owns.
    public enum StateFile: String, CaseIterable, Sendable {
        /// The recording document sidecar.
        case recordingDocument = "recording_document.json"
        /// The recording document's retained upgrade predecessor.
        case recordingDocumentPrevious = ".recording_document.previous.json"
        /// The recording document's writer lock.
        case recordingDocumentLock = ".recording_document.lock"
        /// Human edits captured before a document generation exists.
        case recordingHumanDraft = "recording_human_draft.json"
        /// The speaker naming operations journal.
        case speakerOps = "speaker_ops.jsonl"
        /// The named-speakers table.
        case speakers = "speakers.json"
        /// The per-segment speaker assignment table.
        case speakersSegments = "speakers_segments.json"
        /// The raw-archive span registry.
        case archiveSpans = "archive_spans.json"
        /// The raw-archive turn-span journal.
        case archiveTurnSpans = "archive_turn_spans.jsonl"
        /// The raw-archive turn-span journal's unfinalized prefix.
        case archiveTurnSpansIncomplete = "archive_turn_spans.jsonl.incomplete"
        /// The raw-archive alignment metadata.
        case archiveAlignment = "archive_alignment.json"
        /// The pre-admission archive job namespace.
        case archiveJobs = "archive_jobs"
        /// The Python-derived Mic/System timing verdict.
        case mixedAlignment = "mixed_alignment.json"
        /// The capture-time gain metadata.
        case captureGain = "capture_gain.json"
        /// The frozen per-recording transcription model snapshot.
        case transcriptionModel = "transcription_model.json"
        /// The capture-time speech-gap table.
        case sttGaps = "stt_gaps.json"
        /// The capture-time speech-gap fill journal.
        case sttGapFills = "stt_gap_fills.jsonl"
        /// The live summary state.
        case liveSummary = "live_summary.json"
        /// The live summary's seed state.
        case liveSummarySeed = "live_summary_seed.json"
        /// The live summary's rejected lines.
        case liveSummaryRejects = "live_summary_rejects.jsonl"
        /// The live transcript format state.
        case liveTranscriptFormat = "live_transcript_format.json"
        /// The live agenda document sidecar.
        case agenda = "agenda.json"
        /// The live agenda coverage sidecar.
        case agendaCoverage = "agenda_coverage.json"
        /// The manifest of files attached to the recording.
        case attachments = "attachments.json"
        /// The prior-recording context.
        case priorContext = "prior_context.json"
        /// The derived prior-context signature cache.
        case priorSignature = "prior_signature.json"
        /// The enrichment state.
        case enrichment = "enrichment.json"
        /// The enrichment writer lock.
        case enrichmentLock = ".enrichment.lock"
        /// The enrichment catalog snapshot.
        case enrichmentCatalogSnapshot = "enrichment_catalog_snapshot.json"
        /// The summary version namespace.
        case summaryVersions = "summary_versions"
        /// The summary request namespace.
        case summaryRequests = "summary_requests"
        /// The summary review state.
        case summaryReview = "summary_review.json"
        /// The task review state.
        case taskReview = "task_review.json"
        /// The root summary state.
        case rootSummary = "root_summary.json"
        /// The native pipeline checkpoint.
        case nativePipeline = ".native-pipeline.json"
        /// The native decision journal.
        case nativeDecisions = ".native-decisions"
        /// The native processing control state.
        case nativeProcessingControl = ".native-processing-control.json"
        /// The WAV salvage state.
        case wavSalvage = ".wav-salvage.json"
        /// The audio compaction state.
        case audioCompaction = "audio_compaction.json"
        /// The audio compaction scratch directory.
        case audioCompactionDir = ".audio-compaction"
        /// Opt-in home for legacy root outputs tucked out of a settled hidden recording.
        case legacyOutputs = "legacy_outputs"
    }

    /// Returns the directory that holds the recording's state files.
    ///
    /// A `recording/.scarecrow.moving` entry means a migration is in progress
    /// and this throws `LayoutError.inTransition`, even beside a hidden
    /// directory: both present is ambiguous, so it fails closed. Otherwise the
    /// hidden `recording/.scarecrow` directory wins when it is a real directory
    /// rather than a symlink; with neither the recording is flat and its state
    /// files sit in the recording root. The answer is recomputed on every
    /// call, never cached.
    public static func stateDirectory(for recording: URL) throws -> URL {
        var info = stat()
        if stat(recording.appendingPathComponent(transitionMarkerName).path, &info) == 0 {
            throw LayoutError.inTransition(recording)
        }
        let hidden = recording.appendingPathComponent(stateDirectoryName, isDirectory: true)
        if lstat(hidden.path, &info) == 0, info.st_mode & S_IFMT == S_IFDIR {
            return hidden
        }
        return recording
    }

    /// Returns this state file's URL inside the recording's state directory.
    public static func url(_ file: StateFile, in recording: URL) throws -> URL {
        try stateDirectory(for: recording).appendingPathComponent(file.rawValue)
    }

    /// Returns where one legacy output lives under the recording's layout.
    ///
    /// Resolves `legacyOutputs` first so a recording mid-migration throws
    /// `LayoutError.inTransition` like every other layout lookup. Prefers the
    /// recording-root path when it exists, then the tucked path under
    /// `.scarecrow/legacy_outputs/`, otherwise the root path where a writer
    /// creates a new file.
    public static func legacyOutputURL(named name: String, in recording: URL) throws -> URL {
        let tuckedDirectory = try url(.legacyOutputs, in: recording)
        let rootURL = recording.appendingPathComponent(name)
        var info = stat()
        if lstat(rootURL.path, &info) == 0 {
            return rootURL
        }
        let tuckedURL = tuckedDirectory.appendingPathComponent(name)
        if lstat(tuckedURL.path, &info) == 0 {
            return tuckedURL
        }
        return rootURL
    }

    /// Returns the recording's directory-entry names, split by the layout policy.
    ///
    /// `root` holds the recording directory's entry names and `state` holds the
    /// state directory's; the state list is empty for a flat recording, whose
    /// state entries are its root entries. Both listings include dot-prefixed
    /// names, so a scanner that asks this question sees staging files such as
    /// `.native-pipeline.json.partial` wherever the layout keeps them. The
    /// lookup throws `LayoutError.inTransition` for a recording whose state
    /// directory is mid-migration; callers must map that to their own
    /// unavailable-or-refuse answer, never to an empty or complete one.
    public static func entryNames(in recording: URL) throws -> (root: [String], state: [String]) {
        let stateDirectory = try stateDirectory(for: recording)
        let root = try FileManager.default.contentsOfDirectory(atPath: recording.path)
        let state = stateDirectory.path == recording.path
            ? []
            : try FileManager.default.contentsOfDirectory(atPath: stateDirectory.path)
        return (root, state)
    }

    /// Whether an entry name marks audio or a sidecar that is still being written.
    ///
    /// The turn-span journal's own marker is not one. A recording that was
    /// interrupted and then recovered keeps it for good, because recovery never
    /// finalizes that journal. It says the journal may miss turns, and nothing
    /// about the audio, transcript or summary.
    static func isUnfinishedName(_ name: String) -> Bool {
        name != StateFile.archiveTurnSpansIncomplete.rawValue
            && [".incomplete", ".partial", ".tmp"].contains { name.hasSuffix($0) }
    }

    /// Returns the diarization sidecar URL for one channel and segment.
    public static func diarizationURL(for recording: URL, channel: String, segment: Int) throws -> URL {
        let stem = segmentedStem("diarization", channel, segment)
        return try stateDirectory(for: recording).appendingPathComponent(stem + ".json")
    }

    /// Returns the embeddings sidecar URL for one channel and segment.
    public static func embeddingsURL(for recording: URL, channel: String, segment: Int) throws -> URL {
        let stem = segmentedStem("embeddings", channel, segment)
        return try stateDirectory(for: recording).appendingPathComponent(stem + ".json")
    }

    /// Returns the canonical per-channel/segment sidecar stem.
    static func segmentedStem(_ prefix: String, _ channel: String, _ segment: Int) -> String {
        segment == 1 ? "\(prefix)_\(channel)" : "\(prefix)_\(channel)_seg\(segment)"
    }

    /// Returns the directory that holds one audio asset and its sidecars.
    ///
    /// Capture audio is recording content and stays in the recording root. The
    /// pre-AEC near-input support assets (the `aec_near_input` family) are
    /// state and follow the state directory.
    public static func audioAssetDirectory(for recording: URL, assetID: String) throws -> URL {
        if assetID.hasPrefix(supportAudioPrefix) {
            return try stateDirectory(for: recording)
        }
        return recording
    }

    /// Returns the archived pre-AEC near-input WAV URL for a support asset.
    public static func supportAudioURL(for recording: URL, assetID: String) throws -> URL {
        try audioAssetDirectory(for: recording, assetID: assetID).appendingPathComponent(assetID + ".wav")
    }

    /// Returns the support asset's provenance ledger URL.
    public static func supportProvenanceURL(for recording: URL, assetID: String) throws -> URL {
        try audioAssetDirectory(for: recording, assetID: assetID)
            .appendingPathComponent(assetID + ".provenance.jsonl")
    }
}

extension URL {
    /// Whether this item sits directly inside `folder`, compared by path. URL equality also
    /// compares the trailing slash, which is missing when the folder did not exist at creation.
    func isDirectChild(of folder: URL) -> Bool {
        standardizedFileURL.deletingLastPathComponent().path == folder.standardizedFileURL.path
    }
}
