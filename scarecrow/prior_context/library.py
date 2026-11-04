"""Bounded scans of the recordings library for prior context.

Commands can run near the socket reader thread (INV-3), so every scan has a
wall-clock deadline (the ``speaker_recall`` precedent) and reports whether it
finished. Candidates are earlier recordings only: within 90 days and the
newest 200, excluding the recording itself, live (``.active``), trashed or
moving, incomplete and already-decided recordings.
"""

from __future__ import annotations

import heapq
import json
import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

from .identity import recording_key
from .scoring import Match, Profile, rank, score
from .signature import Signature, signature_for

log = logging.getLogger(__name__)

POOL_DAYS = 90
POOL_MAX = 200
SCAN_DEADLINE = 3.0
MANUAL_LIMIT = 20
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
    diagnostics: dict[str, object] = field(default_factory=dict)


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
    return eligibility_reason(store, path) == "eligible"


def eligibility_reason(store, path: Path) -> str:
    """Explain why a candidate is excluded without weakening eligibility."""
    path = Path(path)
    if path.is_symlink() or not path.is_dir() or path.name.startswith("."):
        return "unavailable"
    if (path / ".active").exists():
        return "active"
    if (path / ".discarded").exists():
        return "discarded"
    if (path.parent / ".handoff" / f"{path.name}.json").exists():
        return "moving"
    if store is not None:
        try:
            store.validate_address(path.name)
        except Exception:  # trashed, quarantined or invalid
            return "unavailable"
    return "eligible" if _is_finished(path) else "incomplete"


def _start_time(path: Path) -> datetime | None:
    """Read the bounded first session event for chronological eligibility."""
    try:
        with (Path(path) / "transcript.jsonl").open("rb") as handle:
            raw = handle.readline(64 * 1024 + 1)
        if len(raw) > 64 * 1024:
            return None
        event = json.loads(raw)
        if not isinstance(event, dict) or event.get("type") != "session_start":
            return None
        value = str(event.get("timestamp") or "")
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return (
            parsed.replace(tzinfo=UTC)
            if parsed.tzinfo is None
            else parsed.astimezone(UTC)
        )
    except (OSError, ValueError):
        return None


def is_earlier(candidate: Path, current: Path) -> bool:
    """Require source-bound start timestamps; directory titles never decide."""
    candidate_time = _start_time(candidate)
    current_time = _start_time(current)
    return (
        candidate_time is not None
        and current_time is not None
        and candidate_time < current_time
    )


def pool(root: Path, current: Path) -> list[Path]:
    """Earlier recordings newest first, bounded by days and count."""
    result, _complete, _examined = _pool_scan(
        root, current, deadline=time.monotonic() + SCAN_DEADLINE, clock=time.monotonic
    )
    return result


