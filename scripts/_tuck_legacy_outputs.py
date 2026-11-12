"""Opt-in pass that tucks legacy root outputs into ``.scarecrow/legacy_outputs/``.

Called from ``migrate_session_layout.py`` when ``--tuck-legacy`` is set, after a
recording's normal layout outcome is fine (already hidden, or converted to
hidden in this run). Every move is ``rename_noreplace``; nothing is copied,
overwritten or deleted.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from scarecrow.atomic_io import fsync_directory, rename_noreplace
from scarecrow.session_layout import (
    LEGACY_OUTPUTS,
    MOVING_DIR_NAME,
    STATE_DIR_NAME,
    is_legacy_output_name,
)
from scripts._migrate_session_layout_steps import (
    DIRECTION,
    RefusedError,
    _check_preconditions,
    _require_plain,
)

logger = logging.getLogger("migrate_session_layout")


class TuckRefusedError(Exception):
    """The tuck pass refuses this recording; nothing was moved."""


def candidate_names(recording: Path) -> list[str]:
    """Return sorted root entry names that the tuck allowlist accepts.

    ``transcript.txt`` is a leftover only beside ``transcript.jsonl``; where it
    is the recording's sole transcript it stays visible at the root.
    """
    try:
        names = os.listdir(recording)
    except OSError as exc:
        raise TuckRefusedError(
            f"cannot read recording ({os.strerror(exc.errno or 0)})"
        ) from exc
    sole_transcript = "transcript.jsonl" not in names
    return sorted(
        name
        for name in names
        if is_legacy_output_name(name)
        and not (sole_transcript and name == "transcript.txt")
    )


def plan_tuck(
    recording: Path, *, require_settled: bool = True, include_pending: bool = False
) -> list[str]:
    """Return the names a tuck would move, without changing anything.

    A recording with no candidates is never refused: there is nothing to do.

    Args:
        recording: The recording directory.
        require_settled: When True (every apply, and a dry run of a settled
            hidden recording), refuse unless the layout is settled hidden.
            False previews a recording the conversion will settle first.
        include_pending: The conversion's override for a pending decision and
            an incomplete turn-journal marker; nothing else is relaxed.

    Raises:
        TuckRefusedError: With the printed reason when the tuck must not run.
    """
    recording = Path(recording)
    names = candidate_names(recording)
    if not names:
        return []
    hidden = recording / STATE_DIR_NAME
    moving = recording / MOVING_DIR_NAME
    is_hidden = hidden.is_dir() and not hidden.is_symlink()
    if require_settled:
        if os.path.lexists(moving):
            raise TuckRefusedError(f"{MOVING_DIR_NAME} exists")
        if not is_hidden:
            raise TuckRefusedError(f"{STATE_DIR_NAME} is not a real directory")
        if os.path.lexists(hidden / DIRECTION):
            raise TuckRefusedError(f"{DIRECTION} marker is present")
    if is_hidden:
        # An already-hidden recording skipped the conversion's checks, so the
        # same refusals (live, unfinished, pending, phone import, compaction
        # in progress) are applied here before anything moves.
        try:
            _check_preconditions(recording, hidden, include_pending)
        except RefusedError as exc:
            raise TuckRefusedError(str(exc)) from exc
    elif os.path.lexists(recording / ".active"):
        raise TuckRefusedError("recording is active (.active exists)")
    legacy_name = LEGACY_OUTPUTS.name  # layout-ok: name: tuck destination probe
    # A flat recording keeps the directory at its root until it is converted.
    dest = (hidden if is_hidden else recording) / legacy_name
    if os.path.lexists(dest):
        if dest.is_symlink() or not dest.is_dir():
            raise TuckRefusedError(f"{legacy_name} is not a real directory")
        try:
            existing = set(os.listdir(dest))
        except OSError as exc:
            raise TuckRefusedError(
                f"cannot read {legacy_name} ({os.strerror(exc.errno or 0)})"
            ) from exc
        for name in names:
            if name in existing:
                raise TuckRefusedError(f"name collision in {legacy_name} ({name})")
    for name in names:
        try:
            _require_plain(recording / name, name)
        except RefusedError as exc:
            raise TuckRefusedError(str(exc)) from exc
    return names


def apply_tuck(recording: Path, names: list[str]) -> None:
    """Move ``names`` from the recording root into ``legacy_outputs``.

    Creates the destination directory when needed. Each rename refuses to
    replace an existing target. Empty ``names`` is a no-op.
    """
    if not names:
        return
    recording = Path(recording)
    dest = LEGACY_OUTPUTS.at(recording)
    if not os.path.lexists(dest):
        dest.mkdir(mode=0o700)
        try:
            os.chmod(dest, 0o700)
        except OSError:
            logger.warning("could not restrict permissions on %s", dest)
        fsync_directory(recording / STATE_DIR_NAME)
    for name in names:
        rename_noreplace(recording / name, dest / name)
    fsync_directory(dest)
    fsync_directory(recording / STATE_DIR_NAME)
    fsync_directory(recording)
    logger.info("%s: tucked %s", recording.name, ", ".join(names))
