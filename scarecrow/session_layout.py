"""Single owner of per-recording state-file names and where they live.

Every per-recording state file lives either flat in the recording directory
(the historical layout) or inside the recording's hidden ``.scarecrow`` state
directory. Callers never hardcode that choice: they ask for a state file's
path with :meth:`StateFile.at`, or for the state directory itself with
:func:`state_dir`. A ``.scarecrow.moving`` sibling marks a recording whose
state directory is mid-migration; layout questions about such a recording
raise :class:`LayoutInTransitionError` instead of guessing a location.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from scarecrow.atomic_io import atomic_write_text, fsync_directory

logger = logging.getLogger(__name__)

STATE_DIR_NAME = ".scarecrow"
MOVING_DIR_NAME = ".scarecrow.moving"
LAYOUT_CLIENT_MARKER_NAME = ".scarecrow-layout.json"


class LayoutInTransitionError(RuntimeError):
    """The recording's state directory is being migrated between layouts."""


@dataclass(frozen=True)
class StateFile:
    """One named per-recording state file whose location this module owns.

    A ``StateFile`` is deliberately neither ``str`` nor ``os.PathLike`` so
    that joining one onto a path by hand fails loudly and every location
    decision goes through :meth:`at`.
    """

    name: str

    def at(self, recording: Path) -> Path:
        """Return this file's path inside the recording's state directory."""
        return state_dir(recording) / self.name

    def relative_names(self) -> tuple[str, str]:
        """Return the POSIX paths this file can have beneath a recording.

        For callers that compare a path relative to the recording directory
        (a manifest walk, for instance) without knowing the layout: the flat
        name first, then the name inside the hidden state directory.
        """
        return self.name, f"{STATE_DIR_NAME}/{self.name}"


# The recording document sidecar, its retained generations and its lock.
RECORDING_DOCUMENT = StateFile("recording_document.json")
RECORDING_DOCUMENT_PREVIOUS = StateFile(".recording_document.previous.json")
RECORDING_DOCUMENT_LOCK = StateFile(".recording_document.lock")

# Human edits captured before a document generation exists.
RECORDING_HUMAN_DRAFT = StateFile("recording_human_draft.json")

# Speaker naming state.
SPEAKER_OPS = StateFile("speaker_ops.jsonl")
SPEAKERS = StateFile("speakers.json")
SPEAKERS_SEGMENTS = StateFile("speakers_segments.json")

# Raw-archive and alignment metadata.
ARCHIVE_SPANS = StateFile("archive_spans.json")
ARCHIVE_TURN_SPANS = StateFile("archive_turn_spans.jsonl")
ARCHIVE_TURN_SPANS_INCOMPLETE = StateFile("archive_turn_spans.jsonl.incomplete")
ARCHIVE_ALIGNMENT = StateFile("archive_alignment.json")
ARCHIVE_JOBS = StateFile("archive_jobs")
MIXED_ALIGNMENT = StateFile("mixed_alignment.json")

# Capture-time signal metadata.
CAPTURE_GAIN = StateFile("capture_gain.json")
TRANSCRIPTION_MODEL = StateFile("transcription_model.json")
STT_GAPS = StateFile("stt_gaps.json")
STT_GAP_FILLS = StateFile("stt_gap_fills.jsonl")

# Live summary and live transcript state.
LIVE_SUMMARY = StateFile("live_summary.json")
LIVE_SUMMARY_SEED = StateFile("live_summary_seed.json")
LIVE_SUMMARY_REJECTS = StateFile("live_summary_rejects.jsonl")
LIVE_TRANSCRIPT_FORMAT = StateFile("live_transcript_format.json")

# Live agenda document and its automatic coverage state.
AGENDA = StateFile("agenda.json")
AGENDA_COVERAGE = StateFile("agenda_coverage.json")

# Saved recording attachments manifest; attached files live at recording root.
ATTACHMENTS = StateFile("attachments.json")
ATTACHMENTS_DIR_NAME = "attachments"

