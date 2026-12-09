"""Separate a pre-Start display Name from the session directory name."""

from __future__ import annotations

from scarecrow.recording_identity import CAPTURE_DIR_NAME_PATTERN

# A recording directory starts with its creation timestamp: the Mac Library
# hides any folder without it and rename keeps the first 19 characters.
# The strict creation rule is shared with recording_identity; reader validation
# remains deliberately more permissive.
SESSION_DIR_NAME = CAPTURE_DIR_NAME_PATTERN


def split_start_name(name: str | None) -> tuple[str | None, str | None]:
    """Return ``(title, directory_name)`` for a Start ``session_name``.

    A Name typed before Start is a display title, not a directory name. Only a
    timestamp-led directory name is used verbatim; anything else starts under
    the default timestamp and becomes a pending rename (``<timestamp>_<slug>``
    at Stop), the same way a Name saved during
    recording does. Using the raw title as the folder name put spaces into the
    recording ID, which the report index, enrichment and the Mac client reject.
    """
    if name is None or SESSION_DIR_NAME.fullmatch(name):
        return None, name
    return name.strip() or None, None


def with_pending_title(session, title: str | None):
    """Stage a pre-Start Name for the post-recording directory rename."""
    if title is not None:
        session.set_pending_name(title)
    return session
