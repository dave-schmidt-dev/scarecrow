"""Bounded scans of the recordings library for prior context.

Commands can run near the socket reader thread (INV-3), so every scan has a
wall-clock deadline (the ``speaker_recall`` precedent) and reports whether it
finished. Candidates are earlier recordings only: within 90 days and the
newest 200, excluding the recording itself, live (``.active``), trashed or
moving, incomplete and already-decided recordings.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path

from .identity import recording_key
from .scoring import Match, Profile, rank
from .signature import Signature, signature_for

log = logging.getLogger(__name__)

POOL_DAYS = 90
POOL_MAX = 200
SCAN_DEADLINE = 3.0
_TIMESTAMP_LEN = 19
_TAIL_BYTES = 4096


@dataclass(frozen=True)
class Suggestion:
    """One suggested earlier recording."""

    key: str
    address: str
    match: Match
    signature: Signature


@dataclass(frozen=True)
class ScanResult:
    """Suggestions plus whether the scan covered the whole pool."""

    suggestions: tuple[Suggestion, ...]
    complete: bool


def _timestamp(name: str) -> str | None:
    prefix = name[:_TIMESTAMP_LEN]
    if len(prefix) < _TIMESTAMP_LEN or prefix[4] != "-" or prefix[10] != "_":
        return None
    return prefix


def _is_finished(path: Path) -> bool:
    """A recording is complete once ``session_end`` is written (or imported)."""
    if (path / "phone_import.json").exists() or (path / "iphone_events.jsonl").exists():
        return True
    transcript = path / "transcript.jsonl"
    try:
        size = transcript.stat().st_size
        with transcript.open("rb") as handle:
            handle.seek(max(0, size - _TAIL_BYTES))
            tail = handle.read()
    except OSError:
        return False
    return b'"session_end"' in tail


def is_available(store, path: Path) -> bool:
    """Whether *path* may be read as an earlier recording right now.

    With ``store=None`` (live readers without a document store) the trash
    fence is not consulted; a trashed recording has left the library anyway.
    """
    if path.is_symlink() or not path.is_dir() or path.name.startswith("."):
        return False
    if (path / ".active").exists() or (path / ".discarded").exists():
        return False
    root = path.parent
    if (root / ".handoff" / f"{path.name}.json").exists():
        return False
    if store is not None:
        try:
            store.validate_address(path.name)
        except Exception:  # trashed, quarantined or invalid
            return False
    return _is_finished(path)


def pool(root: Path, current: Path) -> list[Path]:
    """Earlier recordings newest first, bounded by days and count."""
    stamp = _timestamp(current.name)
    if stamp is None:
        return []
    try:
        floor = (date.fromisoformat(stamp[:10]) - timedelta(days=POOL_DAYS)).isoformat()
    except ValueError:
        return []
    try:
        names = [
            p.name
            for p in Path(root).iterdir()
            if not p.name.startswith(".") and p.name != current.name
        ]
    except OSError:
        return []
    earlier = [
        name
        for name in names
        if (ts := _timestamp(name)) is not None and floor <= ts[:10] and ts < stamp
    ]
    earlier.sort(reverse=True)
    return [Path(root) / name for name in earlier[:POOL_MAX]]


def resolve(
    store,
    key: str,
    hint_address: str = "",
    *,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> Path | None:
    """Find the recording directory whose key is *key*.

    The hint (the directory name when the link was decided) is tried first
    and accepted only when its key matches; a rename falls back to a scan of
    the library, stopped at *deadline*. *store* may be the document store or
    the recordings root path.
    """
    root = Path(getattr(store, "recordings_root", store))
    if hint_address and "/" not in hint_address and not hint_address.startswith("."):
        candidate = root / hint_address
        if candidate.is_dir() and recording_key(candidate) == key:
            return candidate
    try:
        names = sorted(
            (p.name for p in root.iterdir() if not p.name.startswith(".")),
            reverse=True,
        )
    except OSError:
        return None
    for name in names:
        if deadline is not None and clock() >= deadline:
            return None
        candidate = root / name
        if candidate.is_dir() and recording_key(candidate) == key:
            return candidate
    return None


def suggest(
    store,
    current: Path,
    query: Profile,
    *,
    exclude: frozenset[str] = frozenset(),
    limit: int = 3,
    deadline_s: float = SCAN_DEADLINE,
    clock: Callable[[], float] = time.monotonic,
) -> ScanResult:
    """Score the candidate pool against *query* within a deadline.

    Args:
        store: The library's ``RecordingDocumentStore``.
        current: The recording asking for suggestions.
        query: Its profile.
        exclude: Keys already decided for this recording.
        limit: Maximum suggestions returned.
        deadline_s: Wall-clock budget for the whole scan.
        clock: Monotonic clock (tests inject one).

    Returns:
        The best suggestions and whether the whole pool was scanned.
    """
    deadline = clock() + deadline_s
    own = recording_key(current)
    scored: list[tuple[str, Profile]] = []
    found: dict[str, tuple[Path, Signature]] = {}
    complete = True
    for path in pool(Path(store.recordings_root), Path(current)):
        if clock() >= deadline:
            complete = False
            break
        if not is_available(store, path):
            continue
        key = recording_key(path)
        if key is None or key == own or key in exclude or key in found:
            continue
        remaining = max(0.05, deadline - clock())
        signature = signature_for(store, path, lock_timeout=min(1.0, remaining))
        if signature is None or signature.recording_key != key:
            continue
        found[key] = (path, signature)
        scored.append((key, signature.profile))
    if not complete:
        log.info("Prior-context scan hit its %.1fs deadline", deadline_s)
    ranked = rank(query, scored, exclude=exclude)[:limit]
    return ScanResult(
        tuple(
            Suggestion(key, found[key][0].name, match, found[key][1])
            for key, match in ranked
        ),
        complete,
    )
