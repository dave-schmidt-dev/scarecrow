"""Bounded durable index for opted-in recordings awaiting automatic reports."""

from __future__ import annotations

import fcntl
import json
import os
import re
import stat
from contextlib import contextmanager
from pathlib import Path

from scarecrow.atomic_io import atomic_write_text, fsync_directory
from scarecrow.recording_identity import automatic_report_intent_id
from scarecrow.session_layout import ARCHIVE_JOBS
from scarecrow.summarizer.requests import safe_id

INDEX_DIRECTORY_NAME = ".scarecrow-automatic-reports"
MAX_PENDING_AUTOMATIC_REPORTS = 2048
MAX_INDEX_ENTRY_BYTES = 8192
DEFAULT_INDEX_PAGE_SIZE = 64
_LOCK_NAME = ".index.lock"
_ENTRY_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,128}\.json\Z")
_TEMPLATE_PATTERN = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")
_DIGEST_PATTERN = re.compile(r"[0-9a-f]{64}\Z")


def pending_report_index_directory(recordings_root: Path | str) -> Path:
    """Return the global hidden directory that indexes pending reports."""
    return Path(recordings_root) / INDEX_DIRECTORY_NAME


def _directory_fd(recordings_root: Path | str, *, create: bool) -> int | None:
    root = Path(recordings_root)
    directory = pending_report_index_directory(root)
    if create:
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            directory.mkdir(mode=0o700)
            fsync_directory(root)
        except FileExistsError:
            pass
    elif not directory.exists():
        return None
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("automatic_report_index_directory_invalid")
    os.chmod(directory, 0o700, follow_symlinks=False)
    return os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)


@contextmanager
def _locked_index_fd(recordings_root: Path | str, *, create: bool, exclusive: bool):
    directory_fd = _directory_fd(recordings_root, create=create)
    if directory_fd is None:
        yield None
        return
    lock_fd = None
    try:
        lock_fd = os.open(
            _LOCK_NAME,
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory_fd,
        )
        if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
            raise ValueError("automatic_report_index_lock_invalid")
        fcntl.flock(lock_fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield directory_fd
    finally:
        if lock_fd is not None:
            os.close(lock_fd)
        os.close(directory_fd)


def _entry_name(recording_id: str) -> str:
    return safe_id(recording_id) + ".json"


def _read_entry(directory_fd: int, name: str) -> dict | None:
    if _ENTRY_PATTERN.fullmatch(name) is None:
        raise ValueError("automatic_report_index_entry_name")
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory_fd)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_INDEX_ENTRY_BYTES:
            raise ValueError("automatic_report_index_entry_invalid")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            raw = handle.read(MAX_INDEX_ENTRY_BYTES + 1)
    finally:
        os.close(fd)
    if len(raw) > MAX_INDEX_ENTRY_BYTES:
        raise ValueError("automatic_report_index_entry_invalid")
    value = json.loads(raw)
    if (
        not isinstance(value, dict)
        or value.get("schema_version") != 1
        or value.get("recording_id") != name[:-5]
        or not isinstance(value.get("template_id"), str)
        or _TEMPLATE_PATTERN.fullmatch(value["template_id"]) is None
    ):
        raise ValueError("automatic_report_index_entry_invalid")
    completed = value.get("speaker_publication_completed")
    if completed is not None and type(completed) is not bool:
        raise ValueError("automatic_report_index_entry_invalid")
    if completed is not None:
        revision = value.get("speaker_publication_revision")
        source_sha256 = value.get("speaker_publication_source_sha256")
        if (
            type(revision) is not int
            or revision < 0
            or not isinstance(source_sha256, str)
            or _DIGEST_PATTERN.fullmatch(source_sha256) is None
        ):
            raise ValueError("automatic_report_index_entry_invalid")
    return value


def _write_entry(directory_fd: int, value: dict) -> None:
    name = _entry_name(value["recording_id"])
    raw = json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n"
    if len(raw.encode("utf-8")) > MAX_INDEX_ENTRY_BYTES:
        raise ValueError("automatic_report_index_entry_capacity")
    atomic_write_text(name, raw, mode=0o600, dir_fd=directory_fd)


def register_pending_automatic_report(
    recordings_root: Path | str, recording_id: str, template_id: str
) -> dict:
    """Durably register one opt-in before capture Start returns."""
    recording_id = safe_id(recording_id)
    if (
        not isinstance(template_id, str)
        or _TEMPLATE_PATTERN.fullmatch(template_id) is None
    ):
        raise ValueError("invalid_automatic_report_template")
    with _locked_index_fd(recordings_root, create=True, exclusive=True) as fd:
        assert fd is not None
        name = _entry_name(recording_id)
        existing = _read_entry(fd, name)
        if existing is not None:
            if existing["template_id"] != template_id:
                raise ValueError("automatic_report_index_identity_changed")
            return existing
        entries = [entry for entry in os.listdir(fd) if _ENTRY_PATTERN.fullmatch(entry)]
        if len(entries) >= MAX_PENDING_AUTOMATIC_REPORTS:
            raise ValueError("automatic_report_pending_capacity")
        value = {
            "schema_version": 1,
            "recording_id": recording_id,
            "template_id": template_id,
            "speaker_publication_completed": None,
            "speaker_publication_revision": None,
            "speaker_publication_source_sha256": None,
        }
        _write_entry(fd, value)
        return value


