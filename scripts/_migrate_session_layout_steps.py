"""Per-recording steps of the flat <-> hidden state layout migration.

``inspect_recording`` reads a recording and decides, without writing, what a
migration would do or why it must refuse. ``apply_inspection`` then performs
exactly that, one durable step at a time. Every move is ``rename_noreplace``
in the same directory tree; nothing is copied, overwritten or deleted beyond
the removals the migration contract names (the ``.direction`` marker, an
empty moving directory, an owned root summary copy and its ownership record).

On-disk states, in the order a conversion passes through them:

* ``.scarecrow.moving/`` holding ``.direction``: state lives there while it
  moves. Every layout lookup raises ``LayoutInTransitionError``. A rerun reads
  the marker and continues in that direction.
* ``.scarecrow/`` holding ``.direction`` ``hidden``: the conversion to hidden
  finished and only the marker removal was missed; the rerun removes it.
* ``.scarecrow/`` holding ``.direction`` ``flat``: a conversion to flat that
  has not started moving; the rerun continues.
* An empty ``.scarecrow.moving/`` without a marker: the run died right after
  creating it; the rerun removes it and starts over.
"""

from __future__ import annotations

import errno
import logging
import os
import re
import stat
from dataclasses import dataclass, field
from pathlib import Path

from scarecrow.atomic_io import atomic_write_text, fsync_directory, rename_noreplace
from scarecrow.recording_document import DocumentNotFoundError
from scarecrow.recording_root_summary import is_owned_copy, reconcile_root_summary
from scarecrow.session.audio_compaction import UNFINISHED_SUFFIXES
from scarecrow.session_layout import (
    ARCHIVE_TURN_SPANS_INCOMPLETE,
    AUDIO_COMPACTION_DIR,
    MOVING_DIR_NAME,
    NATIVE_DECISIONS,
    ROOT_SUMMARY,
    STATE_DIR_NAME,
    is_root_allowed,
)
from scarecrow.session_layout import is_state_name as is_state_entry

logger = logging.getLogger(__name__)

HIDDEN = "hidden"
FLAT = "flat"
DIRECTION = ".direction"
# Staging files a hard crash can leave inside the state directory: the atomic
# writes of ``.direction`` and the root summary ownership record
# (".<name>.<hex>.tmp") and the publisher's staged copy. Only Scarecrow makes
# these exact names there, and no runtime is running, so they are dead.
_OWN_TEMP = re.compile(
    r"\.(\.direction|root_summary\.json)\.[0-9a-f]{32}\.tmp"
    r"|\.summary\.md\.[0-9a-f]{32}\.staged"
)
_MAX_ENTRY_DEPTH = 16
_UNFINISHED_SUFFIXES = UNFINISHED_SUFFIXES
_PHONE_IMPORT_NAMES = ("phone_import.json", "iphone_events.jsonl")
_ROOT_SUMMARY_NAME = "summary.md"
_MAX_MARKER_BYTES = 32


class RefusedError(Exception):
    """The recording is refused before anything was changed."""


class StoppedError(Exception):
    """A conversion stopped part-way; the recording stays in transition."""


class PublishFailedError(Exception):
    """State moved, but the root summary copy failed; the marker stays."""


@dataclass
class Inspection:
    """What a migration would do to one recording (read-only result)."""

    direction: str
    action: str  # already | convert | resume | finish
    source: str  # flat | hidden | moving: where state lives now
    marker: str | None = None
    restart: bool = False
    entries: list[str] = field(default_factory=list)
    kept: list[str] = field(default_factory=list)

    def describe(self) -> str:
        """Return the dry-run sentence for this inspection."""
        target = self.direction
        if self.action == "already":
            tidy = "; would remove an empty moving directory" if self.restart else ""
            return f"already {target}{tidy}"
        if self.action == "finish":
            return f"would finish a completed conversion to {target}"
        resumed = self.action == "resume" or self.marker == FLAT
        verb = "resume interrupted conversion" if resumed else "convert"
        return f"would {verb} to {target} ({len(self.entries)} entries to move)"


def _names(directory: Path) -> list[str]:
    """List a directory's entry names; unreadable means refuse."""
    try:
        return sorted(os.listdir(directory))
    except OSError as exc:
        raise RefusedError(
            f"cannot read {directory.name} ({os.strerror(exc.errno or 0)})"
        ) from exc


