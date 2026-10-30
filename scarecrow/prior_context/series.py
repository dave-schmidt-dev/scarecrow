"""Bounded staging and Start materialization for explicit recording series."""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .identity import recording_key
from .series_registry import (
    MAX_MEMBERS,
    Member,
    Registry,
    Series,
    SeriesStoreError,
    check_revision,
    current_for_write,
    parse_member,
    read_registry,
    registry_lock,
    valid_series_id,
    write_registry,
)

MAX_STAGE_MEMBERS = 3
MAX_STAGE_TITLE_CHARS = 200
MAX_START_SETTINGS_BYTES = 32 * 1024
STAGE_DEADLINE_SECONDS = 3.0


@dataclass(frozen=True)
class StagedMember:
    """A frozen member hint, marked verified only after archive checks."""

    member: Member
    title: str
    verified: bool

    def to_dict(self) -> dict[str, object]:
        return {**self.member.to_dict(), "title": self.title, "verified": self.verified}


@dataclass(frozen=True)
class Stage:
    """Bounded pre-Start result, including unresolved and ineligible counts."""

    members: tuple[StagedMember, ...]
    complete: bool
    pending: int
    ineligible: int
    registry_revision: int


def _date_value(value: str) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (
        parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed.astimezone(UTC)
    )


def _start_event(path: Path) -> dict | None:
    try:
        with (Path(path) / "transcript.jsonl").open("rb") as handle:
            raw = handle.readline(64 * 1024 + 1)
        if len(raw) > 64 * 1024:
            return None
        value = json.loads(raw)
    except (OSError, ValueError):
        return None
    return (
        value
        if isinstance(value, dict) and value.get("type") == "session_start"
        else None
    )


def _member_for(path: Path) -> Member | None:
    event = _start_event(path)
    key = recording_key(path)
    if event is None or key is None:
        return None
    stamp = str(event.get("timestamp") or "")
    if _date_value(stamp) is None:
        return None
    return Member(key, Path(path).name, stamp)


class StartTransaction:
    """Hold registry serialization while a selected recording starts."""

    def __init__(self, root: Path, selection: Mapping[str, object]):
        self.root = Path(root)
        self.selection = selection
        self._lock_context = None
        self.series: Series | None = None
        self.registry: Registry | None = None
        self.members: tuple[StagedMember, ...] = ()
        self.revision = -1

    def __enter__(self) -> StartTransaction:
        self._lock_context = registry_lock(self.root)
        self._lock_context.__enter__()
        try:
            current = current_for_write(self.root)
            self.registry = current
            self.revision = current.revision
            check_revision(current, self.selection.get("registry_revision"))
            series_id = self.selection.get("series_id")
            selected = current.get(series_id) if isinstance(series_id, str) else None
            if (
                selected is None
                or not selected.enabled
                or current.default_series_id != series_id
            ):
                raise SeriesStoreError("series_selection_stale")
            if len(selected.members) >= MAX_MEMBERS:
                raise SeriesStoreError("capacity")
            rows = self.selection.get("members")
            if not isinstance(rows, list) or len(rows) > MAX_STAGE_MEMBERS:
                raise SeriesStoreError("invalid_start_settings")
            by_key = {member.key: member for member in selected.members}
            staged = []
            seen = set()
            for row in rows:
                parsed = parse_staged_member(row)
                if (
                    parsed is None
                    or parsed.member.key in seen
                    or parsed.member.key not in by_key
                ):
                    raise SeriesStoreError("invalid_start_settings")
                seen.add(parsed.member.key)
                staged.append(parsed)
            self.series = selected
            self.members = tuple(staged)
            return self
        except Exception:
            self._lock_context.__exit__(None, None, None)
            self._lock_context = None
            raise

    def add_current(self, session_dir: Path) -> Registry:
        """Append the new session identity to the selected series while locked."""
        if self.series is None or self.registry is None:
            raise SeriesStoreError("invalid_start_settings")
        member = _member_for(session_dir)
        if member is None:
            raise SeriesStoreError("no_recording_identity")
        rows = []
        replaced = False
        for previous in self.series.members:
            if previous.key == member.key:
                rows.append(member)
                replaced = True
            else:
                rows.append(previous)
        if not replaced:
            if len(rows) >= MAX_MEMBERS:
                raise SeriesStoreError("capacity")
            rows.append(member)
        updated = Series(
            self.series.series_id, self.series.name, self.series.enabled, tuple(rows)
        )
        series_rows = tuple(
            updated if item.series_id == updated.series_id else item
            for item in self.registry.series
        )
        result = write_registry(
            self.root,
            Registry(
                "ok", self.revision + 1, self.registry.default_series_id, series_rows
            ),
        )
        self.revision = result.revision
        self.registry = result
        self.series = result.get(updated.series_id)
        return result

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._lock_context is not None:
            self._lock_context.__exit__(exc_type, exc, tb)
            self._lock_context = None


