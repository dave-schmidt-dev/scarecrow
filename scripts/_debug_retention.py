"""Plan and apply debug retention for settled hidden recordings.

Removes only two categories: redundant audio copies (with their provenance
note) inside ``legacy_derivatives/legacy-*`` children, and the live transcript
display cache in the state directory. An audio copy is redundant only when a
byte-identical file of the same name sits at the recording root. Inspection is
pure; apply re-plans, unlinks exactly the planned regular files through pinned
no-follow directory descriptors, and ``rmdir``s emptied directories only.
"""

from __future__ import annotations

import contextlib
import filecmp
import os
import re
import stat
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath

from scarecrow.poststop_speaker_reconciliation import archive_recording_id
from scarecrow.recording_document import RecordingDocumentError
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.session.archive_spans import ArchiveSpanError, load_archive_spans
from scarecrow.session_layout import (
    LIVE_TRANSCRIPT_FORMAT,
    MOVING_DIR_NAME,
    NATIVE_PIPELINE,
    STATE_DIR_NAME,
)
from scarecrow.source_sample_clock import canonical_digest
from scarecrow.summary_review import load_summary_review, summary_review_path
from scarecrow.turn_audio_map import CAPTURE_SOURCES, build_turn_audio_map
from scripts._migrate_session_layout_steps import (
    DIRECTION,
    RefusedError,
    _check_preconditions,
)

CATEGORY_LEGACY_AUDIO = "legacy_audio"
CATEGORY_DISPLAY_CACHE = "display_cache"

_LEGACY_DIR_NAME = "legacy_derivatives"
_LEGACY_CHILD_PREFIX = "legacy-"
_LEGACY_PROVENANCE = "legacy-provenance.json"
_SECONDS_PER_DAY = 86_400
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_CAPTURE_AUDIO_NAME = re.compile(r"audio[a-z0-9_]*\.(?:wav|flac)$")
_FOLDER_STAMP = re.compile(r"^(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})")
_STAMP_FORMAT = "%Y-%m-%d_%H-%M-%S"


class RetentionApplyError(Exception):
    """Apply refused because the tree no longer matches the given plan."""


@dataclass(frozen=True)
class PlannedRemoval:
    """One regular file the apply step may unlink."""

    relative_path: str
    category: str
    size: int


@dataclass(frozen=True)
class KeptCandidate:
    """A candidate that exists but is not removable under the plan rules."""

    relative_path: str
    reason: str


@dataclass(frozen=True)
class RetentionPlan:
    """Pure inspection result for one recording."""

    refuse_reason: str | None = None
    removals: tuple[PlannedRemoval, ...] = ()
    kept: tuple[KeptCandidate, ...] = ()
    rmdir_paths: tuple[str, ...] = ()
    now: datetime | None = None
    days: int | None = None


@dataclass(frozen=True)
class RetentionResult:
    """What apply removed, and which empty-directory targets stayed."""

    removed: tuple[str, ...] = ()
    kept_directories: tuple[KeptCandidate, ...] = ()


def _lstat(path: Path) -> os.stat_result | None:
    try:
        return os.lstat(path)
    except OSError:
        return None


def _is_real_dir(path: Path) -> bool:
    st = _lstat(path)
    return st is not None and stat.S_ISDIR(st.st_mode)


def _is_symlink(path: Path) -> bool:
    st = _lstat(path)
    return st is not None and stat.S_ISLNK(st.st_mode)


def _is_regular(path: Path) -> bool:
    st = _lstat(path)
    return st is not None and stat.S_ISREG(st.st_mode)


def _cutoff(now: datetime, days: int) -> float:
    """Return the epoch cutoff: elapsed time, so a clock change cannot shorten it."""
    return now.timestamp() - days * _SECONDS_PER_DAY


def _rel(recording: Path, path: Path) -> str:
    return path.relative_to(recording).as_posix()


