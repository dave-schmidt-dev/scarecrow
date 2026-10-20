"""Stable recording identity for prior-context links.

A recording directory is renamed by Name annotations and autoname, so the
directory name cannot key a link. ``transcript.jsonl`` line 1 is always the
``session_start`` event (timestamp plus the original ``session_dir``), is
written once, and is never edited, so its hash is stable across every rename
and is already available during capture.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

#: Link keys look like ``rk:<64 hex>``.
KEY_PATTERN = re.compile(r"rk:[0-9a-f]{64}")
KEY_PREFIX = "rk:"

#: A ``session_start`` line is tiny; anything larger is not one.
MAX_START_LINE_BYTES = 64 * 1024
#: Bound for the import fallback that hashes a whole transcript.
MAX_FALLBACK_BYTES = 256 * 1024 * 1024

TRANSCRIPT_FILENAME = "transcript.jsonl"


def is_recording_key(value: object) -> bool:
    """Return whether *value* is a well-formed recording key."""
    return isinstance(value, str) and KEY_PATTERN.fullmatch(value) is not None


def recording_key(session_dir: Path | str) -> str | None:
    """Return the stable ``rk:`` key of the recording in *session_dir*.

    The key is the SHA-256 of the raw bytes of the first ``session_start``
    line (without its line terminator), so no re-serialisation can change it.
    An import whose first line is not a ``session_start`` falls back to the
    SHA-256 of its whole ``transcript.jsonl`` (imports are written once). A
    live transcript without ``session_start`` has no stable identity, so it
    gets no key (and therefore no links).

    Args:
        session_dir: The recording directory (any current name).

    Returns:
        The key, or ``None`` when the transcript is absent, unreadable,
        symlinked or has no stable identity.
    """
    path = Path(session_dir) / TRANSCRIPT_FILENAME
    try:
        if path.is_symlink():
            return None
        with path.open("rb") as handle:
            first = handle.readline(MAX_START_LINE_BYTES + 1)
            if not first:
                return None
            raw = first.rstrip(b"\r\n")
            if len(first) <= MAX_START_LINE_BYTES and _is_session_start(raw):
                return KEY_PREFIX + hashlib.sha256(raw).hexdigest()
            if (Path(session_dir) / ".active").exists():
                return None
            handle.seek(0)
            digest = hashlib.sha256()
            total = 0
            while chunk := handle.read(1024 * 1024):
                total += len(chunk)
                if total > MAX_FALLBACK_BYTES:
                    return None
                digest.update(chunk)
            return KEY_PREFIX + digest.hexdigest()
    except OSError:
        return None


def _is_session_start(raw: bytes) -> bool:
    try:
        event = json.loads(raw)
    except ValueError:
        return False
    return isinstance(event, dict) and event.get("type") == "session_start"