def parse_staged_member(raw: object) -> StagedMember | None:
    """Validate one exact, bounded start member record."""
    if not isinstance(raw, dict) or set(raw) != {
        "recording_key",
        "address_hint",
        "date_hint",
        "title",
        "verified",
    }:
        return None
    member = parse_member(
        {key: raw[key] for key in ("recording_key", "address_hint", "date_hint")}
    )
    title, verified = raw.get("title"), raw.get("verified")
    if (
        member is None
        or not isinstance(title, str)
        or len(title) > MAX_STAGE_TITLE_CHARS
        or type(verified) is not bool
        or (verified and not member.address)
    ):
        return None
    return StagedMember(member, title, verified)


def validate_start_settings(raw: object) -> dict[str, object] | None:
    """Validate the optional Start-series envelope without touching the library."""
    if raw is None:
        return None
    if not isinstance(raw, dict) or set(raw) != {
        "series_id",
        "registry_revision",
        "start_token",
        "members",
    }:
        raise SeriesStoreError("invalid_start_settings")
    if (
        not valid_series_id(raw.get("series_id"))
        or type(raw.get("registry_revision")) is not int
        or raw["registry_revision"] < 0
        or not isinstance(raw.get("start_token"), str)
        or not re.fullmatch(r"[0-9a-f]{32}", raw["start_token"])
        or not isinstance(raw.get("members"), list)
        or len(raw["members"]) > MAX_STAGE_MEMBERS
    ):
        raise SeriesStoreError("invalid_start_settings")
    parsed = []
    seen = set()
    for value in raw["members"]:
        member = parse_staged_member(value)
        if member is None or member.member.key in seen:
            raise SeriesStoreError("invalid_start_settings")
        seen.add(member.member.key)
        parsed.append(member.to_dict())
    settings = {
        "series_id": raw["series_id"],
        "registry_revision": raw["registry_revision"],
        "start_token": raw["start_token"],
        "members": parsed,
    }
    # Match the native byte ceiling conservatively: ensure_ascii=True counts
    # the largest JSON representation for every accepted Unicode scalar.
    encoded = json.dumps(
        settings, ensure_ascii=True, sort_keys=True, separators=(",", ":")
    ).replace("/", "\\/")
    if len(encoded) > MAX_START_SETTINGS_BYTES:
        raise SeriesStoreError("invalid_start_settings")
    return settings


def start_transaction(
    root: Path | str, settings: Mapping[str, object]
) -> StartTransaction:
    """Create a context manager for the expected-revision Start transaction."""
    return StartTransaction(Path(root), settings)


class _MemberPathResolver:
    """Resolve members lazily and share only the directory scan a rename needs."""

    def __init__(self, root: Path, members: tuple[Member, ...], deadline: float, clock):
        self.root = Path(root)
        self.wanted = {member.key for member in members}
        self.deadline = deadline
        self.clock = clock
        self.found: dict[str, Path] = {}
        self.entries = None
        self.scan_started = False
        self.scan_complete = False
        self.scan_failed = False

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        self.close()

    def close(self):
        if self.entries is not None:
            self.entries.close()
            self.entries = None

    def resolve(self, member: Member) -> tuple[Path | None, bool]:
        """Return a verified path and whether resolution finished in budget."""
        if member.key in self.found:
            return self.found[member.key], True
        if self.clock() >= self.deadline:
            return None, False
        hint = self.root / member.address
        if hint.is_dir() and recording_key(hint) == member.key:
            self.found[member.key] = hint
            return hint, True
        if self.clock() >= self.deadline:
            return None, False
        if self.scan_failed:
            return None, False
        if not self.scan_started:
            self.scan_started = True
            try:
                self.entries = os.scandir(self.root)
            except OSError:
                self.scan_failed = True
                return None, False
        if self.scan_complete or self.entries is None:
            return None, True
        while True:
            if self.clock() >= self.deadline:
                return None, False
            try:
                entry = next(self.entries)
            except StopIteration:
                self.scan_complete = True
                self.close()
                return None, True
            if entry.name.startswith(".") or not entry.is_dir(follow_symlinks=False):
                continue
            if self.clock() >= self.deadline:
                return None, False
            path = self.root / entry.name
            key = recording_key(path)
            if self.clock() >= self.deadline:
                return None, False
            if key in self.wanted:
                self.found[key] = path
                if key == member.key:
                    return path, True