@contextlib.contextmanager
def _pinned_parent(root_fd: int, relative: str) -> Iterator[tuple[int, str]]:
    """Yield ``(parent directory descriptor, final name)`` for ``relative``.

    Every directory on the way is opened without following symlinks, so a
    directory swapped for a symlink after planning fails instead of redirecting
    the removal outside the recording.
    """
    parts = PurePosixPath(relative).parts
    if not parts or any(part in ("/", ".", "..") for part in parts):
        raise RetentionApplyError(f"path escapes recording ({relative})")
    fd = os.dup(root_fd)
    try:
        for part in parts[:-1]:
            deeper = os.open(part, _DIR_FLAGS, dir_fd=fd)
            os.close(fd)
            fd = deeper
        yield fd, parts[-1]
    finally:
        os.close(fd)


def _folder_stamp_reason(name: str, now: datetime, days: int) -> str | None:
    match = _FOLDER_STAMP.match(name)
    if match is None:
        return "folder name has no YYYY-MM-DD_HH-MM-SS stamp"
    try:
        stamp = datetime.strptime(match.group(1), _STAMP_FORMAT)
    except ValueError:
        return "folder name has no YYYY-MM-DD_HH-MM-SS stamp"
    if now.tzinfo is not None:
        stamp = stamp.replace(tzinfo=now.tzinfo)
    if stamp.timestamp() > _cutoff(now, days):
        return "folder name stamp is younger than retention days"
    return None


def _settled_hidden_reason(recording: Path) -> str | None:
    hidden = recording / STATE_DIR_NAME
    moving = recording / MOVING_DIR_NAME
    if _lstat(moving) is not None:
        return f"{MOVING_DIR_NAME} exists"
    if not _is_real_dir(hidden) or _is_symlink(hidden):
        return f"{STATE_DIR_NAME} is not a real directory"
    if _lstat(hidden / DIRECTION) is not None:
        return f"{DIRECTION} marker is present"
    return None


def _has_root_capture_audio(recording: Path) -> bool:
    try:
        names = os.listdir(recording)
    except OSError:
        return False
    for name in names:
        if not _CAPTURE_AUDIO_NAME.fullmatch(name):
            continue
        if _is_regular(recording / name):
            return True
    return False


def _pipeline_names_legacy(recording: Path) -> bool:
    path = NATIVE_PIPELINE.at(recording)
    if _lstat(path) is None:
        return False
    if not _is_regular(path):
        return True
    try:
        return _LEGACY_DIR_NAME.encode() in path.read_bytes()
    except OSError:
        return True


def _mtime_old_enough(path: Path, cutoff: float) -> bool:
    st = _lstat(path)
    return st is not None and st.st_mtime < cutoff


def _legacy_entry_reason(recording: Path, entry: Path, cutoff: float) -> str | None:
    """Return why a regular ``legacy-*`` entry must stay, or None when removable."""
    name = entry.name
    if name != _LEGACY_PROVENANCE and not _CAPTURE_AUDIO_NAME.fullmatch(name):
        return f"non-allowlisted entry ({name})"
    if not _mtime_old_enough(entry, cutoff):
        return "mtime younger than retention days"
    if name == _LEGACY_PROVENANCE:
        return None
    original = recording / name
    if not _is_regular(original):
        return f"no original at the recording root ({name})"
    filecmp.clear_cache()
    try:
        identical = filecmp.cmp(entry, original, shallow=False)
    except OSError:
        identical = False
    if not identical:
        return f"differs from the original at the recording root ({name})"
    return None


def _plan_display_cache(
    recording: Path, cutoff: float
) -> tuple[list[PlannedRemoval], list[KeptCandidate]]:
    path = LIVE_TRANSCRIPT_FORMAT.at(recording)
    rel = _rel(recording, path)
    if _lstat(path) is None:
        return [], []
    if _is_symlink(path) or not _is_regular(path):
        return [], [KeptCandidate(rel, "not a regular file")]
    if not _mtime_old_enough(path, cutoff):
        return [], [KeptCandidate(rel, "mtime younger than retention days")]
    st = _lstat(path)
    assert st is not None
    return [PlannedRemoval(rel, CATEGORY_DISPLAY_CACHE, st.st_size)], []


