"""Original-source compatibility closure extracted from exact 1bdc0cf capsules.

This path does not create qualified receipts, project recording-document edits,
or qualify clock/voice identity. Shared owner/pipeline wiring is Stage B.
"""

from __future__ import annotations

import hashlib
import json
import tempfile
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from scarecrow.annotations import project_annotations
from scarecrow.diarizer.session_run import _diarization_path
from scarecrow.summarizer.footer import log

_OVERRIDES_FILENAME = "speakers.json"
_SEG_OVERRIDES_FILENAME = "speakers_segments.json"


_OUTPUT_SCOPE = ContextVar("legacy_output_scope", default=None)
_EDIT_PARENT = ContextVar("legacy_edit_parent", default=None)


def legacy_address(session_dir: Path, output_name: str) -> Path:
    """Validate a contained raw/legacy address without granting replacement."""
    session_dir = Path(session_dir)
    if (
        not isinstance(output_name, str)
        or not output_name
        or Path(output_name).name != output_name
        or output_name in (".", "..")
        or "summary_versions" in session_dir.resolve().parts
        or session_dir.name.startswith(".generation-")
        or session_dir.is_symlink()
    ):
        raise ValueError("legacy_output_address_required")
    result = session_dir / output_name
    if result.is_symlink():
        raise ValueError("legacy_output_symlink")
    return result


def validate_legacy_output(session_dir: Path, output_name: str) -> Path:
    """Create absent originals once, or write inside an explicitly owned derivative."""
    original = legacy_address(session_dir, output_name)
    scope = _OUTPUT_SCOPE.get()
    target = (
        legacy_address(scope[1], output_name)
        if scope and scope[0] == session_dir
        else original
    )
    if target.exists() and (scope is None or scope[1] == scope[0]):
        raise ValueError("immutable_legacy_original")
    return target


def export_directory(session_dir: Path) -> Path:
    """Return the current contained derivative output directory, when admitted."""
    scope = _OUTPUT_SCOPE.get()
    return scope[1] if scope and scope[0] == session_dir else session_dir


def legacy_provenance(source: Path, destination: Path) -> None:
    """Record unknown provenance and original hashes, never a qualified receipt."""
    originals = {}
    for path in source.iterdir():
        if (
            path.is_file()
            and not path.is_symlink()
            and (
                path.name.startswith(("summary", "audio"))
                or path.name == "transcript.jsonl"
            )
        ):
            originals[path.name] = hashlib.sha256(path.read_bytes()).hexdigest()
    value = {
        "provenance": "unknown-legacy",
        "source_semantics": "original-transcript",
        "canonical_corrections_applied": False,
        "qualified": False,
        "original_sha256": originals,
    }
    (destination / "legacy-provenance.json").write_text(
        json.dumps(value, indent=2) + "\n"
    )


def derivative_directory(session_dir: Path) -> Path:
    """Allocate a contained output namespace; existing originals are read only."""
    parent = session_dir / "legacy_derivatives"
    if parent.is_symlink():
        raise ValueError("legacy_derivative_symlink")
    parent.mkdir(exist_ok=True)
    destination = Path(tempfile.mkdtemp(prefix="legacy-", dir=parent))
    legacy_provenance(session_dir, destination)
    return destination


@contextmanager
def legacy_outputs(
    session_dir: Path, output_name: str, *, existing_input=False, parent_path=None
):
    """Scope a legacy call to absent originals or a new contained derivative."""
    original = (
        contained_parent(session_dir, parent_path)
        if parent_path is not None
        else legacy_address(session_dir, output_name)
    )
    existing = existing_input or original.exists() or any(session_dir.glob("summary*"))
    existing = existing or (session_dir / "legacy-provenance.json").exists()
    destination = derivative_directory(session_dir) if existing else session_dir
    if not existing:
        legacy_provenance(session_dir, destination)
    if existing_input:
        (destination / output_name).write_bytes(original.read_bytes())
    token = _OUTPUT_SCOPE.set((session_dir, destination))
    try:
        yield destination
    finally:
        _OUTPUT_SCOPE.reset(token)


def run_legacy(function, session_dir, *, output_name="summary.md", **kwargs):
    """Run the original producer, returning the actual contained output path."""
    with legacy_outputs(session_dir, output_name):
        return function(session_dir, output_name=output_name, **kwargs)


