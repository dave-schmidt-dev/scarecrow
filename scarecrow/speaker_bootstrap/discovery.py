"""Session discovery and coherence checks for precompute eligibility."""

from __future__ import annotations

import json
import logging
from datetime import date
from pathlib import Path

from scarecrow.session_layout import state_glob
from scarecrow.speaker_library import (
    EMBEDDING_MODEL_ID,
)

log = logging.getLogger("scarecrow.speaker_bootstrap")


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
    diar_files = state_glob(
        session_dir,
        "diarization_*.json",  # layout-ok: text: state_glob pattern
    )
    if not diar_files:
        return False

    for diar_path in diar_files:
        # Derive the expected embeddings path from the diarization path name.
        # diarization_sys.json → embeddings_sys.json
        # diarization_mic_seg2.json → embeddings_mic_seg2.json
        stem = diar_path.stem  # e.g. "diarization_sys_seg2"
        emb_stem = stem.replace(
            "diarization_",  # layout-ok: text: family-prefix stem rewrite
            "embeddings_",  # layout-ok: text: family-prefix stem rewrite
            1,
        )
        emb_path = diar_path.with_name(f"{emb_stem}.json")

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
