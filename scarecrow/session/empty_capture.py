"""Recognise a dead capture that never recorded any audio.

A recorder killed right after it opened its session leaves a ``.active`` marker
and a transcript header but no audio at all, so there is nothing for Recover to
process. This is the one interrupted shape the library may move to Trash
(recoverable); every other marker keeps its INV-5 protection.
"""

from __future__ import annotations

from pathlib import Path

from .active_marker import read_active_marker, session_is_live

# Evidence a recovery or post-processing run may still need.
_PROTECTED_NAMES = frozenset(
    {
        ".native-pipeline.json",
        ".native-processing-control.json",
        ".native-decisions",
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


def is_dead_empty_capture(session_dir: Path) -> bool:
    """True for a readable, dead ``local-capture`` marker with no audio or evidence.

    Unreadable, live, phased, foreign-owner, symlinked or audio-bearing sessions
    return False, so callers keep refusing them.
    """
    directory = Path(session_dir)
    marker_path = directory / ".active"
    if directory.is_symlink() or marker_path.is_symlink() or not marker_path.is_file():
        return False
    marker = read_active_marker(directory)
    if (
        marker is None
        or marker.get("owner") != "local-capture"
        or marker.get("phase") is not None
        or session_is_live(directory)
    ):
        return False
    try:
        children = list(directory.iterdir())
    except OSError:
        return False
    for child in children:
        name = child.name.lower()
        bare = name.lstrip(".")
        if child.is_symlink() or name in _PROTECTED_NAMES:
            return False
        if bare.startswith(("audio", "aec_near")) or bare.endswith(_AUDIO_SUFFIXES):
            return False
    return True