def run_legacy_edit(
    function,
    session_dir,
    rounds,
    *,
    output_name="summary.md",
    parent_path=None,
    **kwargs,
):
    """Edit a new derivative initialized from an immutable original body."""
    parent_path = parent_path or _EDIT_PARENT.get()
    with legacy_outputs(
        session_dir, output_name, existing_input=True, parent_path=parent_path
    ):
        return function(
            session_dir,
            rounds,
            output_name=output_name,
            parent_path=parent_path,
            **kwargs,
        )


def run_legacy_export(
    function, session_dir, *, output_name="summary.md", summary_path=None, **kwargs
):
    """Export a new derivative, returning its address rather than only a boolean."""
    original = (
        contained_parent(session_dir, summary_path)
        if summary_path is not None
        else legacy_address(session_dir, output_name)
    )
    if not original.exists():
        return False
    with legacy_outputs(
        session_dir, output_name, existing_input=True, parent_path=summary_path
    ) as destination:
        return (
            destination / output_name
            if function(
                session_dir,
                output_name=output_name,
                summary_path=summary_path,
                **kwargs,
            )
            else False
        )


def review_derivative(summary_path):
    """Copy a legacy original before invoking any review mutation or editor."""
    legacy_address(summary_path.parent, summary_path.name)
    destination = derivative_directory(summary_path.parent)
    target = destination / summary_path.name
    target.write_bytes(summary_path.read_bytes())
    return target


def require_derivative(summary_path):
    """Internal review writers only replace a newly allocated legacy derivative."""
    legacy_address(summary_path.parent, summary_path.name)
    if (
        summary_path.parent.parent.name != "legacy_derivatives"
        or not (summary_path.parent / "legacy-provenance.json").is_file()
    ):
        raise ValueError("immutable_legacy_original")