def update_pending_automatic_report_publication(
    recordings_root: Path | str,
    recording_id: str,
    *,
    completed: bool,
    revision: int,
    source_sha256: str,
) -> bool:
    """Persist explicit speaker success or failure before report admission."""
    recording_id = safe_id(recording_id)
    if (
        type(completed) is not bool
        or type(revision) is not int
        or revision < 0
        or not isinstance(source_sha256, str)
        or _DIGEST_PATTERN.fullmatch(source_sha256) is None
    ):
        raise ValueError("invalid_automatic_report_publication_receipt")
    with _locked_index_fd(recordings_root, create=False, exclusive=True) as fd:
        if fd is None:
            return False
        name = _entry_name(recording_id)
        value = _read_entry(fd, name)
        if value is None:
            return False
        value.update(
            speaker_publication_completed=completed,
            speaker_publication_revision=revision,
            speaker_publication_source_sha256=source_sha256,
        )
        _write_entry(fd, value)
        return True


def read_pending_automatic_report(
    recordings_root: Path | str, recording_id: str
) -> dict | None:
    """Read one indexed pending report without searching the library."""
    recording_id = safe_id(recording_id)
    with _locked_index_fd(recordings_root, create=False, exclusive=False) as fd:
        if fd is None:
            return None
        return _read_entry(fd, _entry_name(recording_id))


def list_pending_automatic_report_page(
    recordings_root: Path | str,
    *,
    after: str | None = None,
    limit: int = DEFAULT_INDEX_PAGE_SIZE,
) -> tuple[list[str], str | None]:
    """Return one bounded page of indexed entry filenames and its cursor."""
    if type(limit) is not int or not 1 <= limit <= DEFAULT_INDEX_PAGE_SIZE:
        raise ValueError("automatic_report_index_page_bounds")
    if after is not None and _ENTRY_PATTERN.fullmatch(after) is None:
        raise ValueError("automatic_report_index_cursor_invalid")
    with _locked_index_fd(recordings_root, create=False, exclusive=False) as fd:
        if fd is None:
            return [], None
        names = sorted(
            name
            for name in os.listdir(fd)
            if _ENTRY_PATTERN.fullmatch(name) and (after is None or name > after)
        )
        if len(names) > MAX_PENDING_AUTOMATIC_REPORTS + 128:
            raise ValueError("automatic_report_index_capacity_invalid")
        page = names[:limit]
        next_cursor = page[-1] if len(names) > limit else None
        return page, next_cursor


def read_pending_automatic_report_entry(
    recordings_root: Path | str, entry_name: str
) -> dict | None:
    """Read one index entry named by the bounded page cursor."""
    if _ENTRY_PATTERN.fullmatch(entry_name) is None:
        raise ValueError("automatic_report_index_entry_name")
    with _locked_index_fd(recordings_root, create=False, exclusive=False) as fd:
        if fd is None:
            return None
        return _read_entry(fd, entry_name)


def remove_pending_automatic_report(
    recordings_root: Path | str, recording_id: str
) -> bool:
    """Remove a terminal or stale pending entry durably."""
    recording_id = safe_id(recording_id)
    with _locked_index_fd(recordings_root, create=False, exclusive=True) as fd:
        if fd is None:
            return False
        name = _entry_name(recording_id)
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("automatic_report_index_entry_invalid")
        os.unlink(name, dir_fd=fd)
        fsync_directory(dir_fd=fd)
        return True


def persist_automatic_report_start_index_failure(
    session_dir: Path | str,
    recording_id: str,
    template_id: str,
    *,
    error: str,
) -> None:
    """Make a failed optional index write visible without blocking capture."""
    recording_id = safe_id(recording_id)
    if (
        not isinstance(template_id, str)
        or _TEMPLATE_PATTERN.fullmatch(template_id) is None
        or not isinstance(error, str)
        or not error
        or len(error) > 128
    ):
        raise ValueError("automatic_report_start_failure_invalid")
    intent_id = automatic_report_intent_id(recording_id)
    directory = ARCHIVE_JOBS.at(Path(session_dir)) / intent_id
    if directory.is_symlink():
        raise ValueError("automatic_report_status_directory_invalid")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    lock_fd = None
    try:
        lock_fd = os.open(
            ".status.lock",
            os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory_fd,
        )
        if not stat.S_ISREG(os.fstat(lock_fd).st_mode):
            raise ValueError("automatic_report_status_lock_invalid")
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        value = {
            "schema_version": 1,
            "recording_id": recording_id,
            "intent_id": intent_id,
            "intent_digest": None,
            "kind": "report",
            "automatic": True,
            "state": "failed",
            "error": error,
            "speaker_publication_completed": None,
            "speaker_publication_revision": None,
            "speaker_publication_source_sha256": None,
        }
        atomic_write_text(
            "status.json",
            json.dumps(value, sort_keys=True, separators=(",", ":")) + "\n",
            mode=0o600,
            dir_fd=directory_fd,
        )
    finally:
        if lock_fd is not None:
            os.close(lock_fd)
        os.close(directory_fd)


def prepare_pending_automatic_report_rename(
    recordings_root: Path | str, old_recording_id: str, new_recording_id: str
) -> bool:
    """Create a target alias before moving an opted-in recording directory."""
    old_recording_id = safe_id(old_recording_id)
    new_recording_id = safe_id(new_recording_id)
    if old_recording_id == new_recording_id:
        return False
    with _locked_index_fd(recordings_root, create=False, exclusive=True) as fd:
        if fd is None:
            return False
        old = _read_entry(fd, _entry_name(old_recording_id))
        if old is None:
            return False
        new = _read_entry(fd, _entry_name(new_recording_id))
        if new is not None:
            if new != {**old, "recording_id": new_recording_id}:
                raise ValueError("automatic_report_index_identity_changed")
            return True
        alias = dict(old, recording_id=new_recording_id)
        _write_entry(fd, alias)
        return True