# Prior-recording context and its derived signature cache.
PRIOR_CONTEXT = StateFile("prior_context.json")
PRIOR_SIGNATURE = StateFile("prior_signature.json")

# Enrichment state.
ENRICHMENT = StateFile("enrichment.json")
ENRICHMENT_LOCK = StateFile(".enrichment.lock")
ENRICHMENT_CATALOG_SNAPSHOT = StateFile("enrichment_catalog_snapshot.json")

# Summary namespaces and review state.
SUMMARY_VERSIONS = StateFile("summary_versions")
SUMMARY_REQUESTS = StateFile("summary_requests")
SUMMARY_REVIEW = StateFile("summary_review.json")
TASK_REVIEW = StateFile("task_review.json")
ROOT_SUMMARY = StateFile("root_summary.json")

# Native pipeline state.
NATIVE_PIPELINE = StateFile(".native-pipeline.json")
NATIVE_DECISIONS = StateFile(".native-decisions")
NATIVE_PROCESSING_CONTROL = StateFile(".native-processing-control.json")

# Salvage and compaction state.
WAV_SALVAGE = StateFile(".wav-salvage.json")
AUDIO_COMPACTION = StateFile("audio_compaction.json")
AUDIO_COMPACTION_DIR = StateFile(".audio-compaction")

# Opt-in home for legacy root outputs tucked out of a settled hidden recording.
LEGACY_OUTPUTS = StateFile("legacy_outputs")

ALL_STATE_FILES: tuple[StateFile, ...] = (
    RECORDING_DOCUMENT,
    RECORDING_DOCUMENT_PREVIOUS,
    RECORDING_DOCUMENT_LOCK,
    RECORDING_HUMAN_DRAFT,
    SPEAKER_OPS,
    SPEAKERS,
    SPEAKERS_SEGMENTS,
    ARCHIVE_SPANS,
    ARCHIVE_TURN_SPANS,
    ARCHIVE_TURN_SPANS_INCOMPLETE,
    ARCHIVE_ALIGNMENT,
    ARCHIVE_JOBS,
    MIXED_ALIGNMENT,
    CAPTURE_GAIN,
    TRANSCRIPTION_MODEL,
    STT_GAPS,
    STT_GAP_FILLS,
    LIVE_SUMMARY,
    LIVE_SUMMARY_SEED,
    LIVE_SUMMARY_REJECTS,
    LIVE_TRANSCRIPT_FORMAT,
    AGENDA,
    AGENDA_COVERAGE,
    ATTACHMENTS,
    PRIOR_CONTEXT,
    PRIOR_SIGNATURE,
    ENRICHMENT,
    ENRICHMENT_LOCK,
    ENRICHMENT_CATALOG_SNAPSHOT,
    SUMMARY_VERSIONS,
    SUMMARY_REQUESTS,
    SUMMARY_REVIEW,
    TASK_REVIEW,
    ROOT_SUMMARY,
    NATIVE_PIPELINE,
    NATIVE_DECISIONS,
    NATIVE_PROCESSING_CONTROL,
    WAV_SALVAGE,
    AUDIO_COMPACTION,
    AUDIO_COMPACTION_DIR,
    LEGACY_OUTPUTS,
)

# Prefixes whose members are state files even though the full name is
# parameterized: per-channel/segment diarization and embedding sidecars, the
# pre-AEC near-input support assets, and versioned recording-document
# upgrade predecessors.
SUPPORT_AUDIO_PREFIX = "aec_near_input"

STATE_FILE_FAMILIES: tuple[str, ...] = (
    "diarization_",
    "embeddings_",
    SUPPORT_AUDIO_PREFIX,
    ".recording_document.",
)

_STATE_NAMES = frozenset(item.name for item in ALL_STATE_FILES)


def is_state_name(name: str) -> bool:
    """Return True when name is a state file or member of a state family."""
    return name in _STATE_NAMES or name.startswith(STATE_FILE_FAMILIES)