def _pool_scan(
    root: Path,
    current: Path,
    *,
    deadline: float,
    clock: Callable[[], float],
) -> tuple[list[Path], bool, int]:
    """Scan timestamped candidates only until the shared deadline."""
    stamp = _timestamp(current.name)
    if stamp is None:
        return [], True, 0
    try:
        floor = (date.fromisoformat(stamp[:10]) - timedelta(days=POOL_DAYS)).isoformat()
    except ValueError:
        return [], True, 0
    newest: list[tuple[str, str]] = []
    complete = True
    examined = 0
    try:
        entries = os.scandir(root)
    except OSError:
        return [], False, 0
    with entries:
        for entry in entries:
            if clock() >= deadline:
                complete = False
                break
            name = entry.name
            if name.startswith(".") or name == current.name:
                continue
            examined += 1
            timestamp = _timestamp(name)
            if timestamp is None or not floor <= timestamp[:10] or timestamp >= stamp:
                continue
            if not entry.is_dir(follow_symlinks=False):
                continue
            row = (timestamp, name)
            if len(newest) < POOL_MAX:
                heapq.heappush(newest, row)
            elif row > newest[0]:
                heapq.heapreplace(newest, row)
    newest.sort(reverse=True)
    return [Path(root) / name for _, name in newest], complete, examined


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
    if deadline is None:
        deadline = clock() + SCAN_DEADLINE
    if (
        hint_address
        and len(hint_address) <= 255
        and "/" not in hint_address
        and "\\" not in hint_address
        and not hint_address.startswith(".")
    ):
        candidate = root / hint_address
        if (
            not candidate.is_symlink()
            and candidate.is_dir()
            and recording_key(candidate) == key
        ):
            return candidate
    try:
        entries = os.scandir(root)
    except OSError:
        return None
    with entries:
        for entry in entries:
            if clock() >= deadline:
                return None
            if entry.name.startswith(".") or not entry.is_dir(follow_symlinks=False):
                continue
            candidate = root / entry.name
            if recording_key(candidate) == key:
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
    deadline: float | None = None,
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
    deadline = deadline if deadline is not None else clock() + deadline_s
    own = recording_key(current)
    scored: list[tuple[str, Profile]] = []
    found: dict[str, tuple[Path, Signature]] = {}
    paths, complete, pool_examined = _pool_scan(
        Path(store.recordings_root), Path(current), deadline=deadline, clock=clock
    )
    exclusions = {
        name: 0
        for name in ("active", "discarded", "moving", "incomplete", "unavailable")
    }
    missing_identity = no_signature = 0
    low_score = 0
    best_rejected: Match | None = None
    examined = 0
    eligible_count = 0
    for path in paths:
        if clock() >= deadline:
            complete = False
            break
        examined += 1
        reason = eligibility_reason(store, path)
        if reason != "eligible":
            exclusions[reason] += 1
            continue
        eligible_count += 1
        key = recording_key(path)
        if key is None:
            missing_identity += 1
            continue
        if key == own or key in exclude or key in found:
            continue
        remaining = max(0.05, deadline - clock())
        signature = signature_for(store, path, lock_timeout=min(1.0, remaining))
        if signature is None or signature.recording_key != key:
            no_signature += 1
            continue
        found[key] = (path, signature)
        scored.append((key, signature.profile))
        candidate_match = score(query, signature.profile)
        if not candidate_match.suggested:
            low_score += 1
            if best_rejected is None or candidate_match.score > best_rejected.score:
                best_rejected = candidate_match
    if not complete:
        log.info("Prior-context scan hit its %.1fs deadline", deadline_s)
    ranked = rank(query, scored, exclude=exclude)[:limit]
    suggestions = tuple(
        Suggestion(key, found[key][0].name, match, found[key][1])
        for key, match in ranked
    )
    reason = (
        "pending"
        if not complete
        else "suggestions"
        if suggestions
        else "low_score"
        if low_score
        else "no_signature"
        if no_signature
        else "no_eligible_candidates"
    )
    return ScanResult(
        suggestions,
        complete,
        {
            "reason": reason,
            "examined": examined,
            "pool_examined": pool_examined,
            "eligible": eligible_count,
            "exclusions": exclusions,
            "missing_identity": missing_identity,
            "no_signature": no_signature,
            "low_score": low_score,
            "best_score": best_rejected.score if best_rejected else 0.0,
            "best_families": list(best_rejected.families) if best_rejected else [],
            "pool_days": POOL_DAYS,
            "pool_limit": POOL_MAX,
        },
    )


def browse(
    store,
    current: Path,
    *,
    exclude: frozenset[str] = frozenset(),
    limit: int = MANUAL_LIMIT,
    deadline_s: float = SCAN_DEADLINE,
    deadline: float | None = None,
    clock: Callable[[], float] = time.monotonic,
) -> ScanResult:
    """Return manually selectable earlier eligible recordings without score/age caps."""
    from .scoring import Profile
    from .signature import Signature
    from .title import recording_date, recording_title

    if not 1 <= limit <= MANUAL_LIMIT:
        raise ValueError("invalid_limit")
    root = Path(store.recordings_root)
    deadline = deadline if deadline is not None else clock() + deadline_s
    own = recording_key(current)
    skip = set(exclude)
    exclusions = {
        name: 0
        for name in ("active", "discarded", "moving", "incomplete", "unavailable")
    }
    candidates: list[tuple[datetime, Suggestion]] = []
    examined = 0
    eligible_count = 0
    complete = True
    try:
        entries = os.scandir(root)
    except OSError:
        return ScanResult(
            (),
            False,
            {"reason": "unavailable", "examined": 0, "exclusions": exclusions},
        )
    with entries:
        for entry in entries:
            if clock() >= deadline:
                complete = False
                break
            if entry.name.startswith(".") or not entry.is_dir(follow_symlinks=False):
                continue
            path = root / entry.name
            if path == Path(current):
                continue
            examined += 1
            reason = eligibility_reason(store, path)
            if reason != "eligible":
                exclusions[reason] += 1
                continue
            eligible_count += 1
            key = recording_key(path)
            if (
                key is None
                or key == own
                or key in skip
                or not is_earlier(path, current)
            ):
                continue
            title = recording_title(path)
            day = recording_date(path)
            signature = Signature(key, title, day, Profile())
            started = _start_time(path)
            if started is not None:
                candidates.append(
                    (started, Suggestion(key, path.name, Match(0.0, ()), signature))
                )
                candidates.sort(key=lambda row: row[0], reverse=True)
                del candidates[limit:]
    reason = (
        "pending"
        if not complete
        else "eligible_candidates"
        if candidates
        else "no_eligible_candidates"
    )
    return ScanResult(
        tuple(item for _, item in candidates),
        complete,
        {
            "reason": reason,
            "examined": examined,
            "eligible": eligible_count,
            "exclusions": exclusions,
        },
    )