def _legacy_child_plan(
    recording: Path, child: Path, cutoff: float
) -> tuple[list[PlannedRemoval], list[KeptCandidate], list[str]]:
    """Return removals, kept reasons, and rmdir targets for one legacy-* child."""
    rel_child = _rel(recording, child)
    if _is_symlink(child) or not _is_real_dir(child):
        return [], [KeptCandidate(rel_child, "not a real directory")], []
    try:
        names = sorted(os.listdir(child))
    except OSError as exc:
        return [], [KeptCandidate(rel_child, f"cannot read ({exc.errno})")], []
    if not names:
        return [], [KeptCandidate(rel_child, "empty legacy child")], []
    removals: list[PlannedRemoval] = []
    for name in names:
        entry = child / name
        if _is_symlink(entry):
            return [], [KeptCandidate(rel_child, f"symlink entry ({name})")], []
        if not _is_regular(entry):
            return [], [KeptCandidate(rel_child, f"non-file entry ({name})")], []
        reason = _legacy_entry_reason(recording, entry, cutoff)
        if reason is not None:
            return [], [KeptCandidate(rel_child, reason)], []
        st = _lstat(entry)
        assert st is not None
        removals.append(
            PlannedRemoval(_rel(recording, entry), CATEGORY_LEGACY_AUDIO, st.st_size)
        )
    return removals, [], [rel_child]


def _plan_legacy(
    recording: Path, cutoff: float
) -> tuple[list[PlannedRemoval], list[KeptCandidate], list[str]]:
    parent = recording / _LEGACY_DIR_NAME
    rel_parent = _LEGACY_DIR_NAME
    if _lstat(parent) is None:
        return [], [], []
    if _is_symlink(parent):
        return [], [KeptCandidate(rel_parent, "legacy_derivatives is a symlink")], []
    if not _is_real_dir(parent):
        return (
            [],
            [KeptCandidate(rel_parent, "legacy_derivatives is not a directory")],
            [],
        )
    if not _has_root_capture_audio(recording):
        return [], [KeptCandidate(rel_parent, "no root capture audio")], []
    if _pipeline_names_legacy(recording):
        return (
            [],
            [
                KeptCandidate(
                    rel_parent, "native pipeline references legacy_derivatives"
                )
            ],
            [],
        )
    try:
        children = sorted(os.listdir(parent))
    except OSError as exc:
        return [], [KeptCandidate(rel_parent, f"cannot read ({exc.errno})")], []
    removals: list[PlannedRemoval] = []
    kept: list[KeptCandidate] = []
    rmdirs: list[str] = []
    for name in children:
        if not name.startswith(_LEGACY_CHILD_PREFIX):
            kept.append(KeptCandidate(f"{rel_parent}/{name}", "not a legacy-* child"))
            continue
        child_removals, child_kept, child_rmdirs = _legacy_child_plan(
            recording, parent / name, cutoff
        )
        removals.extend(child_removals)
        kept.extend(child_kept)
        rmdirs.extend(child_rmdirs)
    if rmdirs:
        rmdirs.append(rel_parent)
    return removals, kept, rmdirs


