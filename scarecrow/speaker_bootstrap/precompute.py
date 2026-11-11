"""Safety-rename helpers and the single-session precompute pipeline."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from scarecrow.diarizer import (
    diarize_session,
    read_events,
)
from scarecrow.segments import _count_segments, _max_ondisk_segment
from scarecrow.session import resolve_audio_path
from scarecrow.session_layout import state_glob

from .discovery import _CURRENT_MODEL, has_coherent_artifacts, log

# ---------------------------------------------------------------------------
# Public types
# ---------------------------------------------------------------------------


class PrecomputeOutcome(StrEnum):
    """Outcome of a single-session precompute call."""

    DONE = "done"
    SKIPPED = "skipped"
    FAILED = "failed"


@dataclass
class PrecomputeResult:
    """Result returned by :func:`precompute_session`.

    Attributes:
        outcome: Terminal status of the precompute attempt.
        detail: Human-readable explanation (suitable for log/CLI output).
    """

    outcome: PrecomputeOutcome
    detail: str


# ---------------------------------------------------------------------------
# Safety-rename helpers (CR-3, R1)
# ---------------------------------------------------------------------------

_BAK_SUFFIX = ".pre-voiceprint.bak"

# Sidecar-family glob patterns; the prefixes are owned by session_layout and
# every glob is routed through state_glob.
_SIDE_CAR_GLOBS = (
    "diarization_*.json",  # layout-ok: text: state_glob pattern
    "embeddings_*.json",  # layout-ok: text: state_glob pattern
)


def _rename_to_bak(
    session_dir: Path,
) -> tuple[list[tuple[Path, Path]], list[str]]:
    """Rename all diarization/embeddings sidecars to ``.pre-voiceprint.bak``.

    Uses a numbered ``.bak`` target when the default target already exists (a
    previous failed precompute left an archived copy — never clobber it).

    Args:
        session_dir: Session directory to process.

    Returns:
        A ``(renames, failed)`` tuple where *renames* is a list of
        ``(original_path, bak_path)`` pairs that were successfully renamed
        (used by the restore path) and *failed* is a list of base-names whose
        rename failed.  Callers must protect those original files from writes
        and failed-run cleanup.
    """
    renames: list[tuple[Path, Path]] = []
    failed: list[str] = []
    for pattern in _SIDE_CAR_GLOBS:
        for src in state_glob(session_dir, pattern):
            dst = src.with_name(src.name + _BAK_SUFFIX)
            if dst.exists():
                n = 1
                while dst.exists():
                    n += 1
                    dst = src.with_name(f"{src.name}{_BAK_SUFFIX}.{n}")
            try:
                src.replace(dst)
                renames.append((src, dst))
                log.debug("Renamed %s → %s", src.name, dst.name)
            except OSError as exc:
                log.warning("Could not rename %s: %s", src, exc)
                failed.append(src.name)
    return renames, failed


def _restore_baks(renames: list[tuple[Path, Path]]) -> None:
    """Restore previously renamed ``.bak`` files to their original names.

    If the original file exists (partially written by the failed run),
    it is unlinked before the restore so the bak wins.

    Args:
        renames: List of ``(original_path, bak_path)`` pairs from
            :func:`_rename_to_bak`.
    """
    for orig, bak in renames:
        if not bak.exists():
            continue
        try:
            if orig.exists():
                orig.unlink()
            bak.replace(orig)
            log.debug("Restored %s ← %s", orig.name, bak.name)
        except OSError as exc:
            log.warning("Could not restore %s from %s: %s", orig, bak, exc)


def _cleanup_new_sidecars(
    session_dir: Path,
    renames: list[tuple[Path, Path]],
    protected_names: set[str] | None = None,
) -> None:
    """Remove any new diarization/embeddings sidecars produced by the failed run.

    The sidecars from the failed run are any ``diarization_*.json`` or
    ``embeddings_*.json`` files that were NOT part of the original renames
    (i.e. they didn't exist before the run started).

    Args:
        session_dir: Session directory.
        renames: Original-path list from :func:`_rename_to_bak`.
        protected_names: Original sidecars whose safety rename failed.  These
            existed before the run and must not be mistaken for new output.
    """
    original_names = {orig.name for orig, _ in renames}
    original_names.update(protected_names or ())
    for pattern in _SIDE_CAR_GLOBS:
        for f in state_glob(session_dir, pattern):
            if f.name not in original_names:
                try:
                    f.unlink()
                    log.debug("Cleaned up failed-run sidecar: %s", f.name)
                except OSError as exc:
                    log.warning("Could not clean up %s: %s", f, exc)


# ---------------------------------------------------------------------------
# Note injection for note-less sessions (CR-5)
# ---------------------------------------------------------------------------


def _inject_speakers_note_if_absent(events: list[dict]) -> list[dict]:
    """Return *events* with a synthetic empty SPEAKERS note prepended if needed.

    This allows ``diarize_session`` (which early-returns when no SPEAKERS note
    is found) to process sessions that were recorded without a ``/sp`` command.

    The injection is purely in-memory; ``transcript.jsonl`` is never modified.

    Args:
        events: Original event list from the session transcript.

    Returns:
        Either *events* unchanged (when a SPEAKERS note already exists) or a
        new list with a synthetic ``{"type": "note", "tag": "SPEAKERS",
        "text": ""}`` prepended.
    """
    for event in events:
        if event.get("type") == "note" and event.get("tag") == "SPEAKERS":
            return events  # Already has a SPEAKERS note — leave as-is.
    synthetic = {"type": "note", "tag": "SPEAKERS", "text": ""}
    return [synthetic, *list(events)]


# ---------------------------------------------------------------------------
# Single-session precompute
# ---------------------------------------------------------------------------


def precompute_session(
    session_dir: Path,
    *,
    force: bool = False,
    progress_callback: Callable[[str], None] | None = None,
) -> PrecomputeResult:
    """Run fresh diarization + embedding capture on one archived session.

    Steps:
    1. Skip if coherent artifacts already exist (unless *force*).
    2. Rename existing sidecars to ``.pre-voiceprint.bak``.
    3. Inject synthetic SPEAKERS note if absent (CR-5).
    4. Call ``diarize_session``.
    5. On failure, restore ``.bak`` files.
    6. On success, leave ``.bak`` files in place (disk is cheap, CR-3/R1).

    Args:
        session_dir: Completed session directory containing ``transcript.jsonl``
            and at least one audio file.
        force: When True, skip the coherence check and always re-run.
        progress_callback: Optional callable invoked with human-readable status
            strings (same interface as ``diarize_session``).

    Returns:
        :class:`PrecomputeResult` with outcome ``done``, ``skipped``, or
        ``failed``.
    """

    def _progress(msg: str) -> None:
        log.info(msg)
        if progress_callback:
            progress_callback(msg)

    transcript = session_dir / "transcript.jsonl"

    # --- Skip-if-done ---
    if not force and has_coherent_artifacts(session_dir, _CURRENT_MODEL):
        return PrecomputeResult(
            outcome=PrecomputeOutcome.SKIPPED,
            detail="Coherent artifacts already present.",
        )

    # --- Determine session shape ---
    # The shared leaf ``scarecrow.segments._count_segments`` lets a transcript
    # ``open()`` OSError propagate (canonical strict semantics). This call site
    # historically had NO existence guard on ``transcript`` (unlike
    # ``label_session``), so a transient read error here must still degrade
    # gracefully rather than crash precompute. Surface it, then fall back to the
    # on-disk audio-file tally — which is what ``_count_segments`` itself
    # reconciles against — so a readable transcript is not required to proceed.
    try:
        n_segments = _count_segments(transcript)
    except OSError as exc:
        log.warning("Could not read transcript %s: %s", transcript, exc)
        n_segments = _max_ondisk_segment(transcript.parent)

    # Detect sys audio presence (used to disambiguate channel selection)
    sys_audio_enabled = any(
        resolve_audio_path(session_dir, "sys", seg) is not None
        for seg in range(1, n_segments + 1)
    )

    # --- Read events ---
    events = read_events(transcript)

    # --- Inject synthetic SPEAKERS note if needed (CR-5) ---
    events = _inject_speakers_note_if_absent(events)

    # --- Safety renames (CR-3 / R1) ---
    renames, failed_renames = _rename_to_bak(session_dir)
    rename_failure_detail = (
        "Could not safely rename existing sidecar(s): " + ", ".join(failed_renames)
        if failed_renames
        else ""
    )
    if failed_renames:
        _progress(
            f"  Warning: could not safely rename sidecars {failed_renames}; "
            "their original files will be preserved"
        )

    # --- Run diarization ---
    try:
        success = diarize_session(
            session_dir,
            n_segments,
            events,
            sys_audio_enabled=sys_audio_enabled,
            progress_callback=progress_callback,
            protected_sidecars=set(failed_renames),
        )
    except Exception:
        log.exception("diarize_session raised for %s — restoring backups", session_dir)
        _cleanup_new_sidecars(session_dir, renames, set(failed_renames))
        _restore_baks(renames)
        return PrecomputeResult(
            outcome=PrecomputeOutcome.FAILED,
            detail=(
                "diarize_session raised an unexpected exception. "
                + rename_failure_detail
            ),
        )

    if not success:
        # diarize_session returned False — could be a legitimate skip (e.g.
        # the synthetic SPEAKERS note failed to trigger diarization) or an
        # internal error that already cleaned up.  Restore our baks anyway.
        _cleanup_new_sidecars(session_dir, renames, set(failed_renames))
        _restore_baks(renames)
        return PrecomputeResult(
            outcome=PrecomputeOutcome.FAILED,
            detail=(
                "diarize_session returned False (see log for details). "
                + rename_failure_detail
            ),
        )

    if failed_renames:
        # Diarization may have produced other sidecars, but this run cannot be
        # committed as a coherent replacement while an old sidecar remained in
        # place.  Roll back the renamed files and surface every failed rename.
        _cleanup_new_sidecars(session_dir, renames, set(failed_renames))
        _restore_baks(renames)
        return PrecomputeResult(
            outcome=PrecomputeOutcome.FAILED,
            detail=rename_failure_detail,
        )

    # Success — leave .bak files in place.
    _progress(f"Precompute complete: {session_dir.name}")
    return PrecomputeResult(outcome=PrecomputeOutcome.DONE, detail="")