def state_dir(recording: Path) -> Path:
    """Return the directory that holds the recording's state files.

    A ``recording/.scarecrow.moving`` entry means a migration is in
    progress and the answer raises :class:`LayoutInTransitionError`, even
    beside a hidden directory: both present is ambiguous, so it fails
    closed. Otherwise the hidden ``recording/.scarecrow`` directory wins
    when it is a real directory rather than a symlink; with neither the
    recording is flat and its state files sit in the recording root. The
    answer is recomputed on every call, never cached.
    """
    recording = Path(recording)
    if (recording / MOVING_DIR_NAME).exists():
        raise LayoutInTransitionError(
            f"state directory of {recording.name} is mid-migration"
        )
    hidden = recording / STATE_DIR_NAME
    if hidden.is_dir() and not hidden.is_symlink():
        return hidden
    return recording


def create_state_dir(recording: Path) -> Path:
    """Create the hidden state directory of a brand-new recording.

    The directory is made private (mode 0700, set explicitly because the
    umask can widen ``mkdir``'s mode) and the recording directory is
    fsynced so the entry is durable before any state file is written into
    it. Only recording creation calls this; opening, recovering,
    reprocessing or importing a recording never creates a state directory.
    Raises ``FileExistsError`` when the recording already has one.
    """
    recording = Path(recording)
    hidden = recording / STATE_DIR_NAME
    hidden.mkdir(mode=0o700)
    try:
        os.chmod(hidden, 0o700)
    except OSError:
        # Filesystems without Unix permission bits keep the default mode.
        logger.warning("could not restrict permissions on %s", hidden)
    fsync_directory(recording)
    return hidden


def recording_entries(recording: Path) -> list[Path]:
    """List every entry of a recording that can hold state or evidence.

    The recording root's entries plus, for a hidden recording, the state
    directory's entries (the state directory itself is not listed). Dot
    files are included. Raises :class:`LayoutInTransitionError` for a
    recording mid-migration and ``OSError`` when a directory is unreadable;
    scanners that protect data must treat both as "cannot prove it is safe".
    """
    recording = Path(recording)
    holder = state_dir(recording)
    found = [entry for entry in recording.iterdir() if entry != holder]
    if holder != recording:
        found.extend(holder.iterdir())
    return found


def open_state_dir_fd(recording_fd: int) -> int:
    """Return a directory descriptor for the recording's state directory.

    Mirrors :func:`state_dir` for callers that hold a descriptor of the
    recording instead of a path: the hidden state directory is opened with
    ``O_DIRECTORY | O_NOFOLLOW`` relative to ``recording_fd``, and a flat
    recording yields a duplicate of ``recording_fd``. The caller owns and
    must close the returned descriptor.
    """
    try:
        os.stat(MOVING_DIR_NAME, dir_fd=recording_fd)
    except FileNotFoundError:
        pass
    else:
        raise LayoutInTransitionError("recording state directory is mid-migration")
    try:
        return os.open(
            STATE_DIR_NAME,
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            dir_fd=recording_fd,
        )
    except OSError as exc:
        if exc.errno not in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
            raise
    return os.dup(recording_fd)


def is_within_recording(recording: Path, path: Path) -> bool:
    """Return True when path resolves to a direct child of the recording.

    Both arguments are resolved first, so a symlinked recordings root
    compares equal to the real directory it points at. The parent of the
    resolved path must be either the resolved recording root or its state
    directory; deeper descendants are not per-recording files themselves.
    """
    root = Path(recording).resolve()
    parents = {root}
    hidden = root / STATE_DIR_NAME
    if hidden.is_dir() and not hidden.is_symlink():
        parents.add(hidden)
    return Path(path).resolve().parent in parents