def plan_retention(recording: Path, *, now: datetime, days: int) -> RetentionPlan:
    """Return the retention plan for ``recording`` without changing anything.

    Args:
        recording: The recording directory to inspect.
        now: Wall clock used for age comparisons.
        days: Minimum age in days; values below 1 refuse.

    Returns:
        A plan with either ``refuse_reason`` set (nothing planned) or the
        planned removals, kept candidates, and empty-directory targets.
    """
    recording = Path(recording)
    if days < 1:
        return RetentionPlan(
            refuse_reason="days must be at least 1", now=now, days=days
        )
    if _is_symlink(recording) or not _is_real_dir(recording):
        return RetentionPlan(refuse_reason="not a real directory", now=now, days=days)
    settled = _settled_hidden_reason(recording)
    if settled is not None:
        return RetentionPlan(refuse_reason=settled, now=now, days=days)
    stamp_reason = _folder_stamp_reason(recording.name, now, days)
    if stamp_reason is not None:
        return RetentionPlan(refuse_reason=stamp_reason, now=now, days=days)
    try:
        _check_preconditions(recording, recording / STATE_DIR_NAME, False)
    except RefusedError as exc:
        return RetentionPlan(refuse_reason=str(exc), now=now, days=days)
    if _lstat(summary_review_path(recording)) is not None:
        review = load_summary_review(recording)
        if not isinstance(review, dict):
            return RetentionPlan(
                refuse_reason="summary_review is unreadable", now=now, days=days
            )
        if review.get("status") == "editing":
            return RetentionPlan(
                refuse_reason="summary_review status is editing", now=now, days=days
            )
    cutoff = _cutoff(now, days)
    removals, kept, rmdirs = [], [], []
    legacy_removals, legacy_kept, legacy_rmdirs = _plan_legacy(recording, cutoff)
    removals.extend(legacy_removals)
    kept.extend(legacy_kept)
    rmdirs.extend(legacy_rmdirs)
    cache_removals, cache_kept = _plan_display_cache(recording, cutoff)
    removals.extend(cache_removals)
    kept.extend(cache_kept)
    seen: set[str] = set()
    rmdir_paths: list[str] = []
    for item in rmdirs:
        if item not in seen:
            seen.add(item)
            rmdir_paths.append(item)
    return RetentionPlan(
        removals=tuple(sorted(removals, key=lambda item: item.relative_path)),
        kept=tuple(sorted(kept, key=lambda item: item.relative_path)),
        rmdir_paths=tuple(rmdir_paths),
        now=now,
        days=days,
    )


def _plans_match(left: RetentionPlan, right: RetentionPlan) -> bool:
    return (
        left.refuse_reason == right.refuse_reason
        and left.removals == right.removals
        and left.kept == right.kept
        and left.rmdir_paths == right.rmdir_paths
    )


def apply_retention(recording: Path, plan: RetentionPlan) -> RetentionResult:
    """Re-plan, require an identical plan, then unlink and rmdir as planned.

    Args:
        recording: The recording directory.
        plan: The plan previously returned by :func:`plan_retention` (must
            carry the ``now`` and ``days`` used to build it).

    Returns:
        Removed relative paths and any directory targets that stayed because
        they were not empty.

    Raises:
        RetentionApplyError: When the fresh plan differs, or a path escapes
            the recording, or a planned path is not a regular file. A failure
            part-way leaves the files already removed gone; the next run
            plans whatever is left.
    """
    recording = Path(recording)
    if plan.now is None or plan.days is None:
        raise RetentionApplyError("plan is missing now/days")
    fresh = plan_retention(recording, now=plan.now, days=plan.days)
    if not _plans_match(fresh, plan):
        raise RetentionApplyError("tree changed after planning")
    if plan.refuse_reason is not None or not plan.removals:
        return RetentionResult()
    removed: list[str] = []
    kept_dirs: list[KeptCandidate] = []
    try:
        root_fd = os.open(recording, _DIR_FLAGS)
    except OSError as exc:
        raise RetentionApplyError(f"cannot open recording ({exc.strerror})") from exc
    try:
        for item in plan.removals:
            rel = item.relative_path
            try:
                with _pinned_parent(root_fd, rel) as (parent_fd, name):
                    found = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
                    if not stat.S_ISREG(found.st_mode):
                        raise RetentionApplyError(f"not a regular file ({rel})")
                    os.unlink(name, dir_fd=parent_fd)
                    os.fsync(parent_fd)
            except OSError as exc:
                raise RetentionApplyError(
                    f"cannot remove ({rel}): {exc.strerror}"
                ) from exc
            removed.append(rel)
        for rel in plan.rmdir_paths:
            try:
                with _pinned_parent(root_fd, rel) as (parent_fd, name):
                    os.rmdir(name, dir_fd=parent_fd)
                    os.fsync(parent_fd)
            except OSError:
                kept_dirs.append(KeptCandidate(rel, "directory not removed"))
        os.fsync(root_fd)
    finally:
        os.close(root_fd)
    return RetentionResult(removed=tuple(removed), kept_directories=tuple(kept_dirs))