def read_direction(directory: Path) -> str | None:
    """Return the marker in ``directory`` (``hidden``/``flat``) or ``None``."""
    path = directory / DIRECTION
    if not os.path.lexists(path):
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise RefusedError(
                    f"{DIRECTION} in {directory.name} is not a regular file"
                )
            raw = os.read(fd, _MAX_MARKER_BYTES + 1)
        finally:
            os.close(fd)
    except OSError as exc:
        raise RefusedError(f"cannot read {DIRECTION} in {directory.name}") from exc
    value = raw.decode("utf-8", "replace").strip()
    if len(raw) > _MAX_MARKER_BYTES or value not in (HIDDEN, FLAT):
        raise RefusedError(f"{DIRECTION} in {directory.name} is not hidden or flat")
    return value


def write_direction(directory: Path, direction: str) -> None:
    """Durably write (or atomically replace) the direction marker."""
    atomic_write_text(directory / DIRECTION, direction + "\n", mode=0o600)


def remove_direction(directory: Path) -> None:
    """Remove the direction marker and sync the directory."""
    os.unlink(directory / DIRECTION)
    fsync_directory(directory)


def _sweep_own_temps(directory: Path) -> None:
    """Remove dead staging files a crash left inside a state directory."""
    removed = False
    for name in os.listdir(directory):
        if _OWN_TEMP.fullmatch(name):
            os.unlink(directory / name)
            removed = True
    if removed:
        fsync_directory(directory)


def _pending_decision(directory: Path) -> bool:
    """Return True when the decision journal in ``directory`` may hold a request."""
    journal = directory / NATIVE_DECISIONS.name  # layout-ok: name: journal location
    if journal.is_symlink():
        return True
    if not journal.is_dir():
        return False
    try:
        return any(name.endswith(".json") for name in os.listdir(journal))
    except OSError:
        return True


def _check_preconditions(
    recording: Path, holder: Path | None, include_pending: bool = False
) -> None:
    """Raise ``RefusedError`` for any recording state that must not be moved.

    ``include_pending`` is the owner's explicit override for two durable,
    layout-resolved states that are safe to move while no runtime runs: a
    pending decision request and the incomplete turn-journal marker a crashed
    writer left. Both move unchanged; nothing else is relaxed.
    """
    places = [recording] if holder is None else [recording, holder]
    journal_marker = ARCHIVE_TURN_SPANS_INCOMPLETE.name  # layout-ok: name: probe
    if os.path.lexists(recording / ".active"):
        raise RefusedError("recording is active (.active exists)")
    for place in places:
        for name in _names(place):
            own = place != recording and _OWN_TEMP.fullmatch(name)
            if include_pending and name == journal_marker:
                continue
            if name.endswith(_UNFINISHED_SUFFIXES) and not own:
                raise RefusedError(f"unfinished file present ({name})")
    for place in places:
        if not include_pending and _pending_decision(place):
            raise RefusedError("native decision is pending")
    phone = recording.name.endswith("_phone") or any(
        os.path.lexists(recording / name) for name in _PHONE_IMPORT_NAMES
    )
    if phone:
        raise RefusedError("phone import recording")
    for place in places:
        if os.path.lexists(place / AUDIO_COMPACTION_DIR.name):  # layout-ok: name: probe
            raise RefusedError("audio compaction work directory exists")


def _locate(recording: Path, direction: str) -> tuple[str, str | None, bool]:
    """Return ``(source, marker, restart)`` after the transition-state rules."""
    hidden = recording / STATE_DIR_NAME
    moving = recording / MOVING_DIR_NAME
    in_moving, in_hidden = os.path.lexists(moving), os.path.lexists(hidden)
    if in_moving and in_hidden:
        raise RefusedError(f"both {STATE_DIR_NAME} and {MOVING_DIR_NAME} exist")
    if in_moving:
        if moving.is_symlink() or not moving.is_dir():
            raise RefusedError(f"{MOVING_DIR_NAME} is not a directory")
        marker = read_direction(moving)
        if marker is None:
            if [n for n in _names(moving) if not _OWN_TEMP.fullmatch(n)]:
                raise RefusedError(f"{MOVING_DIR_NAME} has entries but no {DIRECTION}")
            return "flat", None, True
        return "moving", marker, False
    if in_hidden:
        if hidden.is_symlink() or not hidden.is_dir():
            raise RefusedError(f"{STATE_DIR_NAME} is not a real directory")
        return "hidden", read_direction(hidden), False
    return "flat", None, False