# Every name a settled hidden recording may keep at its root: capture audio
# (with its in-progress siblings), the transcript, the root summary, the
# report and export directories, the lifecycle markers, the trash token and
# the state directory itself. Everything else belongs in the state directory.
ROOT_ALLOWED = re.compile(
    r"audio[a-z0-9_]*\.(?:wav|flac)(?:\.(?:incomplete|partial|tmp))?"
    r"|transcript\.jsonl|summary\.md|reports|exports|attachments"
    r"|\.active|\.active\.claim\.lock|\.discarded|\.resume|\.incomplete"
    r"|\.scarecrow-trash-action\.json|\.scarecrow"
)


def is_root_allowed(name: str) -> bool:
    """Return True when a hidden recording may keep this name at its root."""
    return ROOT_ALLOWED.fullmatch(name) is not None


def attachments_dir(recording: Path) -> Path:
    """Return the directory that holds one recording's attached files.

    Attached files are recording content and stay at the recording root in
    both layouts; only the attachments manifest follows the state directory.
    """
    return Path(recording) / ATTACHMENTS_DIR_NAME


# Exact allowlist of legacy root outputs that ``--tuck-legacy`` may move into
# ``.scarecrow/legacy_outputs/``. Deliberately excludes every name
# :func:`is_state_name` or :func:`is_root_allowed` accepts, and three families
# that code still addresses relative to the recording root:
# ``legacy_derivatives`` (a pipeline checkpoint can store a path inside it),
# per-model ``summary_<model>.md`` outputs (edit and export find them by name)
# and ``audio*.reference`` (the replay tool reads it beside the audio).
_LEGACY_OUTPUT_NAME = re.compile(
    r"summary\.generated\.md"
    r"|summary\.html"
    r"|summary\.print\.html"
    r"|summary\.pdf"
    r"|summary_chrome\.pdf"
    r"|summary\.md\.bak"
    r"|transcript\.txt"
    r"|summary_seg[0-9]+\.md"
)


def is_legacy_output_name(name: str) -> bool:
    """Return True when ``name`` is an allowlisted legacy root output.

    The allowlist is one full-match pattern for the known leftover derivative
    and backup names that older recordings still keep at the root. State names
    and settled-root content (``summary.md``, ``transcript.jsonl``, capture
    audio, lifecycle markers) are never legacy outputs.
    """
    if is_state_name(name) or is_root_allowed(name):
        return False
    return _LEGACY_OUTPUT_NAME.fullmatch(name) is not None


def legacy_output_path(recording: Path, name: str) -> Path:
    """Return where one legacy output lives under the recording's layout.

    Resolves :data:`LEGACY_OUTPUTS` first so a recording mid-migration raises
    :class:`LayoutInTransitionError` like every other layout lookup. Prefers
    the recording-root path when it exists (``os.path.lexists``), then the
    tucked path under ``.scarecrow/legacy_outputs/``, otherwise the root path
    where a writer creates a new file.

    Args:
        recording: The recording directory.
        name: A single path component that :func:`is_legacy_output_name` accepts.

    Raises:
        ValueError: ``name`` is not an allowlisted legacy output.
        LayoutInTransitionError: The recording's state directory is mid-migration.
    """
    if not is_legacy_output_name(name):
        raise ValueError(f"not a legacy output name: {name!r}")
    recording = Path(recording)
    tucked_dir = LEGACY_OUTPUTS.at(recording)
    root_path = recording / name
    if os.path.lexists(root_path):
        return root_path
    tucked_path = tucked_dir / name
    if os.path.lexists(tucked_path):
        return tucked_path
    return root_path


_STRAY_WARNED: set[str] = set()


def warn_if_stray_state_dir(recording: Path) -> None:
    """Warn once when a ``.scarecrow/`` hides a flat recording's document.

    A recording opened with a real ``.scarecrow/`` that holds no recording
    document while the recording root does is a flat recording that grew a
    stray state directory: every state lookup now misses its real state.
    """
    recording = Path(recording)
    hidden = recording / STATE_DIR_NAME
    if not hidden.is_dir() or hidden.is_symlink():
        return
    name = RECORDING_DOCUMENT.name
    if (hidden / name).exists() or not (recording / name).exists():
        return
    if str(recording) not in _STRAY_WARNED:
        _STRAY_WARNED.add(str(recording))
        logger.warning(
            "%s has a %s directory without %s while its root has one; the "
            "stray directory hides this recording's state",
            recording,
            STATE_DIR_NAME,
            name,
        )


