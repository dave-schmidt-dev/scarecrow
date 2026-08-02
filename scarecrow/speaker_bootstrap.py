"""Bootstrap engine for the voice-fingerprint library.

Provides session discovery, coherence checking, safety-rename/restore
around diarization runs, the ``scarecrow speakers precompute`` CLI
entry point, the ``scarecrow speakers label`` interactive loop, and the
``scarecrow speakers calibrate`` post-hoc threshold calibration command.

Typical usage::

    scarecrow speakers precompute --all
    scarecrow speakers precompute --since 2026-01-01
    scarecrow speakers label --all-pending
    scarecrow speakers label /path/to/session-dir
    scarecrow speakers calibrate
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import select
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from enum import StrEnum
from pathlib import Path
from typing import Any

import numpy as np

from scarecrow import config as _cfg
from scarecrow.diarizer import (
    _SEG_OVERRIDES_FILENAME,
    diarize_session,
    read_events,
    save_segment_overrides,
    save_speaker_overrides,
)
from scarecrow.segments import _count_segments, _max_ondisk_segment
from scarecrow.session import resolve_audio_path
from scarecrow.speaker_library import (
    EMBEDDING_MODEL_ID,
    SampleMeta,
    SpeakerLibrary,
    _library_lock,
)

log = logging.getLogger(__name__)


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
# Session discovery helpers
# ---------------------------------------------------------------------------

#: Audio file glob patterns that qualify a directory as a session.
_AUDIO_PATTERNS: tuple[str, ...] = (
    "audio.flac",
    "audio.wav",
    "audio_sys.flac",
    "audio_sys.wav",
)


def _has_audio(session_dir: Path) -> bool:
    """Return True if any qualifying audio file exists in *session_dir*.

    Checks fixed names first, then falls back to segment-suffix globs
    (``audio*_seg<N>.{flac,wav}``).

    This answers "is this directory a session at all" (no segment count is
    known yet), so it doesn't route through ``resolve_audio_path``. It is
    already `.tmp`-safe: the exact names in ``_AUDIO_PATTERNS`` cannot match
    a `.flac.tmp` file, and the ``*.flac`` / ``*.wav`` globs only match names
    that *end* in those suffixes, which a trailing `.tmp` breaks.
    """
    for name in _AUDIO_PATTERNS:
        if (session_dir / name).exists():
            return True
    # Segment variants: audio_seg2.flac, audio_sys_seg2.wav, etc.
    for pat in ("audio*_seg*.flac", "audio*_seg*.wav"):
        if next(session_dir.glob(pat), None) is not None:
            return True
    return False


def is_live_session(session_dir: Path) -> bool:
    """Return True if the transcript exists but contains no ``session_end`` event.

    A live in-progress session matches the file-presence checks but MUST
    NOT be passed to precompute — diarization on a growing FLAC file
    produces corrupt output.

    An empty transcript (no valid JSON lines) is treated as live/no-end.

    Args:
        session_dir: Directory that contains ``transcript.jsonl``.

    Returns:
        True when no ``session_end`` event is found; False when one is found.
    """
    transcript = session_dir / "transcript.jsonl"
    if not transcript.exists():
        return True  # No transcript at all — treat as live
    try:
        with transcript.open(encoding="utf-8") as fh:
            for raw in fh:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    event = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if event.get("type") == "session_end":
                    return False
    except OSError:
        log.warning("Could not read transcript: %s", transcript)
        return True
    return True  # session_end never found


def _is_session_candidate(session_dir: Path) -> bool:
    """Return True iff *session_dir* is a completed, eligible session.

    A candidate must:
    - Be a directory
    - Contain ``transcript.jsonl``
    - Contain at least one recognised audio file
    - NOT be a live session (transcript must have ``session_end``)
    """
    if not session_dir.is_dir():
        return False
    if not (session_dir / "transcript.jsonl").exists():
        return False
    if not _has_audio(session_dir):
        return False
    return not is_live_session(session_dir)


def discover_sessions(
    recordings_dir: Path,
    *,
    since: date | None = None,
    explicit_dirs: list[Path] | None = None,
) -> list[Path]:
    """List sessions eligible for precompute, sorted by name (chronological).

    Session directory names follow the ``YYYY-MM-DD_HH-MM-SS`` convention so
    name-sort is equivalent to chronological sort.

    Args:
        recordings_dir: Root directory under which sessions live as immediate
            child directories.
        since: When provided, only sessions whose directory name starts with a
            date string >= *since* (ISO format ``YYYY-MM-DD``) are included.
        explicit_dirs: When provided, use these specific directories instead of
            auto-discovery.  Each path is individually validated; non-candidates
            are warned-about and skipped.

    Returns:
        Sorted list of session-directory :class:`~pathlib.Path` objects.
    """
    if explicit_dirs is not None:
        result: list[Path] = []
        for d in explicit_dirs:
            if _is_session_candidate(d):
                result.append(d)
            else:
                log.warning(
                    "Skipping %s — not a valid completed session (missing "
                    "transcript, audio, or session_end event).",
                    d,
                )
        return sorted(result, key=lambda p: p.name)

    if not recordings_dir.is_dir():
        return []

    since_str = since.isoformat() if since is not None else None

    candidates: list[Path] = []
    for child in recordings_dir.iterdir():
        if not child.is_dir():
            continue
        if since_str is not None and child.name[:10] < since_str:
            continue
        if _is_session_candidate(child):
            candidates.append(child)

    return sorted(candidates, key=lambda p: p.name)


# ---------------------------------------------------------------------------
# Coherence check (skip-if-done)
# ---------------------------------------------------------------------------

#: Embedding model constant imported from speaker_library.
_CURRENT_MODEL: str = EMBEDDING_MODEL_ID

# ``_max_ondisk_segment`` and ``_count_segments`` now live in the stdlib-only
# leaf ``scarecrow.segments`` (imported at module top) — the former "local
# copy, not imported" duplicates are gone. The leaf's purity contract
# (stdlib-only: ``re``/``json``/``pathlib``, no ``scarecrow.*`` imports, no
# ``configure_runtime_environment()``) is exactly what let us drop the copies
# here without pulling ``__main__``'s import-time side effects into this
# module. Note the leaf lets ``transcript.open()`` OSError PROPAGATE (unlike
# the old copy here, which swallowed it); the graceful-degradation guard that
# behaviour depended on now lives at the ``precompute_session`` call site
# below, not in the shared leaf.


def has_coherent_artifacts(session_dir: Path, current_model: str) -> bool:
    """Return True iff every diarization sidecar has a paired embeddings sidecar.

    A session is coherent when, for every ``diarization_*.json`` file:

    - A corresponding ``embeddings_*.json`` file exists (same stem prefix).
    - That embeddings file contains ``embedding_model == current_model``.
    - The embeddings file is valid JSON.

    If no diarization sidecars exist at all, returns False (need to precompute).

    Args:
        session_dir: Session directory to inspect.
        current_model: Expected embedding model identifier string.

    Returns:
        True only when all pairs are present and model-matched.
    """
    diar_files = sorted(session_dir.glob("diarization_*.json"))
    if not diar_files:
        return False

    for diar_path in diar_files:
        # Derive the expected embeddings path from the diarization path name.
        # diarization_sys.json → embeddings_sys.json
        # diarization_mic_seg2.json → embeddings_mic_seg2.json
        stem = diar_path.stem  # e.g. "diarization_sys_seg2"
        emb_stem = stem.replace("diarization_", "embeddings_", 1)
        emb_path = session_dir / f"{emb_stem}.json"

        if not emb_path.exists():
            log.debug("Missing embeddings sidecar: %s", emb_path)
            return False

        try:
            data = json.loads(emb_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError) as exc:
            log.debug("Malformed embeddings sidecar %s: %s", emb_path, exc)
            return False

        model = data.get("embedding_model")
        if model != current_model:
            log.debug(
                "Model mismatch in %s: expected %r, found %r",
                emb_path,
                current_model,
                model,
            )
            return False

    return True


# ---------------------------------------------------------------------------
# Safety-rename helpers (CR-3, R1)
# ---------------------------------------------------------------------------

_BAK_SUFFIX = ".pre-voiceprint.bak"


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
    for pattern in ("diarization_*.json", "embeddings_*.json"):
        for src in sorted(session_dir.glob(pattern)):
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
    for pattern in ("diarization_*.json", "embeddings_*.json"):
        for f in session_dir.glob(pattern):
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


# ---------------------------------------------------------------------------
# Label session — public types
# ---------------------------------------------------------------------------


@dataclass
class LabelResult:
    """Result returned by :func:`label_session`.

    Attributes:
        session_dir: The session directory that was labeled.
        flat_speakers_json: Mapping of cluster label → name, only for labels
            that were consistently assigned the same name across every segment.
        segments_provenance: Nested mapping ``{seg_num_str: {label: name}}``
            capturing per-segment decisions.
        admitted_samples: List of sample_ids returned from
            :meth:`~SpeakerLibrary.admit` calls.
        conflict_warnings: Human-readable lines about multi-segment label
            conflicts (same cluster label, different names in different segs).
        skipped_clusters: List of ``(segment_number, cluster_label)`` tuples
            for clusters the user explicitly skipped.
        quit_requested: ``True`` if the session loop exited because the user
            pressed ``q`` / Ctrl-C / sent EOF. The ``--all-pending`` batch
            driver checks this to stop iterating sessions instead of moving
            on to the next one.
    """

    session_dir: Path
    flat_speakers_json: dict[str, str] = field(default_factory=dict)
    segments_provenance: dict[str, dict[str, str]] = field(default_factory=dict)
    admitted_samples: list[str] = field(default_factory=list)
    conflict_warnings: list[str] = field(default_factory=list)
    skipped_clusters: list[tuple[int, str]] = field(default_factory=list)
    quit_requested: bool = False


# ---------------------------------------------------------------------------
# Label session — sidecar loading helpers
# ---------------------------------------------------------------------------


def _load_diar_sidecar(session_dir: Path, channel: str, seg: int) -> dict | None:
    """Load a diarization sidecar for *channel*/*seg*. Return None on error.

    Args:
        session_dir: Session directory.
        channel: Channel name (``"sys"`` or ``"mic"``).
        seg: Segment number (1-based).

    Returns:
        Parsed sidecar dict, or ``None`` if missing / malformed.
    """
    if seg == 1:
        path = session_dir / f"diarization_{channel}.json"
    else:
        path = session_dir / f"diarization_{channel}_seg{seg}.json"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log.debug("Could not read diarization sidecar %s: %s", path, exc)
        return None


def _load_emb_sidecar(session_dir: Path, channel: str, seg: int) -> dict | None:
    """Load an embeddings sidecar for *channel*/*seg*. Return None on error.

    Args:
        session_dir: Session directory.
        channel: Channel name.
        seg: Segment number (1-based).

    Returns:
        Parsed sidecar dict, or ``None`` if missing / malformed.
    """
    if seg == 1:
        path = session_dir / f"embeddings_{channel}.json"
    else:
        path = session_dir / f"embeddings_{channel}_seg{seg}.json"
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log.debug("Could not read embeddings sidecar %s: %s", path, exc)
        return None


# ---------------------------------------------------------------------------
# Label session — per-(segment, cluster) sample extraction (CR-1)
# ---------------------------------------------------------------------------


def _extract_segment_cluster_samples(
    session_dir: Path,
    n_segments: int,
    events: list[dict],
) -> dict[int, dict[str, dict[str, Any]]]:
    """Build per-(segment, cluster) sample info WITHOUT aggregating across segs.

    For each segment, reads that segment's diarization sidecar only.  Returns
    a nested dict keyed by (segment_number, cluster_label) with speaking
    duration, up to 2 transcript sample texts, and the longest-occurrence
    time span (for snippet playback and embedding lookup).

    This is intentionally NOT a reimplementation of
    ``diarizer.extract_speaker_samples`` — that function aggregates across
    segments, which conflates unrelated clusters sharing a label (CR-1/D6b).

    Args:
        session_dir: Session directory containing diarization sidecars.
        n_segments: Total number of segments in the session.
        events: Raw event list from ``transcript.jsonl``.

    Returns:
        ``{seg: {cluster_label: {duration_s, samples, longest_occurrence,
        channel, offset}}}`` where ``longest_occurrence`` is ``(start, end)``
        in audio-file coordinates for the longest contiguous run of that
        cluster in that segment.  The ``offset`` key carries the segment
        elapsed offset (for elapsed→audio-pos conversion).
    """
    result: dict[int, dict[str, dict[str, Any]]] = {}

    for seg in range(1, n_segments + 1):
        # Try sys first, then mic (same priority as _load_diarization)
        sidecar = None
        channel = None
        for ch in ("sys", "mic"):
            sidecar = _load_diar_sidecar(session_dir, ch, seg)
            if sidecar is not None:
                channel = ch
                break
        if sidecar is None:
            continue

        offset = int(sidecar.get("segment_elapsed_offset", 0))
        diar_segs = sidecar.get("segments", [])

        # Accumulate per-cluster info within this segment only
        cluster_runs: dict[str, list[tuple[float, float]]] = {}
        for s in diar_segs:
            lbl = s.get("speaker")
            if not lbl:
                continue
            start = float(s.get("start", 0.0))
            end = float(s.get("end", 0.0))
            cluster_runs.setdefault(lbl, []).append((start, end))

        seg_clusters: dict[str, dict[str, Any]] = {}
        for lbl, runs in cluster_runs.items():
            total_dur = sum(e - s for s, e in runs)
            longest = max(runs, key=lambda r: r[1] - r[0])
            seg_clusters[lbl] = {
                "duration_s": round(total_dur, 2),
                "samples": [],
                "longest_occurrence": longest,
                "channel": channel,
                "offset": offset,
            }

        # Assign transcript texts from THIS segment's events only
        cluster_texts: dict[str, list[tuple[int, str]]] = {}
        for ev in events:
            if ev.get("type") != "transcript":
                continue
            if ev.get("source") != channel:
                continue
            text = (ev.get("text") or "").strip()
            if not text:
                continue
            elapsed = int(ev.get("elapsed", 0))
            audio_pos = elapsed - offset

            # Attribute to first matching cluster (sorted for determinism)
            for lbl in sorted(seg_clusters.keys()):
                for s, e in cluster_runs[lbl]:
                    if s <= audio_pos <= e:
                        cluster_texts.setdefault(lbl, []).append(
                            (len(text.split()), text)
                        )
                        break
                else:
                    continue
                break

        for lbl in seg_clusters:
            items = sorted(cluster_texts.get(lbl, []), reverse=True)
            seg_clusters[lbl]["samples"] = [t for _, t in items[:2]]

        result[seg] = seg_clusters

    return result


# ---------------------------------------------------------------------------
# Label session — snippet playback (V13)
# ---------------------------------------------------------------------------


def _wait_for_stop_or_done(proc: subprocess.Popen) -> None:
    """Wait for *proc* to exit, or for Enter on a tty to terminate it early.

    On non-tty stdin (tests, headless runs), behaves like :meth:`Popen.wait`.
    On a tty, polls :func:`select.select` so the user can press Enter (or
    type any line) to cut playback short; the buffered line is consumed so
    it does not leak into the next ``input()`` call.
    """
    import contextlib

    if not sys.stdin.isatty():
        proc.wait()
        return
    try:
        while proc.poll() is None:
            ready, _, _ = select.select([sys.stdin], [], [], 0.1)
            if ready:
                proc.terminate()
                try:
                    proc.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                # Drain the line the user typed so it doesn't bleed into the
                # next input_fn() prompt as a stale name/decision.
                with contextlib.suppress(Exception):
                    sys.stdin.readline()
                return
    except Exception:
        # Best-effort: never let playback bookkeeping break the labeler loop.
        with contextlib.suppress(Exception):
            proc.terminate()


def _default_play_fn(audio_path: Path, start: float, duration: float) -> None:
    """Play an audio snippet via ffplay (or soundfile+afplay fallback).

    Playback runs in a background process; pressing Enter on a tty stops it
    early. On non-tty stdin the function blocks until playback completes,
    preserving prior behavior for tests and headless runs.

    Args:
        audio_path: Path to the audio file.
        start: Start time in seconds (within the audio file).
        duration: Duration to play in seconds.
    """
    if shutil.which("ffplay"):
        try:
            proc = subprocess.Popen(
                [
                    "ffplay",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-nodisp",
                    "-autoexit",
                    "-ss",
                    str(start),
                    "-t",
                    str(duration),
                    str(audio_path),
                ],
                stdin=subprocess.DEVNULL,
            )
        except Exception as exc:
            log.warning("ffplay launch failed: %s", exc)
            print(f"  Playback failed: {exc}")
            return
        if sys.stdin.isatty():
            print("  (playing — press Enter to stop)")
        _wait_for_stop_or_done(proc)
        return

    # Soundfile + afplay fallback
    try:
        import tempfile

        import soundfile as sf

        info = sf.info(str(audio_path))
        sr = info.samplerate
        start_frame = int(start * sr)
        n_frames = int(duration * sr)
        data, sr_actual = sf.read(
            str(audio_path),
            start=start_frame,
            frames=n_frames,
            dtype="float32",
        )
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
            tmp_path = tmp.name
        sf.write(tmp_path, data, sr_actual)
        try:
            proc = subprocess.Popen(
                ["afplay", tmp_path],
                stdin=subprocess.DEVNULL,
            )
            if sys.stdin.isatty():
                print("  (playing — press Enter to stop)")
            _wait_for_stop_or_done(proc)
        finally:
            import contextlib

            with contextlib.suppress(OSError):
                os.unlink(tmp_path)
    except Exception as exc:
        log.warning("afplay fallback failed: %s", exc)
        print(f"  Playback failed: {exc}")


# ---------------------------------------------------------------------------
# Label session — audio path resolver (for snippet playback)
# ---------------------------------------------------------------------------


def _audio_path_for_channel(session_dir: Path, channel: str, seg: int) -> Path | None:
    """Return the audio file for *channel*/*seg*, preferring FLAC.

    Args:
        session_dir: Session directory.
        channel: ``"sys"`` or ``"mic"``.
        seg: Segment number (1-based).

    Returns:
        Resolved :class:`~pathlib.Path` if found, otherwise ``None``.
    """
    return resolve_audio_path(session_dir, channel, seg)


# ---------------------------------------------------------------------------
# Label session — core interactive loop
# ---------------------------------------------------------------------------


def label_session(
    session_dir: Path,
    library: SpeakerLibrary,
    *,
    transcript_path: Path | None = None,
    input_fn: Callable[[str], str] = input,
    output_fn: Callable[[str], None] = print,
    play_fn: Callable[[Path, float, float], None] | None = None,
) -> LabelResult:
    """Interactive per-(segment, cluster) labeling loop.

    For each ``(segment, cluster)`` pair discovered from diarization sidecars:

    1. Compute a prefill suggestion from the library (D5), the sidecar's
       ``mic_speaker`` field (D7), or the legacy ``speaker_names`` hint.
    2. Display segment index, cluster label, total speaking duration, and up
       to 2 transcript samples.
    3. Offer a batch-accept prompt when one or more high-confidence or
       mic-prefill suggestions are available.
    4. Per-cluster: prompt the user to accept/type/play/skip/quit.
    5. On accept: look up the centroid embedding from the embeddings sidecar
       and admit ONE sample (the longest-duration occurrence in this segment)
       to the library, via :meth:`SpeakerLibrary.commit` (reload-mutate-save
       under an flock so a concurrent writer's admissions aren't clobbered).
    6. After the loop: write ``speakers_segments.json`` (always) and the flat
       ``speakers.json`` (only for cross-segment consistent labels).

    Args:
        session_dir: Completed session directory with diarization and embeddings
            sidecars produced by ``precompute_session``.
        library: Pre-loaded :class:`SpeakerLibrary` instance.
        transcript_path: Override for the transcript file location.  Defaults
            to ``session_dir / "transcript.jsonl"``.
        input_fn: Callable with the same signature as the built-in ``input``.
            Injectable for tests.
        output_fn: Callable with the same signature as the built-in ``print``.
            Injectable for tests.
        play_fn: Callable ``(audio_path, start_s, duration_s) -> None`` for
            snippet playback.  Defaults to :func:`_default_play_fn`.

    Returns:
        :class:`LabelResult` summarising decisions, admissions, conflicts, and
        skipped clusters.
    """
    if play_fn is None:
        play_fn = _default_play_fn

    tx_path = transcript_path or (session_dir / "transcript.jsonl")
    events = read_events(tx_path) if tx_path.exists() else []

    n_segments = _count_segments(tx_path) if tx_path.exists() else 1

    # Build per-(segment, cluster) sample info
    seg_cluster_info = _extract_segment_cluster_samples(session_dir, n_segments, events)

    # Enumerate all (seg, label) pairs in order
    all_pairs: list[tuple[int, str]] = []
    for seg in sorted(seg_cluster_info.keys()):
        for label in sorted(seg_cluster_info[seg].keys()):
            all_pairs.append((seg, label))

    if not all_pairs:
        output_fn("No diarization sidecars found — nothing to label.")
        return LabelResult(session_dir=session_dir)

    # ------------------------------------------------------------------
    # Pre-compute suggestions for every pair
    # ------------------------------------------------------------------

    def _get_suggestion(seg: int, label: str) -> tuple[str | None, bool]:
        """Return (suggestion_text, batch_eligible) for a cluster.

        Batch eligible means the user can accept in one pass without
        reviewing the cluster individually.
        """
        info = seg_cluster_info[seg][label]
        sidecar = None
        channel = info.get("channel") or "sys"
        sidecar = _load_diar_sidecar(session_dir, channel, seg)

        # D7: mic auto-prefill
        if sidecar and channel == "mic":
            mic_speaker = sidecar.get("mic_speaker")
            if mic_speaker:
                return mic_speaker, True

        # D5: library match on centroid embedding
        emb = _get_centroid_embedding(session_dir, channel, seg, label)
        if emb is not None:
            matches = library.match(emb)
            if matches:
                best = matches[0]
                if best.tier == "high":
                    return f"looks like {best.name} ({best.score:.2f})", True
                elif best.tier == "low":
                    return f"possibly {best.name} ({best.score:.2f})", False

        # Legacy speaker_names hint (position-order)
        if sidecar:
            speaker_names = sidecar.get("speaker_names", [])
            if speaker_names:
                all_labels = sorted({s["speaker"] for s in sidecar.get("segments", [])})
                try:
                    idx = all_labels.index(label)
                    if idx < len(speaker_names):
                        return speaker_names[idx], False
                except ValueError:
                    pass

        return None, False

    suggestions: dict[tuple[int, str], tuple[str | None, bool]] = {}
    batch_eligible_pairs: list[tuple[int, str]] = []
    for seg, label in all_pairs:
        sugg, eligible = _get_suggestion(seg, label)
        suggestions[(seg, label)] = (sugg, eligible)
        if eligible and sugg is not None:
            batch_eligible_pairs.append((seg, label))

    # ------------------------------------------------------------------
    # Batch-accept prompt
    # ------------------------------------------------------------------

    # Map from suggestion text → resolved name (strip the "looks like X (0.78)" part)
    def _name_from_suggestion(sugg: str) -> str:
        """Extract speaker name from a formatted suggestion string."""
        if sugg.startswith("looks like "):
            # "looks like Mike (0.78)" → "Mike"
            rest = sugg[len("looks like ") :]
            paren = rest.rfind(" (")
            return rest[:paren] if paren != -1 else rest
        if sugg.startswith("possibly "):
            rest = sugg[len("possibly ") :]
            paren = rest.rfind(" (")
            return rest[:paren] if paren != -1 else rest
        # mic_speaker — plain name
        return sugg

    # Pairs we will process manually (starts as all_pairs, minus batch-accepted)
    pairs_to_process = list(all_pairs)

    # decisions[(seg, label)] = name or None (skipped)
    decisions: dict[tuple[int, str], str | None] = {}

    if batch_eligible_pairs:
        n = len(batch_eligible_pairs)
        output_fn(f"Auto-accept {n} high-confidence + mic suggestion(s)? [Y/n]: ")
        try:
            ans = input_fn("").strip().lower()
        except EOFError:
            ans = "y"
        except KeyboardInterrupt:
            # Ctrl-C at the batch-accept prompt → treat as decline, fall through
            # to the per-cluster loop where another Ctrl-C will trigger graceful
            # exit. Newline keeps the terminal output tidy.
            output_fn("")
            ans = "n"

        if ans in ("", "y"):
            for pair in batch_eligible_pairs:
                sugg, _ = suggestions[pair]
                if sugg is not None:
                    decisions[pair] = _name_from_suggestion(sugg)
            # Remove batch-accepted from manual loop
            pairs_to_process = [p for p in all_pairs if p not in decisions]

    # ------------------------------------------------------------------
    # Per-cluster interactive loop
    # ------------------------------------------------------------------

    result = LabelResult(session_dir=session_dir)

    def _format_duration(seconds: float) -> str:
        """Return e.g. ``"1m20s"`` or ``"45s"``."""
        s = round(seconds)
        if s >= 60:
            return f"{s // 60}m{s % 60}s"
        return f"{s}s"

    total_pairs = len(all_pairs)
    pair_index = {pair: i + 1 for i, pair in enumerate(all_pairs)}

    quit_requested = False
    for seg, label in pairs_to_process:
        if quit_requested:
            break

        info = seg_cluster_info[seg][label]
        sugg, _ = suggestions[(seg, label)]
        idx = pair_index[(seg, label)]

        # Display cluster header
        dur_str = _format_duration(info["duration_s"])
        output_fn(f"  [seg {seg}, {idx}/{total_pairs}] {label} — {dur_str} speaking")
        for sample_text in info["samples"]:
            output_fn(f'    "{sample_text}"')

        sugg_display = f" [{sugg}]" if sugg else ""
        prompt = f"  Name{sugg_display}: "

        # Auto-play the snippet so the user doesn't have to type 'p' every
        # time — they need to hear the voice to identify it. play_fn is a
        # no-op when --no-play was passed (see _cmd_label), so this respects
        # the existing opt-out flag without a separate toggle.
        channel = info.get("channel", "sys")
        audio_path = _audio_path_for_channel(session_dir, channel, seg)
        if audio_path is not None and info["duration_s"] > 0:
            start, end = info["longest_occurrence"]
            play_fn(audio_path, start, end - start)

        # Per-cluster input loop (handle play)
        name: str | None = None
        while True:
            try:
                raw = input_fn(prompt).strip()
            except EOFError:
                log.info("EOF received in label loop — saving partial results")
                quit_requested = True
                break
            except KeyboardInterrupt:
                # Ctrl-C → graceful quit. Same effect as 'q': partial decisions
                # already in `decisions` get admitted, provenance gets written,
                # library.commit() runs (reload-mutate-save). Newline keeps the
                # prompt output tidy since the shell printed "^C" mid-line.
                output_fn("")
                log.info("KeyboardInterrupt received — saving partial results")
                quit_requested = True
                result.skipped_clusters.append((seg, label))
                break

            if raw.lower() == "q":
                quit_requested = True
                result.skipped_clusters.append((seg, label))
                break
            elif raw.lower() == "s":
                result.skipped_clusters.append((seg, label))
                break
            elif raw.lower() == "p":
                # Play snippet
                channel = info.get("channel", "sys")
                audio_path = _audio_path_for_channel(session_dir, channel, seg)
                if audio_path is not None:
                    start, end = info["longest_occurrence"]
                    play_fn(audio_path, start, end - start)
                else:
                    output_fn("  (no audio file found for playback)")
                # Stay in the loop for user to decide
                continue
            elif raw == "" and sugg is not None:
                # Accept suggestion
                name = _name_from_suggestion(sugg)
                break
            elif raw:
                name = raw
                break
            else:
                # Empty input, no suggestion — stay in loop
                output_fn("  (type a name, 's' to skip, 'p' to play, 'q' to quit)")

        if name is not None:
            decisions[(seg, label)] = name

    # Apply batch-accepted decisions too (already in decisions dict)
    # They're not in pairs_to_process but are already in decisions

    # ------------------------------------------------------------------
    # Admit to library + build provenance
    # ------------------------------------------------------------------

    def _do_admissions(fresh: SpeakerLibrary) -> None:
        for seg, label in all_pairs:
            name = decisions.get((seg, label))
            if name is None:
                # Not decided (skipped or quit before reaching)
                if (seg, label) not in result.skipped_clusters:
                    # quit_requested — record as skipped for completeness
                    pass
                continue

            info = seg_cluster_info[seg][label]
            channel = info.get("channel", "sys")
            seg_str = str(seg)

            # Record in provenance
            if seg_str not in result.segments_provenance:
                result.segments_provenance[seg_str] = {}
            result.segments_provenance[seg_str][label] = name

            # Attempt library admission
            emb = _get_centroid_embedding(session_dir, channel, seg, label)
            if emb is None:
                log.warning(
                    "No embedding for (%s, seg%d, %s) — skipping library admission",
                    session_dir.name,
                    seg,
                    label,
                )
                continue

            # Build metadata
            session_name = session_dir.name
            date_str = session_name[:10] if len(session_name) >= 10 else session_name

            # Look up match score at admission time
            matches = fresh.match(emb)
            sim_at_admission: float | None = None
            if matches:
                sim_at_admission = matches[0].score

            meta = SampleMeta(
                session=session_name,
                date=date_str,
                duration_s=info["duration_s"],
                similarity_at_admission=sim_at_admission,
                embedding_model=fresh.embedding_model,
            )

            admit_result = fresh.admit(name, emb, meta)
            if admit_result.ok:
                log.info(
                    "Admitted sample %s for %r from %s seg%d %s",
                    admit_result.sample_id,
                    name,
                    session_dir.name,
                    seg,
                    label,
                )
                if admit_result.sample_id:
                    result.admitted_samples.append(admit_result.sample_id)
            else:
                log.info(
                    "Library admission rejected for %r (%s seg%d %s): %s",
                    name,
                    session_dir.name,
                    seg,
                    label,
                    admit_result.reason,
                )

    library.commit(_do_admissions)

    # ------------------------------------------------------------------
    # Write provenance sidecar (always — D6b / CR-2)
    # ------------------------------------------------------------------

    save_segment_overrides(session_dir, result.segments_provenance)

    # ------------------------------------------------------------------
    # Compute flat speakers.json (D6b)
    # ------------------------------------------------------------------

    # Collect all cluster labels across segments and check for consistency
    label_to_names: dict[str, list[tuple[int, str]]] = {}
    for seg_str, seg_decisions in result.segments_provenance.items():
        for label, name in seg_decisions.items():
            label_to_names.setdefault(label, []).append((int(seg_str), name))

    flat_mappings: dict[str, str] = {}
    for label, seg_name_pairs in label_to_names.items():
        names_used = {n for _, n in seg_name_pairs}
        if len(names_used) == 1:
            flat_mappings[label] = names_used.pop()
        else:
            # Conflict — skip this label from flat speakers.json
            parts = ", ".join(f"{n}@seg{s}" for s, n in sorted(seg_name_pairs))
            warning = (
                f"{label} split across segments ({parts}) "
                f"— not written to speakers.json"
            )
            result.conflict_warnings.append(warning)
            output_fn(f"  Warning: {warning}")

    result.flat_speakers_json = flat_mappings

    if flat_mappings:
        save_speaker_overrides(session_dir, flat_mappings)

    result.quit_requested = quit_requested
    return result


# ---------------------------------------------------------------------------
# Label session — embedding lookup helper
# ---------------------------------------------------------------------------


def _get_centroid_embedding(
    session_dir: Path, channel: str, seg: int, label: str
) -> np.ndarray | None:
    """Return the centroid embedding for *label* from the embeddings sidecar.

    Args:
        session_dir: Session directory.
        channel: Channel name.
        seg: Segment number.
        label: Cluster label (e.g. ``"SPEAKER_00"``).

    Returns:
        256-float :class:`numpy.ndarray`, or ``None`` if missing or zero-norm.
    """
    emb_sidecar = _load_emb_sidecar(session_dir, channel, seg)
    if emb_sidecar is None:
        return None

    labels = emb_sidecar.get("labels", [])
    embeddings_list = emb_sidecar.get("embeddings", [])

    try:
        idx = labels.index(label)
    except ValueError:
        log.debug(
            "Label %r not found in embeddings sidecar for %s seg%d %s",
            label,
            session_dir.name,
            seg,
            channel,
        )
        return None

    if idx >= len(embeddings_list):
        return None

    emb = np.array(embeddings_list[idx], dtype=np.float64)

    if float(np.linalg.norm(emb)) <= 0.0:
        log.warning(
            "Zero-norm embedding for %r in %s seg%d %s — skipping admission",
            label,
            session_dir.name,
            seg,
            channel,
        )
        return None

    return emb


# ---------------------------------------------------------------------------
# Calibration — data types and math (D6 / Task 4.2)
# ---------------------------------------------------------------------------


@dataclass
class CalibrationReport:
    """Summary of a calibration run.

    Attributes:
        n_sessions_scanned: Number of session directories inspected.
        n_labeled_clusters: Count of (session, channel, segment, name, embedding)
            tuples collected with a usable (non-zero-norm) embedding.
        same_speaker_pairs: Number of within-name cosine pairs evaluated.
        diff_speaker_pairs: Number of cross-name cosine pairs evaluated.
        same_mean: Mean cosine similarity of same-speaker pairs (L2-normalised).
        same_std: Standard deviation of same-speaker pairs.
        diff_mean: Mean cosine similarity of diff-speaker pairs.
        diff_std: Standard deviation of diff-speaker pairs.
        t_high: Chosen high-confidence threshold.
        t_low: Chosen low-confidence threshold.
        used_defaults: True when no reliable distribution was available and
            the pre-calibration defaults (0.70, 0.55) were retained.
        warnings: Human-readable notes (e.g. single-speaker corpus).
    """

    n_sessions_scanned: int
    n_labeled_clusters: int
    same_speaker_pairs: int
    diff_speaker_pairs: int
    same_mean: float
    same_std: float
    diff_mean: float
    diff_std: float
    t_high: float
    t_low: float
    used_defaults: bool
    warnings: list[str]


#: Default thresholds retained when calibration cannot produce reliable stats.
_DEFAULT_T_HIGH = 0.70
_DEFAULT_T_LOW = 0.55


def collect_labeled_embeddings(
    recordings_dir: Path,
) -> tuple[list[tuple[str, str, int, str, np.ndarray]], int]:
    """Walk *recordings_dir* and return labeled embeddings from on-disk sidecars.

    For each session that has BOTH a provenance sidecar
    (``speakers_segments.json`` — Phase 4a) AND embeddings sidecars (Phase 2),
    extract every ``(segment, cluster_label, name)`` triple, look up the
    cluster's embedding row by label index (V2 alignment), skip zero-norm rows
    (V5), and emit a 5-tuple.

    Falls back to the flat ``speakers.json`` when ``speakers_segments.json`` is
    absent (CR-2) — supports single-segment sessions labeled before the
    per-segment provenance format was introduced.

    Args:
        recordings_dir: Root recordings directory to scan.

    Returns:
        A pair ``(labeled, n_sessions_scanned)`` where *labeled* is a list of
        ``(session_name, channel, segment, name, embedding)`` tuples and
        *n_sessions_scanned* is the number of session directories inspected.
    """
    labeled: list[tuple[str, str, int, str, np.ndarray]] = []
    n_scanned = 0

    if not recordings_dir.is_dir():
        return labeled, n_scanned

    for child in sorted(recordings_dir.iterdir()):
        if not child.is_dir():
            continue

        n_scanned += 1
        session_name = child.name

        # Determine per-segment label decisions.
        # Priority: speakers_segments.json (CR-2) > flat speakers.json fallback.
        seg_prov_path = child / _SEG_OVERRIDES_FILENAME
        if seg_prov_path.exists():
            try:
                prov = json.loads(seg_prov_path.read_text(encoding="utf-8"))
                seg_decisions: dict[int, dict[str, str]] = {
                    int(seg_str): {lbl: name for lbl, name in decisions.items()}
                    for seg_str, decisions in prov.get("segments", {}).items()
                }
            except (OSError, json.JSONDecodeError, ValueError, AttributeError) as exc:
                log.debug("Could not read %s: %s", seg_prov_path, exc)
                seg_decisions = {}
        else:
            # Fall back to flat speakers.json mapped to segment 1 only
            flat_path = child / "speakers.json"
            if not flat_path.exists():
                continue
            try:
                flat = json.loads(flat_path.read_text(encoding="utf-8"))
                mappings: dict[str, str] = flat.get("mappings", {})
                seg_decisions = {1: mappings} if mappings else {}
            except (OSError, json.JSONDecodeError, AttributeError) as exc:
                log.debug("Could not read %s: %s", flat_path, exc)
                continue

        if not seg_decisions:
            continue

        # For each (segment, label) decision, look up embedding from sidecar.
        for seg, label_name_map in seg_decisions.items():
            try:
                label_items = label_name_map.items()
            except AttributeError as exc:
                log.debug(
                    "Malformed label map for %s seg %s: %s", session_name, seg, exc
                )
                continue
            for label, name in label_items:
                if not name:
                    continue
                # Try channels in priority order: sys first, then mic.
                for channel in ("sys", "mic"):
                    emb_sidecar = _load_emb_sidecar(child, channel, seg)
                    if emb_sidecar is None:
                        continue
                    labels_list = emb_sidecar.get("labels", [])
                    embeddings_list = emb_sidecar.get("embeddings", [])
                    try:
                        idx = labels_list.index(label)
                    except ValueError:
                        continue
                    if idx >= len(embeddings_list):
                        continue
                    emb = np.array(embeddings_list[idx], dtype=np.float64)
                    if float(np.linalg.norm(emb)) <= 0.0:
                        log.debug(
                            "Skipping zero-norm embedding: %s seg%d %s %s",
                            session_name,
                            seg,
                            channel,
                            label,
                        )
                        continue
                    labeled.append((session_name, channel, seg, name, emb))
                    break  # Found valid embedding on this channel — move on.

    return labeled, n_scanned


def compute_calibration(
    labeled: list[tuple[str, str, int, str, np.ndarray]],
    *,
    rng_seed: int = 0,
    max_pairs_per_class: int = 10_000,
) -> CalibrationReport:
    """Compute same/different-speaker cosine distributions and pick thresholds.

    Pair generation:
    - Same-speaker: all within-name pairs, capped to *max_pairs_per_class*.
    - Diff-speaker: cross-name pairs, capped — sampled deterministically via
      ``np.random.default_rng(rng_seed)``.

    Threshold heuristic (intentionally simple and defensive — re-run after
    more labeling to refine):
    - ``t_high = mean(same) - 1*std(same)``, clamped to ``[0.55, 0.95]``.
      Intuition: 1 SD below same-speaker mean catches the bulk of true
      matches while leaving headroom.  Tunable: change the SD multiplier.
    - ``t_low = max(diff_mean + 2*std(diff), 0.45)``, clamped to
      ``[0.40, t_high - 0.05]``.  2 SDs above diff-mean suppresses most
      cross-speaker noise; never above t_high; never below 0.40.
    - If either distribution is empty or t_high <= t_low after clamping:
      keep defaults (0.70, 0.55), set used_defaults=True, append a warning.

    All cosines are computed on L2-normalised vectors (V4).

    Args:
        labeled: List of ``(session, channel, segment, name, embedding)``
            tuples as returned by :func:`collect_labeled_embeddings`.
        rng_seed: Seed for the diff-speaker pair sampler (deterministic).
        max_pairs_per_class: Maximum pair count per distribution
            (protects memory/runtime — 10 k is plenty).

    Returns:
        :class:`CalibrationReport` with distributions, chosen thresholds,
        and any diagnostic warnings.
    """
    warnings_list: list[str] = []

    # Group normalised embeddings by name.
    groups: dict[str, list[np.ndarray]] = {}
    for _, _channel, _seg, name, emb in labeled:
        norm = float(np.linalg.norm(emb))
        # A non-finite norm (NaN/Infinity) must be skipped explicitly --
        # `NaN <= 0.0` is False, so a bare `norm <= 0.0` guard lets a
        # poisoned embedding through, where it then poisons every cosine
        # computed against it (INV-8 root cause).
        if not np.isfinite(norm) or norm <= 0.0:
            continue
        groups.setdefault(name, []).append(emb / norm)

    n_labeled = sum(len(v) for v in groups.values())

    # --- Build same-speaker pairs ---
    same_cosines: list[float] = []
    rng = np.random.default_rng(rng_seed)

    for _name, vecs in groups.items():
        pairs: list[tuple[int, int]] = []
        n = len(vecs)
        for i in range(n):
            for j in range(i + 1, n):
                pairs.append((i, j))
        if len(pairs) > max_pairs_per_class:
            idxs = rng.choice(len(pairs), size=max_pairs_per_class, replace=False)
            pairs = [pairs[int(k)] for k in idxs]
        for i, j in pairs:
            same_cosines.append(float(np.dot(vecs[i], vecs[j])))

    # --- Build diff-speaker pairs ---
    diff_cosines: list[float] = []
    name_list = sorted(groups.keys())
    all_diff_pairs: list[tuple[str, int, str, int]] = []
    for ni, name_a in enumerate(name_list):
        for name_b in name_list[ni + 1 :]:
            for i in range(len(groups[name_a])):
                for j in range(len(groups[name_b])):
                    all_diff_pairs.append((name_a, i, name_b, j))

    if len(all_diff_pairs) > max_pairs_per_class:
        idxs = rng.choice(len(all_diff_pairs), size=max_pairs_per_class, replace=False)
        all_diff_pairs = [all_diff_pairs[int(k)] for k in idxs]

    for name_a, i, name_b, j in all_diff_pairs:
        diff_cosines.append(float(np.dot(groups[name_a][i], groups[name_b][j])))

    n_same = len(same_cosines)
    n_diff = len(diff_cosines)

    same_arr = np.array(same_cosines, dtype=np.float64)
    diff_arr = np.array(diff_cosines, dtype=np.float64)

    same_mean = float(np.mean(same_arr)) if n_same > 0 else 0.0
    same_std = float(np.std(same_arr)) if n_same > 0 else 0.0
    diff_mean = float(np.mean(diff_arr)) if n_diff > 0 else 0.0
    diff_std = float(np.std(diff_arr)) if n_diff > 0 else 0.0

    # --- Threshold computation ---
    use_defaults = False
    t_high = _DEFAULT_T_HIGH
    t_low = _DEFAULT_T_LOW

    if n_same == 0 or n_diff == 0:
        use_defaults = True
        if n_same == 0:
            warnings_list.append(
                "No same-speaker pairs found (single speaker or no embeddings);"
                " retaining default thresholds."
            )
        if n_diff == 0:
            if len(groups) == 1:
                warnings_list.append(
                    "Only one speaker name in corpus; cannot compute"
                    " diff-speaker distribution — retaining default thresholds."
                )
            else:
                warnings_list.append(
                    "No diff-speaker pairs found; retaining default thresholds."
                )
    else:
        # t_high = mean(same) - 1*std(same), clamped to [0.55, 0.95]
        raw_t_high = same_mean - 1.0 * same_std
        t_high = float(np.clip(raw_t_high, 0.55, 0.95))

        # t_low = max(diff_mean + 2*std(diff), 0.45), clamped to [0.40, t_high - 0.05]
        raw_t_low = max(diff_mean + 2.0 * diff_std, 0.45)
        t_low = float(np.clip(raw_t_low, 0.40, t_high - 0.05))

        # INV-8: never return a non-finite threshold. A NaN embedding that
        # slipped past the norm guard above would poison same/diff cosines,
        # then their mean/std, then this clip -- and `NaN <= t_low` is False,
        # so a bare `t_high <= t_low` check alone would not catch it.
        finite = math.isfinite(t_high) and math.isfinite(t_low)
        if not finite or t_high <= t_low:
            use_defaults = True
            bad_t_high, bad_t_low = t_high, t_low
            t_high = _DEFAULT_T_HIGH
            t_low = _DEFAULT_T_LOW
            if not finite:
                warnings_list.append(
                    f"Computed threshold(s) non-finite (t_high={bad_t_high!r},"
                    f" t_low={bad_t_low!r}); retaining default thresholds."
                )
            else:
                warnings_list.append(
                    f"Computed t_high ({bad_t_high:.3f}) <= t_low"
                    f" ({bad_t_low:.3f}) after clamping; retaining default"
                    " thresholds."
                )

    if use_defaults and not warnings_list:
        warnings_list.append("Retaining default thresholds (0.70, 0.55).")

    return CalibrationReport(
        n_sessions_scanned=0,  # filled in by run_calibration
        n_labeled_clusters=n_labeled,
        same_speaker_pairs=n_same,
        diff_speaker_pairs=n_diff,
        same_mean=same_mean,
        same_std=same_std,
        diff_mean=diff_mean,
        diff_std=diff_std,
        t_high=t_high,
        t_low=t_low,
        used_defaults=use_defaults,
        warnings=warnings_list,
    )


def run_calibration(
    recordings_dir: Path,
    library: SpeakerLibrary,
    *,
    dry_run: bool = False,
) -> CalibrationReport:
    """Collect labeled embeddings, compute calibration, optionally update library.

    This is the shared implementation called by both ``_cmd_calibrate`` and at
    the end of ``_cmd_label``.

    Args:
        recordings_dir: Root recordings directory to scan.
        library: Pre-loaded :class:`SpeakerLibrary` instance.
        dry_run: When True, compute and print the report but do NOT call
            :meth:`~SpeakerLibrary.set_thresholds` or
            :meth:`~SpeakerLibrary.save`.

    Returns:
        :class:`CalibrationReport` summarising the calibration run.
    """
    labeled, n_scanned = collect_labeled_embeddings(recordings_dir)
    report = compute_calibration(labeled)
    report.n_sessions_scanned = n_scanned

    _print_calibration_report(report)

    if not dry_run:
        library.commit(lambda fresh: fresh.set_thresholds(report.t_high, report.t_low))
        print("  Library thresholds updated.")
    else:
        print("  (dry-run: library not modified)")

    return report


def _print_calibration_report(report: CalibrationReport) -> None:
    """Print a formatted calibration report to stdout.

    Args:
        report: Populated :class:`CalibrationReport` instance.
    """
    print()
    print("  Calibration report")
    print("  " + "─" * 38)
    print(f"  Sessions scanned: {report.n_sessions_scanned}")
    print(f"  Labeled clusters: {report.n_labeled_clusters}")
    print(
        f"  Same-speaker pairs: {report.same_speaker_pairs}"
        f"  mean={report.same_mean:.2f} ± {report.same_std:.2f}"
    )
    print(
        f"  Diff-speaker pairs: {report.diff_speaker_pairs}"
        f"  mean={report.diff_mean:.2f} ± {report.diff_std:.2f}"
    )
    print(f"  Chosen thresholds: T_high={report.t_high:.2f}  T_low={report.t_low:.2f}")
    print(f"  (Defaults retained: {str(report.used_defaults).lower()})")
    for w in report.warnings:
        print(f"  Warning: {w}")


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

_USAGE = """\
usage: scarecrow speakers <verb> [options]

Verbs:
  precompute   Re-run diarization + capture embeddings for archived sessions.
  label        Interactively label speaker clusters and build voice library.
  calibrate    Compute same/diff-speaker distributions and update thresholds.
  list         Show all speakers in the voice fingerprint library.
  show         Show samples for a named speaker.
  prune        Remove samples for a named speaker (all or by sample ID).
  rebuild      Regenerate the library from on-disk labeled embeddings.

scarecrow speakers precompute [--all | --since YYYY-MM-DD | DIR...] \
[--force] [--recordings-dir PATH]

  selection (one required):
    --all                    All eligible sessions under recordings dir
    --since YYYY-MM-DD       Sessions on or after this date
    DIR...                   One or more explicit session directories

  options:
    --force                  Re-run even if coherent sidecars already exist
    --recordings-dir PATH    Recordings root (default: ~/recordings)

scarecrow speakers label [--all-pending | DIR...] [--no-play] \
[--no-calibrate] [--recordings-dir PATH]

  selection (one required):
    --all-pending            All sessions with coherent sidecars but no
                             speakers_segments.json yet
    DIR...                   One or more explicit session directories

  options:
    --no-play                Disable audio snippet playback
    --no-calibrate           Skip post-label calibration
    --recordings-dir PATH    Recordings root (default: ~/recordings)

scarecrow speakers calibrate [--dry-run] [--recordings-dir PATH]

  options:
    --dry-run                Print report but do not update library thresholds
    --recordings-dir PATH    Recordings root (default: ~/recordings)

scarecrow speakers list [--recordings-dir PATH] [--json]

  options:
    --json                   Print library.stats() as JSON instead of table
    --recordings-dir PATH    Recordings root (default: ~/recordings)

scarecrow speakers show <name> [--recordings-dir PATH] [--json]

  options:
    --json                   Print the speaker's sample list as JSON
    --recordings-dir PATH    Recordings root (default: ~/recordings)

scarecrow speakers prune <name> [--sample SAMPLE_ID] [--recordings-dir PATH] [--yes]

  options:
    --sample SAMPLE_ID       Remove only this specific sample ID
    --yes                    Skip confirmation prompt
    --recordings-dir PATH    Recordings root (default: ~/recordings)

scarecrow speakers rebuild [--recordings-dir PATH] [--dry-run]

  options:
    --dry-run                Compute would-be library but do not save
    --recordings-dir PATH    Recordings root (default: ~/recordings)
"""


def cli_speakers(argv: list[str]) -> int:
    """Dispatch ``scarecrow speakers <verb>`` subcommands.

    Supported verbs: ``precompute``, ``label``.  Unknown verbs print usage
    and return exit code 2.

    Args:
        argv: Arguments after ``speakers`` (i.e. ``sys.argv[2:]``).

    Returns:
        Process exit code (0 = success, 1 = partial failure, 2 = usage error).
    """
    import sys

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )

    if not argv or argv[0] in ("--help", "-h"):
        print(_USAGE)
        return 0

    verb = argv[0]
    if verb == "precompute":
        return _cmd_precompute(argv[1:])
    elif verb == "label":
        return _cmd_label(argv[1:])
    elif verb == "calibrate":
        return _cmd_calibrate(argv[1:])
    elif verb == "list":
        return _cmd_list(argv[1:])
    elif verb == "show":
        return _cmd_show(argv[1:])
    elif verb == "prune":
        return _cmd_prune(argv[1:])
    elif verb == "rebuild":
        return _cmd_rebuild(argv[1:])
    else:
        print(f"Unknown speakers verb: {verb!r}", file=sys.stderr)
        print(_USAGE, file=sys.stderr)
        return 2


def _cmd_precompute(argv: list[str]) -> int:
    """Implementation of ``scarecrow speakers precompute``."""
    import sys

    # --- Parse flags ---
    force = False
    use_all = False
    since: date | None = None
    recordings_dir = _cfg.DEFAULT_RECORDINGS_DIR
    explicit_dirs: list[Path] = []

    remaining: list[str] = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--force":
            force = True
        elif arg == "--all":
            use_all = True
        elif arg == "--since":
            i += 1
            if i >= len(argv):
                print("--since requires a date argument (YYYY-MM-DD)", file=sys.stderr)
                return 2
            try:
                since = date.fromisoformat(argv[i])
            except ValueError:
                print(
                    f"Invalid --since date: {argv[i]!r} (expected YYYY-MM-DD)",
                    file=sys.stderr,
                )
                return 2
        elif arg == "--recordings-dir":
            i += 1
            if i >= len(argv):
                print("--recordings-dir requires a path argument", file=sys.stderr)
                return 2
            recordings_dir = Path(argv[i]).expanduser().resolve()
        elif arg.startswith("-"):
            print(f"Unknown option: {arg!r}", file=sys.stderr)
            print(_USAGE, file=sys.stderr)
            return 2
        else:
            remaining.append(arg)
        i += 1

    # Treat positional args as explicit directories
    for d in remaining:
        explicit_dirs.append(Path(d).expanduser().resolve())

    # --- Validate selection ---
    has_selection = use_all or since is not None or explicit_dirs
    if not has_selection:
        print("Specify --all, --since DATE, or one or more DIR paths.", file=sys.stderr)
        print(_USAGE, file=sys.stderr)
        return 2

    # --- Discover sessions ---
    if explicit_dirs:
        sessions = discover_sessions(
            recordings_dir,
            explicit_dirs=explicit_dirs,
        )
    elif since is not None:
        sessions = discover_sessions(recordings_dir, since=since)
    else:
        sessions = discover_sessions(recordings_dir)

    total = len(sessions)
    if total == 0:
        print("No eligible sessions found.")
        return 0

    print(f"Found {total} session(s) to process.")

    # --- Process sessions ---
    n_done = 0
    n_skipped = 0
    n_failed = 0
    failed_names: list[str] = []
    wall_times: list[float] = []

    for idx, session_dir in enumerate(sessions, 1):
        remaining_count = total - idx
        if wall_times and remaining_count > 0:
            mean_time = sum(wall_times) / len(wall_times)
            eta_s = mean_time * remaining_count
            eta_str = f" ETA {eta_s:.0f}s"
        else:
            eta_str = ""

        print(f"[{idx}/{total}] {session_dir.name}{eta_str}", flush=True)

        t0 = time.monotonic()
        try:
            result = precompute_session(
                session_dir,
                force=force,
                progress_callback=lambda msg: print(f"  {msg}", flush=True),
            )
        except Exception:
            log.exception("Unexpected error processing session %s", session_dir)
            result = PrecomputeResult(
                outcome=PrecomputeOutcome.FAILED,
                detail="Unexpected exception (see log).",
            )

        elapsed = time.monotonic() - t0

        if result.outcome == PrecomputeOutcome.DONE:
            n_done += 1
            wall_times.append(elapsed)
            print(f"  done ({elapsed:.1f}s)", flush=True)
        elif result.outcome == PrecomputeOutcome.SKIPPED:
            n_skipped += 1
            print(f"  skipped — {result.detail}", flush=True)
        else:
            n_failed += 1
            failed_names.append(session_dir.name)
            print(f"  FAILED — {result.detail}", flush=True)

    # --- Summary ---
    print()
    print(f"Summary: {n_done}/{total} done, {n_skipped} skipped, {n_failed} failed.")
    if failed_names:
        print("Failed sessions:")
        for name in failed_names:
            print(f"  {name}")

    return 1 if n_failed > 0 else 0


def _discover_pending_label_sessions(recordings_dir: Path) -> list[Path]:
    """Return sessions that have coherent sidecars but no provenance sidecar yet.

    A session is "pending label" when:
    - It is an eligible completed session (audio + transcript + session_end).
    - It has coherent diarization + embeddings sidecars (precompute was run).
    - It does NOT have a ``speakers_segments.json`` yet (not yet labeled).

    Args:
        recordings_dir: Root directory to scan.

    Returns:
        Sorted list of eligible session directories.
    """
    candidates = discover_sessions(recordings_dir)
    pending: list[Path] = []
    for sess in candidates:
        if (sess / _SEG_OVERRIDES_FILENAME).exists():
            continue
        if has_coherent_artifacts(sess, _CURRENT_MODEL):
            pending.append(sess)
    return pending


def _cmd_label(argv: list[str]) -> int:
    """Implementation of ``scarecrow speakers label``."""
    import sys

    recordings_dir = _cfg.DEFAULT_RECORDINGS_DIR
    use_all_pending = False
    no_play = False
    no_calibrate = False
    explicit_dirs: list[Path] = []

    remaining: list[str] = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--all-pending":
            use_all_pending = True
        elif arg == "--no-play":
            no_play = True
        elif arg == "--no-calibrate":
            no_calibrate = True
        elif arg == "--recordings-dir":
            i += 1
            if i >= len(argv):
                print("--recordings-dir requires a path argument", file=sys.stderr)
                return 2
            recordings_dir = Path(argv[i]).expanduser().resolve()
        elif arg.startswith("-"):
            print(f"Unknown option: {arg!r}", file=sys.stderr)
            print(_USAGE, file=sys.stderr)
            return 2
        else:
            remaining.append(arg)
        i += 1

    for d in remaining:
        explicit_dirs.append(Path(d).expanduser().resolve())

    has_selection = use_all_pending or explicit_dirs
    if not has_selection:
        print("Specify --all-pending or one or more DIR paths.", file=sys.stderr)
        print(_USAGE, file=sys.stderr)
        return 2

    # Discover sessions
    if use_all_pending:
        sessions = _discover_pending_label_sessions(recordings_dir)
    else:
        # Validate explicit dirs
        sessions = []
        for d in explicit_dirs:
            if not d.is_dir():
                print(f"Not a directory: {d}", file=sys.stderr)
                continue
            sessions.append(d)

    if not sessions:
        print("No sessions to label.")
        return 0

    print(f"Found {len(sessions)} session(s) to label.")

    library_path = SpeakerLibrary.default_path(recordings_dir)
    library = SpeakerLibrary.load(library_path)

    play_fn = None if not no_play else (lambda *_a: None)  # type: ignore[assignment]

    total_admitted = 0
    total_conflicts = 0
    failed_sessions: list[str] = []

    for idx, session_dir in enumerate(sessions, 1):
        print(f"\n[{idx}/{len(sessions)}] {session_dir.name}", flush=True)
        try:
            label_result = label_session(
                session_dir,
                library,
                play_fn=play_fn,
            )
        except Exception:
            log.exception("label_session failed for %s", session_dir)
            failed_sessions.append(session_dir.name)
            continue

        n_admitted = len(label_result.admitted_samples)
        n_conflicts = len(label_result.conflict_warnings)
        n_skipped = len(label_result.skipped_clusters)
        total_admitted += n_admitted
        total_conflicts += n_conflicts
        print(
            f"  admitted={n_admitted} conflicts={n_conflicts} skipped={n_skipped}",
            flush=True,
        )

        if label_result.quit_requested:
            remaining = len(sessions) - idx
            print(
                f"\nQuit requested — stopping batch. {remaining} session(s) "
                f"remain unlabeled (re-run --all-pending to resume).",
                flush=True,
            )
            break

    # Final summary
    print()
    print(
        f"Labeling complete: {len(sessions)} session(s), "
        f"{total_admitted} total admission(s), "
        f"{total_conflicts} conflict(s)."
    )
    if failed_sessions:
        print("Failed sessions:")
        for name in failed_sessions:
            print(f"  {name}")

    # Post-label calibration (D6) — skipped when --no-calibrate is passed.
    if not no_calibrate:
        try:
            run_calibration(recordings_dir, library)
        except Exception:
            log.exception("Calibration failed after labeling")
            print("  Warning: post-label calibration failed (see log).")

    return 1 if failed_sessions else 0


def _cmd_calibrate(argv: list[str]) -> int:
    """Implementation of ``scarecrow speakers calibrate``.

    Loads the speaker library, verifies model match, collects labeled embeddings
    from on-disk sidecars, computes same/diff-speaker distributions, prints a
    calibration report, and (unless ``--dry-run``) updates the library thresholds.

    Returns exit code 1 on model mismatch so that callers can detect the error
    programmatically without writing stale thresholds.
    """
    import sys

    recordings_dir = _cfg.DEFAULT_RECORDINGS_DIR
    dry_run = False

    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--dry-run":
            dry_run = True
        elif arg == "--recordings-dir":
            i += 1
            if i >= len(argv):
                print("--recordings-dir requires a path argument", file=sys.stderr)
                return 2
            recordings_dir = Path(argv[i]).expanduser().resolve()
        elif arg.startswith("-"):
            print(f"Unknown option: {arg!r}", file=sys.stderr)
            print(_USAGE, file=sys.stderr)
            return 2
        i += 1

    library_path = SpeakerLibrary.default_path(recordings_dir)
    library = SpeakerLibrary.load(library_path)

    if not library.model_matches():
        print(
            "Error: library embedding model does not match the current model."
            " Rebuild the library before calibrating.",
            file=sys.stderr,
        )
        return 1

    run_calibration(recordings_dir, library, dry_run=dry_run)
    return 0


# ---------------------------------------------------------------------------
# _cmd_list
# ---------------------------------------------------------------------------

_RULE = "─" * 38


def _cmd_list(argv: list[str]) -> int:
    """Implementation of ``scarecrow speakers list``.

    Prints a human-readable table of all speakers and sample counts, or the
    raw ``library.stats()`` dict as JSON when ``--json`` is passed.

    Args:
        argv: Arguments after ``list``.

    Returns:
        Exit code (0 = success, 2 = usage error).
    """
    import sys

    recordings_dir = _cfg.DEFAULT_RECORDINGS_DIR
    as_json = False

    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--json":
            as_json = True
        elif arg == "--recordings-dir":
            i += 1
            if i >= len(argv):
                print("--recordings-dir requires a path argument", file=sys.stderr)
                return 2
            recordings_dir = Path(argv[i]).expanduser().resolve()
        elif arg.startswith("-"):
            print(f"Unknown option: {arg!r}", file=sys.stderr)
            print(_USAGE, file=sys.stderr)
            return 2
        i += 1

    library_path = SpeakerLibrary.default_path(recordings_dir)
    library = SpeakerLibrary.load(library_path)
    stats = library.stats()

    if as_json:
        print(json.dumps(stats, indent=2))
        return 0

    if stats["total_speakers"] == 0:
        print("  (no speakers in library yet)")
        return 0

    model_ok = library.model_matches()
    model_match_str = "yes" if model_ok else "NO — rebuild recommended"

    print()
    print("  Voice fingerprint library")
    print("  " + _RULE)
    print(f"  Path: {library_path}")
    print(
        f"  Embedding model: {stats['embedding_model']}"
        f"  (matches current: {model_match_str})"
    )
    t = stats["thresholds"]
    print(f"  Thresholds: T_high={t['T_high']:.2f}  T_low={t['T_low']:.2f}")
    n = stats["total_speakers"]
    print(f"  Speakers ({n}):")
    for name, count in sorted(
        stats["samples_per_speaker"].items(), key=lambda kv: -kv[1]
    ):
        print(f"    {name:<16}{count} sample{'s' if count != 1 else ''}")
    print()
    return 0


# ---------------------------------------------------------------------------
# _cmd_show
# ---------------------------------------------------------------------------


def _cmd_show(argv: list[str]) -> int:
    """Implementation of ``scarecrow speakers show <name>``.

    Lists per-sample metadata for the named speaker.  With ``--json``, prints
    the raw sample list (sample_id + meta dicts) as JSON.

    Args:
        argv: Arguments after ``show``.

    Returns:
        Exit code (0 = success, 1 = name not found, 2 = usage error).
    """
    import sys

    recordings_dir = _cfg.DEFAULT_RECORDINGS_DIR
    as_json = False
    name: str | None = None

    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--json":
            as_json = True
        elif arg == "--recordings-dir":
            i += 1
            if i >= len(argv):
                print("--recordings-dir requires a path argument", file=sys.stderr)
                return 2
            recordings_dir = Path(argv[i]).expanduser().resolve()
        elif arg.startswith("-"):
            print(f"Unknown option: {arg!r}", file=sys.stderr)
            print(_USAGE, file=sys.stderr)
            return 2
        else:
            if name is None:
                name = arg
            else:
                print(f"Unexpected positional argument: {arg!r}", file=sys.stderr)
                return 2
        i += 1

    if name is None:
        print("usage: scarecrow speakers show <name> [options]", file=sys.stderr)
        return 2

    library_path = SpeakerLibrary.default_path(recordings_dir)

    # Read library JSON directly to access sample-level data without modifying
    # speaker_library.py (which is frozen for this phase).
    if not library_path.exists():
        print(f"  No samples for {name!r} in the library.")
        return 1

    try:
        data = json.loads(library_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"  Error reading library: {exc}", file=sys.stderr)
        return 1

    speakers: dict[str, list[dict]] = data.get("speakers", {})
    samples = speakers.get(name)

    if not samples:
        print(f"  No samples for {name!r} in the library.")
        return 1

    if as_json:
        print(json.dumps(samples, indent=2))
        return 0

    n = len(samples)
    print()
    print(f"  {name} — {n} sample{'s' if n != 1 else ''}")
    print("  " + _RULE)
    for idx, sample in enumerate(samples, 1):
        sid = sample.get("sample_id", "?")
        meta = sample.get("meta", {})
        session = meta.get("session", "?")
        date_str = meta.get("date", "?")
        dur = meta.get("duration_s")
        dur_str = f"{dur:.1f}s" if dur is not None else "?"
        sim = meta.get("similarity_at_admission")
        sim_str = f"{sim:.2f}" if sim is not None else "n/a"
        print(
            f"  [{idx}] sample_id={sid[:8]}..."
            f"  session={session}"
            f"  date={date_str}"
            f"  duration={dur_str}"
            f"  sim_at_admission={sim_str}"
        )
    print()
    return 0


# ---------------------------------------------------------------------------
# _cmd_prune
# ---------------------------------------------------------------------------


def _cmd_prune(argv: list[str]) -> int:
    """Implementation of ``scarecrow speakers prune <name>``.

    Without ``--sample``: removes all samples for the named speaker after
    confirmation (bypassed with ``--yes``).

    With ``--sample SAMPLE_ID``: removes only that specific sample.

    Args:
        argv: Arguments after ``prune``.

    Returns:
        Exit code (0 = success, 1 = not found / error, 2 = usage error).
    """
    import sys

    recordings_dir = _cfg.DEFAULT_RECORDINGS_DIR
    yes = False
    sample_id: str | None = None
    name: str | None = None

    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--yes":
            yes = True
        elif arg == "--sample":
            i += 1
            if i >= len(argv):
                print("--sample requires a sample ID argument", file=sys.stderr)
                return 2
            sample_id = argv[i]
        elif arg == "--recordings-dir":
            i += 1
            if i >= len(argv):
                print("--recordings-dir requires a path argument", file=sys.stderr)
                return 2
            recordings_dir = Path(argv[i]).expanduser().resolve()
        elif arg.startswith("-"):
            print(f"Unknown option: {arg!r}", file=sys.stderr)
            print(_USAGE, file=sys.stderr)
            return 2
        else:
            if name is None:
                name = arg
            else:
                print(f"Unexpected positional argument: {arg!r}", file=sys.stderr)
                return 2
        i += 1

    if name is None:
        print("usage: scarecrow speakers prune <name> [options]", file=sys.stderr)
        return 2

    library_path = SpeakerLibrary.default_path(recordings_dir)
    library = SpeakerLibrary.load(library_path)

    # Check speaker / sample existence using raw JSON (library is frozen).
    if not library_path.exists():
        print(f"  No samples for {name!r} in the library.")
        return 1

    try:
        data = json.loads(library_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"  Error reading library: {exc}", file=sys.stderr)
        return 1

    speakers_data: dict[str, list[dict]] = data.get("speakers", {})
    existing_samples = speakers_data.get(name, [])

    if not existing_samples:
        print(f"  No samples for {name!r} in the library.")
        return 1

    if sample_id is not None:
        # Per-sample eviction.
        sample_ids_present = {s["sample_id"] for s in existing_samples}
        if sample_id not in sample_ids_present:
            print(f"  Sample {sample_id} not found for {name!r}.")
            return 1

        if not yes:
            try:
                ans = (
                    input(f"  Remove sample {sample_id[:8]}... for {name!r}? [y/N]: ")
                    .strip()
                    .lower()
                )
            except EOFError:
                # No stdin (non-interactive / piped) → default-deny for a
                # destructive prune rather than raising.
                ans = "n"
            except KeyboardInterrupt:
                # Ctrl-C at the confirmation prompt → treat as decline.
                # Newline keeps the terminal output tidy since the shell
                # printed "^C" mid-line.
                print()
                ans = "n"
            if ans != "y":
                print("  Cancelled.")
                return 0

        evicted = library.commit(lambda fresh: fresh.evict(name, sample_id))
        if not evicted:
            print(f"  Sample {sample_id} not found for {name!r}.")
            return 1
        print(f"  Removed sample {sample_id[:8]}... for {name!r}.")
    else:
        # Prune all samples.
        n_samples = len(existing_samples)
        if not yes:
            try:
                ans = (
                    input(
                        f"  Remove all {n_samples} "
                        f"sample{'s' if n_samples != 1 else ''}"
                        f" for {name!r}? [y/N]: "
                    )
                    .strip()
                    .lower()
                )
            except EOFError:
                # No stdin (non-interactive / piped) → default-deny for a
                # destructive prune rather than raising.
                ans = "n"
            except KeyboardInterrupt:
                # Ctrl-C at the confirmation prompt → treat as decline.
                # Newline keeps the terminal output tidy since the shell
                # printed "^C" mid-line.
                print()
                ans = "n"
            if ans != "y":
                print("  Cancelled.")
                return 0

        removed = library.commit(lambda fresh: fresh.prune(name))
        print(f"  Removed {removed} sample{'s' if removed != 1 else ''} for {name!r}.")

    return 0


# ---------------------------------------------------------------------------
# _cmd_rebuild
# ---------------------------------------------------------------------------


def _cmd_rebuild(argv: list[str]) -> int:
    """Implementation of ``scarecrow speakers rebuild``.

    Regenerates the voice fingerprint library from on-disk labeled embeddings
    (``speakers_segments.json`` + embeddings sidecars, with flat
    ``speakers.json`` fallback per CR-2).  Used after a model-mismatch
    invalidation or as a defensive way to reproduce the library from scratch.

    Args:
        argv: Arguments after ``rebuild``.

    Returns:
        Exit code (0 = success, 2 = usage error).
    """
    import sys

    recordings_dir = _cfg.DEFAULT_RECORDINGS_DIR
    dry_run = False

    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg == "--dry-run":
            dry_run = True
        elif arg == "--recordings-dir":
            i += 1
            if i >= len(argv):
                print("--recordings-dir requires a path argument", file=sys.stderr)
                return 2
            recordings_dir = Path(argv[i]).expanduser().resolve()
        elif arg.startswith("-"):
            print(f"Unknown option: {arg!r}", file=sys.stderr)
            print(_USAGE, file=sys.stderr)
            return 2
        i += 1

    library_path = SpeakerLibrary.default_path(recordings_dir)

    # Rebuild does NOT reload-and-mutate an existing SpeakerLibrary (unlike
    # commit()) -- it scans provenance from scratch and fully overwrites the
    # library file. The lock must therefore span from before the provenance
    # scan through the final save, so a concurrent commit() cannot interleave
    # between the scan and the overwrite (which would otherwise silently
    # discard whatever it admitted). --dry-run never saves, so it doesn't
    # need to hold the lock across the scan at all.
    lock_cm = contextlib.nullcontext() if dry_run else _library_lock(library_path)

    with lock_cm:
        # Collect all labeled embeddings from on-disk sidecars.
        labeled, _n_scanned = collect_labeled_embeddings(recordings_dir)

        if not labeled:
            print("  No labeled sessions found; library not rebuilt.")
            return 0

        # Preserve existing thresholds when the old library can be read.
        existing = SpeakerLibrary.load(library_path, current_model=EMBEDDING_MODEL_ID)
        t_high, t_low = existing.thresholds

        # Build a brand-new empty library with the current model ID.
        new_library = SpeakerLibrary(
            path=library_path,
            embedding_model=EMBEDDING_MODEL_ID,
            t_high=t_high,
            t_low=t_low,
            speakers={},
            model_matches=True,
        )

        n_candidates = len(labeled)
        n_admitted = 0
        n_rejected = 0

        for session_name, channel, seg, name, embedding in labeled:
            # Locate the session directory under recordings_dir.
            session_dir = recordings_dir / session_name
            duration_s = _compute_cluster_duration(
                session_dir, channel, seg, name, labeled
            )

            date_str = session_name[:10] if len(session_name) >= 10 else session_name

            meta = SampleMeta(
                session=session_name,
                date=date_str,
                duration_s=duration_s,
                similarity_at_admission=None,
                embedding_model=EMBEDDING_MODEL_ID,
            )

            result = new_library.admit(name, embedding, meta)
            if result.ok:
                n_admitted += 1
            else:
                n_rejected += 1

        n_speakers = new_library.stats()["total_speakers"]

        if not dry_run:
            new_library.save()

    dry_tag = " (dry-run)" if dry_run else ""
    n_samp_word = "sample" if n_admitted == 1 else "samples"
    n_spk_word = "speaker" if n_speakers == 1 else "speakers"
    n_cand_word = "candidate" if n_candidates == 1 else "candidates"
    print(
        f"  Rebuilt library{dry_tag}: {n_speakers} {n_spk_word},"
        f" {n_admitted} {n_samp_word}"
        f" ({n_candidates} {n_cand_word},"
        f" {n_rejected} rejected by admit gates)."
    )

    return 0


def _compute_cluster_duration(
    session_dir: Path,
    channel: str,
    seg: int,
    name: str,
    labeled: list[tuple[str, str, int, str, Any]],
) -> float:
    """Compute the total speaking duration for a named cluster in a session segment.

    Reads the diarization sidecar for ``(session_dir, channel, seg)`` and sums
    ``(end - start)`` for all segments whose ``speaker`` label maps to *name*
    in the labeled dataset.  Falls back to the minimum admission gate duration
    (5.0 s) if the sidecar cannot be loaded.

    This is used exclusively by :func:`_cmd_rebuild` to populate
    :class:`~scarecrow.speaker_library.SampleMeta.duration_s` for rebuilt
    samples, where the original metadata is not available.

    Args:
        session_dir: Session directory.
        channel: Audio channel (e.g. ``"sys"`` or ``"mic"``).
        seg: Segment number (1-based).
        name: Speaker name — used to find which cluster label maps to this
            person via the labeled-embeddings list (we need the cluster label
            from the embeddings sidecar to look up rows in the diarization
            sidecar).
        labeled: Full list of ``(session_name, channel, seg, name, embedding)``
            tuples as returned by :func:`collect_labeled_embeddings` — used to
            identify the cluster label for *name* in this segment.

    Returns:
        Total speaking duration in seconds, or ``5.0`` if unresolvable.
    """
    # Find which cluster label corresponds to this (session, channel, seg, name).
    session_name = session_dir.name
    cluster_label: str | None = None

    # Load the embeddings sidecar to find the label index → cluster label mapping.
    emb_sidecar = _load_emb_sidecar(session_dir, channel, seg)
    if emb_sidecar is not None:
        labels_list = emb_sidecar.get("labels", [])
        embeddings_list = emb_sidecar.get("embeddings", [])
        # Find which index in labeled corresponds to (session_name, channel, seg, name)
        for tup_session, tup_ch, tup_seg, tup_name, tup_emb in labeled:
            if (
                tup_session == session_name
                and tup_ch == channel
                and tup_seg == seg
                and tup_name == name
            ):
                # Find the label whose embedding matches tup_emb
                for idx, emb_row in enumerate(embeddings_list):
                    if idx >= len(labels_list):
                        break
                    candidate = np.array(emb_row, dtype=np.float64)
                    if np.allclose(candidate, tup_emb, atol=1e-9):
                        cluster_label = labels_list[idx]
                        break
                if cluster_label is not None:
                    break

    if cluster_label is None:
        return 5.0  # Fallback: use the gate minimum

    diar_sidecar = _load_diar_sidecar(session_dir, channel, seg)
    if diar_sidecar is None:
        return 5.0

    total = sum(
        float(s.get("end", 0)) - float(s.get("start", 0))
        for s in diar_sidecar.get("segments", [])
        if s.get("speaker") == cluster_label
    )
    return max(total, 0.0) if total > 0 else 5.0
