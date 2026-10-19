"""Cached reads of a live session's append-only speaker journal.

Every speaker write, snapshot and detection re-read and re-validated the whole
``speaker_ops.jsonl``: O(J) JSON parsing per append. A read now reuses the
parse of the bytes it has already seen and parses only the appended lines.
Reuse is decided on content, not file metadata: the cached bytes must be an
exact prefix of the new read and end in a newline, so the split point is a
line boundary for the text-mode reader. Anything else takes the full parse.

Reads share one parsed :class:`JournalOp` per line instead of copying every op
on every read; a ``JournalOp`` refuses in-place edits, so a caller cannot
change what later reads return. The shared objects are also how
``live_speaker_journal_view`` recognizes a journal that only grew.
"""

from __future__ import annotations

import io
import json
import threading
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

_MAX_CACHED_JOURNALS = 4


class JournalOp(dict):
    """One validated journal op as read: a dict that refuses in-place edits.

    Copy it (``dict(op)``, ``{**op}``) to change a value.
    """

    __slots__ = ()

    def _refuse(self, *_args, **_kwargs):
        raise TypeError("journal ops are shared and read-only; copy before editing")

    __setitem__ = __delitem__ = __ior__ = _refuse
    clear = pop = popitem = setdefault = update = _refuse

    def copy(self) -> dict[str, object]:
        return dict(self)

    def __copy__(self) -> dict[str, object]:
        return dict(self)

    def __deepcopy__(self, memo) -> dict[str, object]:
        import copy

        return copy.deepcopy(dict(self), memo)

    def __reduce__(self):
        return (dict, (dict(self),))


@dataclass(frozen=True)
class _Parsed:
    data: bytes
    ops: tuple[dict[str, object], ...]
    skipped: int


_CACHE: OrderedDict[str, _Parsed] = OrderedDict()
_LOCK = threading.Lock()


def _parse(
    data: bytes, validate: Callable[[Mapping[str, object]], dict[str, object]]
) -> tuple[list[dict[str, object]], int]:
    """Valid ops and the skipped-line count, read as text-mode lines."""
    ops, skipped = [], 0
    # The same reader as ``open(path, encoding="utf-8")``: universal newlines.
    for line in io.TextIOWrapper(io.BytesIO(data), encoding="utf-8"):
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
            if isinstance(raw, dict):
                ops.append(JournalOp(validate(raw)))
            else:
                skipped += 1
        except Exception:
            skipped += 1
    return ops, skipped


def _reuse(cached: _Parsed | None, data: bytes, validate) -> _Parsed | None:
    """The parse of ``data`` from the cached prefix, or None to parse it whole."""
    if cached is None:
        return None
    if data == cached.data:
        return cached
    prefix = cached.data
    if not prefix.endswith(b"\n") or not data.startswith(prefix):
        return None
    try:
        ops, skipped = _parse(data[len(prefix) :], validate)
    except Exception:
        return None  # the full parse raises exactly what a plain read would
    return _Parsed(data, cached.ops + tuple(ops), cached.skipped + skipped)


def read_journal(
    path: Path, validate: Callable[[Mapping[str, object]], dict[str, object]]
) -> tuple[list[dict[str, object]], int]:
    """All valid ops of ``path`` and the number of skipped lines.

    A missing or unreadable journal reads as empty. Each call returns a fresh
    list of the shared, read-only :class:`JournalOp` objects.
    """
    key = str(path.absolute())
    with _LOCK:
        cached = _CACHE.pop(key, None)  # back in only after a successful read
        if not path.exists():
            return [], 0
        try:
            data = path.read_bytes()
        except OSError:
            return [], 0
        parsed = _reuse(cached, data, validate)
        if parsed is None:
            ops, skipped = _parse(data, validate)
            parsed = _Parsed(data, tuple(ops), skipped)
        _CACHE[key] = parsed
        while len(_CACHE) > _MAX_CACHED_JOURNALS:
            _CACHE.popitem(last=False)
        return list(parsed.ops), parsed.skipped