def _decide(source: str, marker: str | None, direction: str) -> str:
    """Map the located state and the requested direction to an action."""
    if source == "moving" or (source == "hidden" and marker == FLAT):
        if marker != direction:
            raise RefusedError(
                f"interrupted conversion to {marker}; rerun --to {marker} to finish it"
            )
        return "resume" if source == "moving" else "convert"
    if direction == HIDDEN:
        if source == "flat":
            return "convert"
        return "finish" if marker == HIDDEN else "already"
    return "convert" if source == "hidden" else "already"


def inspect_recording(
    recording: Path, direction: str, root: Path, *, include_pending: bool = False
) -> Inspection:
    """Decide what to do for one recording without changing anything.

    Args:
        recording: The recording directory.
        direction: ``hidden`` or ``flat``.
        root: The recordings root the recording must be a direct child of.
        include_pending: Also accept a pending decision and an incomplete
            turn-journal marker (see ``_check_preconditions``).

    Raises:
        RefusedError: With the printed reason when the recording must be left alone.
    """
    if recording.name.startswith(".") or recording.name in ("", ".."):
        raise RefusedError("hidden or invalid recording directory name")
    if recording.is_symlink() or not recording.is_dir():
        raise RefusedError("not a direct non-symlink directory child of the root")
    if recording.parent.resolve() != root.resolve():
        raise RefusedError("not a direct non-symlink directory child of the root")
    source, marker, restart = _locate(recording, direction)
    action = _decide(source, marker, direction)
    holder = {
        "hidden": recording / STATE_DIR_NAME,
        "moving": recording / MOVING_DIR_NAME,
    }.get(source)
    if restart:
        holder = recording / MOVING_DIR_NAME
    if action != "already":
        _check_preconditions(recording, holder, include_pending)
    entries: list[str] = []
    if action in ("convert", "resume"):
        entries = _plan_entries(recording, direction, holder)
    kept = [
        n
        for n in _names(recording)
        if not is_state_entry(n) and not is_root_allowed(n) and n != MOVING_DIR_NAME
    ]
    return Inspection(direction, action, source, marker, restart, entries, kept)


def _require_plain(path: Path, label: str, depth: int = 0) -> None:
    """Refuse a state entry that is, or holds, a symlink or a special file.

    A relative symlink would point somewhere else after the move, and a
    reader that follows a moved link (or opens a FIFO) leaves the recording
    or blocks; only regular files and real directories are moved.
    """
    try:
        mode = os.lstat(path).st_mode
        children = sorted(os.listdir(path)) if stat.S_ISDIR(mode) else None
    except OSError as exc:
        raise RefusedError(
            f"cannot read {label} ({os.strerror(exc.errno or 0)})"
        ) from exc
    if children is None:
        if not stat.S_ISREG(mode):
            raise RefusedError(f"state entry is a symlink or special file ({label})")
        return
    if depth >= _MAX_ENTRY_DEPTH:
        raise RefusedError(f"state directory is nested too deeply ({label})")
    for name in children:
        _require_plain(path / name, f"{label}/{name}", depth + 1)


def _plan_entries(recording: Path, direction: str, holder: Path | None) -> list[str]:
    """List the entries to move; refuse a collision or a non-plain entry."""
    if direction == HIDDEN:
        source = recording
        names = [n for n in _names(recording) if is_state_entry(n)]
        moved = [] if holder is None else _names(holder)
        clash = [n for n in names if n in moved]
        for name in moved:  # a resumed run re-checks what already moved
            if name != DIRECTION and not _OWN_TEMP.fullmatch(name):
                _require_plain(holder / name, f"{holder.name}/{name}")
    else:
        assert holder is not None
        source = holder
        names = [
            n for n in _names(holder) if n != DIRECTION and not _OWN_TEMP.fullmatch(n)
        ]
        clash = [n for n in names if os.path.lexists(recording / n)]
    if clash:
        raise RefusedError(f"name collision, nothing moved ({clash[0]})")
    for name in names:
        _require_plain(source / name, name)
    return names


