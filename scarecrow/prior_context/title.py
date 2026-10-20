"""The single recording-title accessor used by prior context.

FEAT-AUTONAME seam: every prior-context reader gets a recording's title only
through :func:`recording_title`, so a future title source (an accepted
autoname title, a library display title) changes this one function. Python
never reads the Mac's Swift-only library metadata sidecar.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from pathlib import Path

from scarecrow.annotations import active_annotations

#: Bound for a transcript read made only to find the title.
MAX_TITLE_SCAN_BYTES = 8 * 1024 * 1024
_PREFIX = re.compile(r"^(\d{4}-\d{2}-\d{2})_\d{2}-\d{2}-\d{2}(?:_(.+?))?(?:-\d+)?$")


def read_events(session_dir: Path, max_bytes: int = MAX_TITLE_SCAN_BYTES) -> list:
    """Parse ``transcript.jsonl`` events, skipping malformed lines.

    Unknown event types and keys are kept as-is; readers ignore what they do
    not understand. Returns ``[]`` for an absent, symlinked or oversized file.
    """
    path = Path(session_dir) / "transcript.jsonl"
    try:
        if path.is_symlink() or path.stat().st_size > max_bytes:
            return []
        raw = path.read_bytes()
    except OSError:
        return []
    events = []
    for line in raw.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict):
            events.append(value)
    return events


def title_from_events(events: Iterable[Mapping], directory_name: str) -> str:
    """Return the title implied by transcript *events* and the directory name.

    Order: the last active Name annotation, else the latest
    ``session_renamed`` name, else the directory slug, else ``""``.
    """
    events = list(events)
    names = [
        str(note.get("text", "")).strip()
        for note in active_annotations(events)
        if str(note.get("tag", "")).upper() == "NAME"
    ]
    names = [name for name in names if name]
    if names:
        return names[-1]
    renamed = [
        str(event.get("name") or "").strip()
        for event in events
        if event.get("type") == "session_renamed"
    ]
    renamed = [name for name in renamed if name]
    if renamed:
        return renamed[-1]
    match = _PREFIX.match(directory_name)
    if match and match.group(2):
        return match.group(2).replace("-", " ").strip()
    return ""


def recording_title(
    session: Path | str, events: Iterable[Mapping] | None = None
) -> str:
    """Return the display title of the recording in *session*.

    Args:
        session: The recording directory.
        events: Already-parsed transcript events, to avoid a second read.

    Returns:
        The title, or ``""`` when the recording has none.
    """
    session = Path(session)
    return title_from_events(
        read_events(session) if events is None else events, session.name
    )


def recording_date(session: Path | str, events: Iterable[Mapping] | None = None) -> str:
    """Return the recording's ISO date from ``session_start``, else its name."""
    session = Path(session)
    for event in read_events(session) if events is None else events:
        if event.get("type") == "session_start":
            stamp = str(event.get("timestamp") or "")
            if re.match(r"\d{4}-\d{2}-\d{2}", stamp):
                return stamp[:10]
            break
    match = _PREFIX.match(session.name)
    return match.group(1) if match else ""