def _read_events(transcript_path: Path) -> list[dict]:
    events: list[dict] = []
    with transcript_path.open(encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError:
                log.warning(
                    "Skipping malformed JSON at %s line %d", transcript_path, lineno
                )
    return events


def _overrides_path(session_dir: Path) -> Path:
    return session_dir / _OVERRIDES_FILENAME


def load_speaker_overrides(session_dir: Path) -> dict[str, str] | None:
    """Return cluster→name mappings from ``speakers.json``, or None.

    None means the file is absent, malformed, or contains no usable mappings.
    Empty-string values are filtered out so a skip becomes "use the fallback."
    """
    path = _overrides_path(session_dir)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        log.warning("Failed to read speaker overrides: %s", path)
        return None
    mappings = data.get("mappings")
    if not isinstance(mappings, dict):
        return None
    filtered = {str(k): str(v).strip() for k, v in mappings.items() if str(v).strip()}
    return filtered or None


def _load_segment_overrides(session_dir: Path, segment: int) -> dict[str, str] | None:
    """Return the label→name map for *segment* from ``speakers_segments.json``.

    Reads the per-segment provenance file written by the offline labeler.
    Returns ``None`` when the file is absent, malformed, or contains no entry
    for *segment*.

    Args:
        session_dir: Session directory that may contain ``speakers_segments.json``.
        segment: 1-based segment number to look up.

    Returns:
        A ``{label: name}`` mapping for this segment, or ``None`` if unavailable.
    """
    path = session_dir / _SEG_OVERRIDES_FILENAME
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        seg_map: dict[int, dict[str, str]] = {
            int(seg_str): {lbl: name for lbl, name in decisions.items()}
            for seg_str, decisions in data.get("segments", {}).items()
        }
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        log.debug("Could not read %s: %s", path, exc)
        return None
    return seg_map.get(segment) or None


def _load_diarization(session_dir: Path, segment: int) -> dict | None:
    """Load diarization sidecar JSON for a segment. Tries sys then mic."""
    for channel in ("sys", "mic"):
        path = _diarization_path(session_dir, channel, segment)
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                log.warning("Failed to read diarization file: %s", path)
    return None


def _find_speaker_at(audio_pos: float, segments: list[dict]) -> str | None:
    """Find the speaker label for a given audio position (seconds)."""
    for seg in segments:
        if seg["start"] <= audio_pos <= seg["end"]:
            return seg["speaker"]
    # If not in a segment, find the nearest one within 5 seconds
    best_dist = 5.0
    best_speaker = None
    for seg in segments:
        mid = (seg["start"] + seg["end"]) / 2
        dist = abs(audio_pos - mid)
        if dist < best_dist:
            best_dist = dist
            best_speaker = seg["speaker"]
    return best_speaker


def _map_speaker_label(
    raw_label: str,
    speaker_names: list[str],
    all_labels: list[str],
    overrides: dict[str, str] | None = None,
) -> str:
    """Map a pyannote speaker label (SPEAKER_00) to a display name.

    Resolution order:
    1. Per-session overrides from ``speakers.json`` (review pass output) win.
    2. ``speaker_names`` matched by sorted position (legacy /sp fallback).
    3. Generic labels (Speaker A, Speaker B, …).
    """
    if overrides and raw_label in overrides:
        return overrides[raw_label]

    if not all_labels:
        return raw_label

    # Sort labels to get stable ordering (SPEAKER_00, SPEAKER_01, ...)
    sorted_labels = sorted(set(all_labels))
    try:
        idx = sorted_labels.index(raw_label)
    except ValueError:
        idx = -1

    if speaker_names and len(speaker_names) == len(sorted_labels) and idx >= 0:
        return speaker_names[idx]

    # Generic labels: Speaker A, Speaker B, ...
    if idx >= 0:
        letter = chr(ord("A") + idx) if idx < 26 else str(idx)
        return f"Speaker {letter}"

    return raw_label


def label_events(
    events: list[dict],
    session_dir: Path,
    segment: int,
    segment_elapsed_offset: int,
) -> list[dict]:
    """Return events with 'speaker' field added to transcript entries.

    Reads .diarization.json for the segment.  For each transcript event:
    - mic source + mic_speaker known → speaker = mic_speaker name
    - sys source + diarization data → speaker = mapped name
    - no diarization → speaker field not added (unchanged)

    If ``speakers.json`` exists in the session dir, its per-cluster mappings
    override the position-order fallback derived from the /sp note.
    """
    events = project_annotations(events)
    diar = _load_diarization(session_dir, segment)
    if diar is None:
        return events

    diar_segments = diar.get("segments", [])
    diar_channel = diar.get("channel", "sys")
    speaker_names = diar.get("speaker_names", [])
    mic_speaker = diar.get("mic_speaker")
    offset = diar.get("segment_elapsed_offset", segment_elapsed_offset)
    seg_overrides = _load_segment_overrides(session_dir, segment)
    seg_file_present = (session_dir / _SEG_OVERRIDES_FILENAME).exists()
    if seg_overrides is not None:
        # Per-segment provenance is authoritative; covers all segments correctly.
        overrides: dict[str, str] | None = seg_overrides
    elif seg_file_present:
        # The provenance sidecar exists but has no entry for THIS segment.
        # Never borrow another segment's (or the flat map's) names — degrade
        # to generic labels rather than a confident wrong name (INV-7).
        overrides = None
        speaker_names = []
    elif segment == 1:
        # No provenance sidecar at all. Segment 1: the flat speakers.json
        # label space matches pyannote's SPEAKER_xx numbering for this segment.
        overrides = load_speaker_overrides(session_dir)
    else:
        # Segment >1 with no per-segment provenance: pyannote restarts its
        # SPEAKER_xx numbering so the flat map and position-order names both
        # refer to the wrong people.  Emit generic labels rather than confident
        # wrong names.
        overrides = None
        speaker_names = []

    # Collect all unique speaker labels for stable ordering
    all_labels = list({seg["speaker"] for seg in diar_segments})

    labeled: list[dict] = []
    for event in events:
        event = dict(event)  # shallow copy

        if event.get("type") != "transcript":
            labeled.append(event)
            continue

        source = event.get("source", "mic")
        elapsed = event.get("elapsed", 0)

        if source == diar_channel:
            # This is the diarized channel — look up speaker
            audio_pos = elapsed - offset
            raw_label = _find_speaker_at(audio_pos, diar_segments)
            if raw_label:
                event["speaker"] = _map_speaker_label(
                    raw_label, speaker_names, all_labels, overrides=overrides
                )
        elif mic_speaker and source == "mic":
            # Mic source with known mic speaker — label regardless of which
            # channel was diarized.  The user explicitly named the mic speaker,
            # so their mic events should carry that name.
            event["speaker"] = mic_speaker

        labeled.append(event)

    return labeled


def _apply_speaker_labels(events, session_dir, segment=1, segment_elapsed_offset=0):
    """Apply original sidecar evidence only; no canonical correction projection."""
    try:
        return label_events(events, session_dir, segment, segment_elapsed_offset)
    except Exception:
        log.debug("No legacy diarization labels applied", exc_info=True)
        return events


def _write_error_summary(
    session_dir: Path, error_msg: str, output_name: str = "summary.md"
) -> Path:
    summary_path = validate_legacy_output(session_dir, output_name)
    content = (
        f"# Summary (failed)\n\n"
        f"Provenance: unknown legacy; source: original transcript.\n\n"
        f"Auto-summarization failed: {error_msg}\n\n"
        f"To retry:\n\n"
        f"```\n"
        f"python3 scripts/resummarize.py {session_dir}\n"
        f"```\n"
    )
    summary_path.write_text(content, encoding="utf-8")
    return summary_path


def has_qualified_summary(session_dir: Path) -> bool:
    """Recognize an existing version namespace without loading or qualifying it."""
    namespace = session_dir / "summary_versions"
    return namespace.exists() or namespace.is_symlink()


def adopt_review_result(summary_path):
    """Never pass an original or completed version address to a legacy editor."""
    try:
        require_derivative(summary_path)
        return summary_path
    except ValueError:
        return review_derivative(summary_path)


def contained_parent(session_dir, path):
    """Require a regular contained legacy input; qualified bundles stay separate."""
    path = Path(path)
    legacy_address(path.parent, path.name)
    resolved = path.resolve(strict=True)
    if not resolved.is_file() or not resolved.is_relative_to(session_dir.resolve()):
        raise ValueError("legacy_parent_outside_session")
    return path


def deliberate_legacy_default(
    session,
    *,
    summary_job=None,
    summary_admission=None,
    admission_error=None,
    component_processing_owner=None,
    selection=None,
):
    """Only the truly empty default can choose configured legacy inference."""
    if any(
        v is not None
        for v in (
            summary_job,
            summary_admission,
            admission_error,
            component_processing_owner,
        )
    ):
        return False
    if selection is not None and (
        getattr(selection, "asset", None) is not None
        or getattr(selection, "invalidated", False)
        or getattr(selection, "receipt", None) is not None
    ):
        return False
    checkpoint = session.session_dir / ".native-pipeline.json"
    if checkpoint.is_symlink():
        return False
    if checkpoint.exists():
        try:
            value = json.loads(checkpoint.read_text())
            return (
                isinstance(value, dict)
                and value.get("version") == 1
                and not value.get("admission")
            )
        except (OSError, ValueError):
            return False
    return True


def compress_legacy_audio(session_dir, source, progress):
    """Create a contained lossless derivative; never unlink the source WAV."""
    if not source.is_file() or source.is_symlink():
        return None
    import soundfile as sf

    destination = None
    try:
        with sf.SoundFile(source) as src:
            # Reject unrepresentable formats before creating any derivative.
            if src.subtype not in {"PCM_16", "PCM_24"}:
                progress("Lossless FLAC unavailable for source subtype " + src.subtype)
                return None
            destination = (
                derivative_directory(session_dir) / source.with_suffix(".flac").name
            )
            with sf.SoundFile(
                destination,
                "w",
                samplerate=src.samplerate,
                channels=src.channels,
                format="FLAC",
                subtype=src.subtype,
            ) as dst:
                written = 0
                total = len(src)
                while len(
                    chunk := src.read(frames=65536, dtype="int32", always_2d=True)
                ):
                    dst.write(chunk)
                    written += len(chunk)
                    progress(
                        f"Compressing derivative {source.name}: "
                        f"{written}/{total} frames"
                    )
        source_info, derivative_info = sf.info(source), sf.info(destination)
        if (
            source_info.frames,
            source_info.samplerate,
            source_info.channels,
            source_info.subtype,
        ) != (
            derivative_info.frames,
            derivative_info.samplerate,
            derivative_info.channels,
            derivative_info.subtype,
        ):
            raise ValueError("derivative extent/format mismatch")
        from scarecrow.recorder_writer import fsync_audio
        from scarecrow.session.archive_spans import sync_directory

        fsync_audio(destination)
        sync_directory(destination.parent)
        progress(f"Compressed derivative written to {destination}")
        return destination
    except Exception:
        if destination is not None:
            destination.unlink(missing_ok=True)
        log.warning("Legacy compression unavailable; original audio preserved")
        return None


@contextmanager
def legacy_parent(path):
    """Bind the actual current review child through existing callback signatures."""
    token = _EDIT_PARENT.set(path)
    try:
        yield
    finally:
        _EDIT_PARENT.reset(token)