def _move(source: Path, target: Path) -> None:
    """Rename without replacing; a collision stops the conversion."""
    try:
        rename_noreplace(source, target)
    except OSError as exc:
        if exc.errno in (errno.EEXIST, errno.ENOTEMPTY):
            raise StoppedError(
                f"{target.name} already exists at the destination"
            ) from exc
        raise


def _to_hidden(recording: Path, insp: Inspection) -> None:
    """Move root state entries into the hidden directory (contract order).

    The root summary copy is published while the marker still stands, so a
    crash before the marker removal reruns as ``finish`` and publishes again
    (the publisher is a reconcile); no crash point skips the publish. A
    publish that fails keeps the marker for the same reason.
    """
    hidden = recording / STATE_DIR_NAME
    moving = recording / MOVING_DIR_NAME
    if insp.action != "finish":
        if insp.action == "convert":
            moving.mkdir(mode=0o700)
            os.chmod(moving, 0o700)
            fsync_directory(recording)
            write_direction(moving, HIDDEN)
        for name in insp.entries:
            _move(recording / name, moving / name)
        fsync_directory(moving)
        fsync_directory(recording)
        rename_noreplace(moving, hidden)
        fsync_directory(recording)
    try:
        reconcile_root_summary(recording)
    except DocumentNotFoundError:
        # No recording document (an old recording without transcript.jsonl):
        # there is no selected summary, so there is no copy to write.
        logger.info("%s has no recording document; nothing to publish", recording.name)
    except Exception as exc:
        raise PublishFailedError(type(exc).__name__) from exc
    remove_direction(hidden)


def _drop_owned_summary(recording: Path, moving: Path) -> None:
    """Remove an owned root summary copy and then its ownership record.

    Only a copy the record proves owned is removed; an unowned root summary,
    and any record that does not own the file in front of it, move or stay
    exactly as they are. The copy goes first so the record is never gone
    while the copy it vouches for remains; a crash between the two removals
    leaves a harmless orphan record that moves out with the other state.
    """
    summary = recording / _ROOT_SUMMARY_NAME
    record = moving / ROOT_SUMMARY.name  # layout-ok: name: ownership record
    if os.path.lexists(summary) and is_owned_copy(summary, record):
        os.unlink(summary)
        fsync_directory(recording)
        os.unlink(record)
        fsync_directory(moving)


def _to_flat(recording: Path, insp: Inspection) -> None:
    """Move hidden state entries back to the root (contract order)."""
    hidden = recording / STATE_DIR_NAME
    moving = recording / MOVING_DIR_NAME
    if insp.source == "hidden":
        if insp.marker != FLAT:
            write_direction(hidden, FLAT)
        rename_noreplace(hidden, moving)
        fsync_directory(recording)
    _drop_owned_summary(recording, moving)
    names = [n for n in _names(moving) if n != DIRECTION]
    clash = [n for n in names if os.path.lexists(recording / n)]
    if clash:
        raise StoppedError(
            f"name collision at the root ({clash[0]}); nothing more moved"
        )
    for name in names:
        _move(moving / name, recording / name)
    fsync_directory(moving)
    fsync_directory(recording)
    remove_direction(moving)
    os.rmdir(moving)
    fsync_directory(recording)


def apply_inspection(recording: Path, insp: Inspection) -> None:
    """Perform the conversion an inspection described.

    Raises:
        StoppedError: A collision stopped the move; the recording is in transition
            and a rerun reports the same collision until it is resolved.
        PublishFailedError: State is hidden and readable but the root summary
            copy could not be written; the marker stays and a rerun retries.
    """
    if insp.action == "already" and not insp.restart:
        return
    for place in (recording / STATE_DIR_NAME, recording / MOVING_DIR_NAME):
        if os.path.lexists(place):
            _sweep_own_temps(place)
    if insp.restart:
        os.rmdir(recording / MOVING_DIR_NAME)
        fsync_directory(recording)
    if insp.action == "already":
        return
    logger.info("%s: %s to %s", recording.name, insp.action, insp.direction)
    if insp.direction == HIDDEN:
        _to_hidden(recording, insp)
    else:
        _to_flat(recording, insp)
