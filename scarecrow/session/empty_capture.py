"""Recognise a dead capture that never recorded any audio.

A recorder killed right after it opened its session leaves a ``.active`` marker
and a transcript header but no audio at all, so there is nothing for Recover to
process. That shape may always move to Trash (recoverable). A dead
``local-capture`` session that still has audio may move too, but only through
:func:`is_dead_interrupted_capture`, which the Trash ledger consults solely when
native sends the explicit ``interrupted_unrecovered`` signal. Every other marker
keeps its INV-5 protection.
"""

from __future__ import annotations

from pathlib import Path

from scarecrow.session_layout import (
    NATIVE_DECISIONS,
    NATIVE_PIPELINE,
    NATIVE_PROCESSING_CONTROL,
)

from .active_marker import read_active_marker, session_is_live

# Evidence a recovery or post-processing run may still need.
_PROTECTED_NAMES = frozenset(
    {
        NATIVE_PIPELINE.name,  # layout-ok: name: root scan
        NATIVE_PROCESSING_CONTROL.name,  # layout-ok: name: root scan
        NATIVE_DECISIONS.name,  # layout-ok: name: root scan
        "phone_import.json",
        "iphone_events.jsonl",
    }
)
_AUDIO_SUFFIXES = (
    ".wav",
    ".flac",
    ".opus",
    ".m4a",
    ".mp3",
    ".incomplete",
    ".partial",
    ".tmp",
)


def _dead_local_capture(directory: Path) -> list[Path] | None:
    """Children of a readable, dead, phaseless ``local-capture`` session, else None.

    Symlinked sessions or markers, unreadable, live, phased or foreign-owner
    markers, symlinked children and protected evidence all return None.
    """
    marker_path = directory / ".active"
    if directory.is_symlink() or marker_path.is_symlink() or not marker_path.is_file():
        return None
    marker = read_active_marker(directory)
    if (
        marker is None
        or marker.get("owner") != "local-capture"
        or marker.get("phase") is not None
        or session_is_live(directory)
    ):
        return None
    try:
        children = list(directory.iterdir())
    except OSError:
        return None
    for child in children:
        if child.is_symlink() or child.name.lower() in _PROTECTED_NAMES:
            return None
    return children


def is_dead_empty_capture(session_dir: Path) -> bool:
    """True for a readable, dead ``local-capture`` marker with no audio or evidence.

    Unreadable, live, phased, foreign-owner, symlinked or audio-bearing sessions
    return False, so callers keep refusing them.
    """
    children = _dead_local_capture(Path(session_dir))
    if children is None:
        return False
    for child in children:
        bare = child.name.lower().lstrip(".")
        if bare.startswith(("audio", "aec_near")) or bare.endswith(_AUDIO_SUFFIXES):
            return False
    return True


def is_dead_interrupted_capture(session_dir: Path) -> bool:
    """True for a dead, phaseless ``local-capture`` session, with or without audio.

    The recording was interrupted and never recovered. Same refusals as
    :func:`is_dead_empty_capture` (live, phased, foreign-owner, unreadable or
    symlinked markers; pipeline, decision and import evidence) except that audio
    files, including never-closed ``.incomplete`` tracks, are allowed.
    """
    return _dead_local_capture(Path(session_dir)) is not None


def trash_may_waive_marker(session_dir: Path, interrupted_unrecovered: bool) -> bool:
    """Whether only a dead marker keeps this recording from moving to Trash.

    A dead capture with no audio always qualifies. A dead, phaseless capture
    with audio qualifies only on native's explicit ``interrupted_unrecovered``.
    """
    return is_dead_empty_capture(session_dir) or (
        interrupted_unrecovered and is_dead_interrupted_capture(session_dir)
    )