def tree_manifest(recording: Path) -> dict[str, tuple[str, int, int]]:
    """Return relative path to ``(type, size, mtime_ns)`` for every entry.

    Args:
        recording: The recording directory to walk with ``lstat``.

    Returns:
        A dict keyed by POSIX-relative paths. Types are ``file``, ``dir``,
        ``symlink``, or ``other``. Names and numbers only.

    Raises:
        OSError: When a directory cannot be listed or an entry vanishes during
            the walk, so an incomplete manifest never compares equal.
    """
    recording = Path(recording)
    result: dict[str, tuple[str, int, int]] = {}

    def walk(directory: Path) -> None:
        for name in sorted(os.listdir(directory)):
            path = directory / name
            rel = _rel(recording, path)
            st = os.lstat(path)
            if stat.S_ISLNK(st.st_mode):
                kind = "symlink"
            elif stat.S_ISDIR(st.st_mode):
                kind = "dir"
            elif stat.S_ISREG(st.st_mode):
                kind = "file"
            else:
                kind = "other"
            result[rel] = (kind, st.st_size, st.st_mtime_ns)
            if kind == "dir":
                walk(path)

    walk(recording)
    return result


def reader_snapshot(recording: Path) -> dict:
    """Return counts and ids a concurrent writer would change.

    Args:
        recording: The recording directory.

    Returns:
        Registry digest or load-error text, turn-map exact/partial/unlocated
        counts per source, membership-proven entry count, and selected summary
        version id. Counts and ids only. The document counts are skipped for a
        recording with no Trash ledger entry, because loading its document
        would create one at the recordings root.
    """
    recording = Path(recording)
    snapshot: dict = {
        "turn_map": {
            source: {"exact": 0, "partial": 0, "unlocated": 0}
            for source in CAPTURE_SOURCES
        },
        "membership_proven_count": 0,
        "selected_summary_version_id": None,
    }
    try:
        rid = archive_recording_id(recording, recording.name)
        registry = load_archive_spans(recording, rid)
        snapshot["registry_digest"] = canonical_digest(registry)
    except (ArchiveSpanError, OSError, ValueError, TypeError, KeyError) as exc:
        snapshot["registry_digest"] = f"error: {exc}"
    audio_map = build_turn_audio_map(recording)
    if audio_map.available:
        summary = audio_map.summary()
        snapshot["turn_map"] = {
            source: {
                status: int(summary["sources"][source][status])
                for status in ("exact", "partial", "unlocated")
            }
            for source in CAPTURE_SOURCES
        }
    try:
        store = RecordingDocumentStore(recording.parent)
        if store.trash_fence.read(recording.name) is None:
            snapshot["membership_proven_count"] = "skipped: no ledger entry"
            return snapshot
        doc = store.load_document(recording.name, _resolve_summary=False)
        snapshot["membership_proven_count"] = sum(
            1 for entry in doc.entries if entry.membership_proven
        )
        selected = doc.summary_selection or {}
        snapshot["selected_summary_version_id"] = selected.get("version_id")
    except (RecordingDocumentError, OSError, ValueError, TypeError, KeyError) as exc:
        snapshot["membership_proven_count"] = f"error: {exc}"
        snapshot["selected_summary_version_id"] = None
    return snapshot