def record_hidden_layout_client(recordings_root: Path) -> None:
    """Record once that a hidden-layout-aware app has started a recording.

    Writes ``<recordings root>/.scarecrow-layout.json`` with
    ``{"hidden_layout_client_seen_at": <UTC ISO time>}``, atomically and
    only when it does not exist, so the first hidden start's time is never
    rewritten. A failure is logged and never blocks the recording.
    """
    marker = Path(recordings_root) / LAYOUT_CLIENT_MARKER_NAME
    if os.path.lexists(marker):
        return
    seen = datetime.now(UTC).isoformat(timespec="seconds")
    payload = json.dumps({"hidden_layout_client_seen_at": seen}, sort_keys=True)
    try:
        atomic_write_text(marker, payload + "\n", mode=0o600)
    except OSError:
        logger.warning("could not write %s", marker, exc_info=True)


def document_predecessor_path(recording: Path, version: int) -> Path:
    """Return the retained upgrade predecessor sidecar for a schema version."""
    return state_dir(recording) / f".recording_document.v{version}.previous.json"


def _segmented_stem(prefix: str, channel: str, segment: int) -> str:
    """Return the canonical per-channel/segment sidecar stem."""
    if segment == 1:
        return f"{prefix}_{channel}"
    return f"{prefix}_{channel}_seg{segment}"


def diarization_path(recording: Path, channel: str, segment: int) -> Path:
    """Return the diarization sidecar path for one channel and segment."""
    stem = _segmented_stem("diarization", channel, segment)
    return state_dir(recording) / f"{stem}.json"


def embeddings_path(recording: Path, channel: str, segment: int) -> Path:
    """Return the embeddings sidecar path for one channel and segment."""
    stem = _segmented_stem("embeddings", channel, segment)
    return state_dir(recording) / f"{stem}.json"


def state_glob(recording: Path, pattern: str) -> list[Path]:
    """Return sorted state-directory paths matching a glob pattern."""
    return sorted(state_dir(recording).glob(pattern))


def audio_asset_dir(recording: Path, asset_id: str) -> Path:
    """Return the directory that holds one audio asset and its sidecars.

    Capture audio is recording content and stays in the recording root. The
    pre-AEC near-input support assets are state (the ``aec_near_input``
    family) and follow the state directory.
    """
    if asset_id.startswith(SUPPORT_AUDIO_PREFIX):
        return state_dir(recording)
    return Path(recording)


def support_audio_path(recording: Path, asset_id: str) -> Path:
    """Return the archived pre-AEC near-input WAV path for a support asset."""
    return audio_asset_dir(recording, asset_id) / f"{asset_id}.wav"


def support_provenance_path(recording: Path, asset_id: str) -> Path:
    """Return the support asset's provenance ledger path."""
    suffix = ".provenance.jsonl"
    return audio_asset_dir(recording, asset_id) / f"{asset_id}{suffix}"


def recording_of_state_entry(entry: Path) -> Path:
    """Return the recording that owns a top-level state file or directory.

    The entry's parent is the hidden state directory in a hidden recording
    and the recording itself in a flat one, so callers that walk up from a
    state path (for example a summary version bundle) reach the same
    recording under either layout.
    """
    holder = Path(entry).parent
    return holder.parent if holder.name == STATE_DIR_NAME else holder


def resolve_relative(recording: Path, relative_path: str | Path) -> Path:
    """Resolve a stored relative path against the recording's layout.

    A relative path whose first component names a state file or a state
    family belongs under the state directory; everything else (capture
    audio, the transcript, reports and exports) belongs under the
    recording root.
    """
    relative = Path(relative_path)
    if relative.parts and is_state_name(relative.parts[0]):
        return state_dir(recording) / relative
    return Path(recording) / relative
