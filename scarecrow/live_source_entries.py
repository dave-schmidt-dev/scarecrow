"""Cached source entries of a live recording's growing ``transcript.jsonl``.

Every speaker journal write validates against the current source entries. The
transcript grows between writes, so a cache keyed only by file identity missed
on every write and re-parsed the whole transcript: O(n) per detection and
O(n^2) per recording. A miss on a file that only grew now parses just the
appended lines, after checking byte-for-byte that the cached prefix is intact.
Anything else (a rewrite, a torn last line, annotation history, archive
memberships) takes the full parse, which stays the single source of truth.
"""

from __future__ import annotations

import json
import os
import stat
import threading
from collections import OrderedDict
from dataclasses import dataclass, replace
from pathlib import Path

# Events whose projection rewrites or removes earlier entries.
_HISTORY_TYPES = frozenset({"note", "annotation_update", "annotation_delete"})


@dataclass(frozen=True)
class _Parsed:
    """One parsed transcript: its bytes, line count and source entries."""

    identity: tuple[int, ...]
    data: bytes | None
    lines: int
    entries: tuple


_SOURCE_CACHE: OrderedDict[str, _Parsed] = OrderedDict()
_SOURCE_CACHE_LOCK = threading.RLock()


def _identity(value: os.stat_result) -> tuple[int, ...]:
    return (
        value.st_dev,
        value.st_ino,
        value.st_size,
        value.st_mtime_ns,
        value.st_ctime_ns,
    )


def _read(descriptor: int, size: int) -> bytes | None:
    """The first ``size`` bytes of an open file, or None past the document cap."""
    from .recording_document import MAX_DOCUMENT_BYTES

    if size > MAX_DOCUMENT_BYTES:
        return None
    chunks, offset = [], 0
    while offset < size:
        chunk = os.pread(descriptor, size - offset, offset)
        if not chunk:
            return None
        chunks.append(chunk)
        offset += len(chunk)
    return b"".join(chunks)


def _has_archive_journal(session_dir: Path) -> bool:
    from scarecrow.session_layout import (
        ARCHIVE_TURN_SPANS,
        ARCHIVE_TURN_SPANS_INCOMPLETE,
    )

    return any(
        path.exists() or path.is_symlink()
        for path in (
            ARCHIVE_TURN_SPANS.at(session_dir),
            ARCHIVE_TURN_SPANS_INCOMPLETE.at(session_dir),
        )
    )


def _lines(data: bytes) -> int:
    return len(data.decode("utf-8").splitlines())


def _extend(cached: _Parsed, data: bytes, session_dir: Path) -> _Parsed | None:
    """Parse of ``data`` from the cached prefix plus the appended lines only.

    None means the append cannot be proven equal to a full parse here.
    """
    from .recording_document_io import parse_source_entries

    prefix = cached.data
    if (
        prefix is None
        or not prefix.endswith(b"\n")
        or len(data) <= len(prefix)
        or data[: len(prefix)] != prefix
        or _has_archive_journal(session_dir)
    ):
        return None
    tail = data[len(prefix) :]
    try:
        lines = tail.decode("utf-8").splitlines()
        for line in lines:
            if line.strip():
                event = json.loads(line)
                if not isinstance(event, dict) or event.get("type") in _HISTORY_TYPES:
                    return None
        _, parsed = parse_source_entries(tail)
    except Exception:
        return None  # the full parse reports the error exactly
    appended = []
    for entry in parsed:
        index = cached.lines + entry.line_index
        if entry.entry_id != f"line_{entry.line_index}":
            return None
        appended.append(replace(entry, entry_id=f"line_{index}", line_index=index))
    entries = cached.entries + tuple(appended)
    return _Parsed(cached.identity, data, cached.lines + len(lines), entries)


def current_source_entries(session_dir):
    """Reuse a regular source identity; retry only a concurrently changed read.

    Journal callers hold their transaction throughout validation and append.
    Two cached sessions bound retained parses; errors always evict the identity.
    """
    from .recording_document import DocumentValidationError
    from .recording_document_io import load_source_entries

    path = Path(session_dir) / "transcript.jsonl"
    key = str(path.absolute())

    with _SOURCE_CACHE_LOCK:
        # Out of the cache until this read succeeds, so any error evicts it.
        cached = _SOURCE_CACHE.pop(key, None)
        for attempt in range(3):
            directory = descriptor = None
            try:
                directory = os.open(
                    path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
                )
                descriptor = os.open(
                    path.name,
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=directory,
                )
                before = os.fstat(descriptor)
                if not stat.S_ISREG(before.st_mode):
                    raise DocumentValidationError("source must be a regular file")
                source_id = _identity(before)
                if cached is not None and cached.identity == source_id:
                    parsed = cached
                else:
                    data = _read(descriptor, before.st_size)
                    same_file = (
                        cached is not None and cached.identity[:2] == source_id[:2]
                    )
                    extended = (
                        _extend(cached, data, Path(session_dir))
                        if same_file and data is not None
                        else None
                    )
                    if extended is not None:
                        parsed = replace(extended, identity=source_id)
                    else:
                        entries = tuple(load_source_entries(Path(session_dir))[1])
                        lines = _lines(data) if data is not None else 0
                        parsed = _Parsed(source_id, data, lines, entries)
                after = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
                if (
                    not stat.S_ISREG(after.st_mode)
                    or _identity(after) != source_id
                    or _identity(os.fstat(descriptor)) != source_id
                ):
                    raise DocumentValidationError("artifact changed during read")
                _SOURCE_CACHE[key] = parsed
                while len(_SOURCE_CACHE) > 2:
                    _SOURCE_CACHE.popitem(last=False)
                return parsed.entries
            except DocumentValidationError as exc:
                if str(exc) != "artifact changed during read" or attempt == 2:
                    raise
            except OSError as exc:
                raise DocumentValidationError(
                    "source regular-file identity unavailable"
                ) from exc
            finally:
                if descriptor is not None:
                    os.close(descriptor)
                if directory is not None:
                    os.close(directory)