def _resolve_member_paths(
    root: Path, members: tuple[Member, ...], deadline: float, clock
) -> tuple[dict[str, Path], bool]:
    """Resolve a requested sequence lazily with one bounded rename scan."""
    found: dict[str, Path] = {}
    with _MemberPathResolver(root, members, deadline, clock) as resolver:
        for member in members:
            path, complete = resolver.resolve(member)
            if path is not None:
                found[member.key] = path
            if not complete:
                return found, False
    return found, True


def stage(
    root: Path | str,
    series_id: str,
    expected_revision: int,
    *,
    store=None,
    limit: int = MAX_STAGE_MEMBERS,
    deadline_s: float = STAGE_DEADLINE_SECONDS,
    clock=time.monotonic,
    now: datetime | None = None,
) -> Stage:
    """Resolve explicit members beyond heuristic age/count limits, bounded."""
    from .library import is_available
    from .title import recording_title

    if not 1 <= limit <= MAX_STAGE_MEMBERS:
        raise SeriesStoreError("invalid_limit")
    root = Path(root)
    registry = read_registry(root)
    if registry.status in {"corrupt", "unknown_schema"}:
        raise SeriesStoreError(registry.status)
    if registry.revision != expected_revision:
        raise SeriesStoreError("revision_conflict")
    item = registry.get(series_id)
    if item is None or not item.enabled:
        raise SeriesStoreError("series_missing" if item is None else "series_disabled")
    deadline = clock() + deadline_s
    ordered = sorted(
        item.members,
        key=lambda member: (
            _date_value(member.date) or datetime.min.replace(tzinfo=UTC),
            member.address,
        ),
        reverse=True,
    )
    current = datetime.now(UTC) if now is None else now.astimezone(UTC)
    staged: list[StagedMember] = []
    pending = ineligible = 0
    complete = True

    def mark_pending(member: Member) -> None:
        nonlocal pending, complete
        staged.append(StagedMember(member, "", False))
        pending += 1
        complete = False

    with _MemberPathResolver(root, tuple(ordered), deadline, clock) as resolver:
        for index, member in enumerate(ordered):
            if len(staged) >= limit:
                break
            if clock() >= deadline:
                remaining = limit - len(staged)
                for unresolved in ordered[index : index + remaining]:
                    mark_pending(unresolved)
                break
            path, resolved = resolver.resolve(member)
            if not resolved:
                mark_pending(member)
                continue
            if path is None:
                ineligible += 1
                continue
            if clock() >= deadline:
                mark_pending(member)
                continue
            available = is_available(store, path)
            if clock() >= deadline:
                mark_pending(member)
                continue
            if not available:
                ineligible += 1
                continue
            actual = _member_for(path)
            if clock() >= deadline:
                mark_pending(member)
                continue
            stamp = _date_value(actual.date if actual else "")
            if (
                actual is None
                or actual.key != member.key
                or parse_member(actual.to_dict()) is None
                or stamp is None
                or stamp >= current
            ):
                ineligible += 1
                continue
            try:
                from .signature import signature_for

                signature = signature_for(
                    store, path, lock_timeout=min(0.25, max(0.05, deadline - clock()))
                )
            except Exception:
                signature = None
            if clock() >= deadline:
                mark_pending(Member(member.key, path.name, actual.date))
                continue
            if signature is None or signature.recording_key != member.key:
                mark_pending(Member(member.key, path.name, actual.date))
                continue
            title = (signature.title or recording_title(path))[:MAX_STAGE_TITLE_CHARS]
            staged.append(
                StagedMember(Member(member.key, path.name, actual.date), title, True)
            )
    if pending:
        complete = False
    return Stage(tuple(staged), complete, pending, ineligible, registry.revision)
