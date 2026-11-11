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
from scarecrow.atomic_io import atomic_write_text
from scarecrow.diarizer.labels import (
    _find_speaker_at,
    _load_diarization,
    _map_speaker_label,
)
from scarecrow.diarizer.overrides import (
    _load_segment_overrides,
    load_speaker_overrides,
)
from scarecrow.session_layout import (
    NATIVE_PIPELINE,
    SPEAKERS_SEGMENTS,
    SUMMARY_REQUESTS,
    SUMMARY_REVIEW,
    SUMMARY_VERSIONS,
)
from scarecrow.summarizer.footer import log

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
        or "summary_versions" in session_dir.resolve().parts  # layout-ok: name: bundle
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
    # The summary version, request and review state sits in the state directory
    # of a hidden recording, where the root glob above cannot see it.
    existing = existing or any(
        item.at(session_dir).exists()
        for item in (SUMMARY_VERSIONS, SUMMARY_REQUESTS, SUMMARY_REVIEW)
    )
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
    seg_file_present = SPEAKERS_SEGMENTS.at(session_dir).exists()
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
    atomic_write_text(summary_path, content)
    return summary_path


def has_qualified_summary(session_dir: Path) -> bool:
    """Recognize an existing version namespace without loading or qualifying it."""
    namespace = SUMMARY_VERSIONS.at(session_dir)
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
    checkpoint = NATIVE_PIPELINE.at(session.session_dir)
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


@contextmanager
def legacy_parent(path):
    """Bind the actual current review child through existing callback signatures."""
    token = _EDIT_PARENT.set(path)
    try:
        yield
    finally:
        _EDIT_PARENT.reset(token)
