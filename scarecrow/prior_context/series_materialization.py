"""Materialize frozen series links and repair rename hints on the archive lane."""

from __future__ import annotations

import time
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

from . import series
from .identity import recording_key
from .series_registry import SeriesStoreError


def materialize_verified(
    session_dir: Path, members: tuple[series.StagedMember, ...]
) -> int:
    """Write verified staged members as ordinary confirmed link rows at Start."""
    from .library import is_available, is_earlier
    from .store import (
        CONFIRMED,
        DENIED,
        REMOVED,
        Link,
        read_links,
        record_automatic_confirmation,
    )

    session_dir = Path(session_dir)
    decisions = read_links(session_dir)
    written = 0
    for staged in members:
        member = staged.member
        existing = decisions.get(member.key)
        if existing is not None and existing.state in {DENIED, REMOVED}:
            continue
        if not staged.verified:
            continue
        candidate = session_dir.parent / member.address
        if (
            not is_available(None, candidate)
            or recording_key(candidate) != member.key
            or not is_earlier(candidate, session_dir)
        ):
            continue
        if (
            existing is not None
            and existing.state == CONFIRMED
            and existing.address == candidate.name
            and existing.title == staged.title
            and existing.date == member.date
        ):
            continue
        wrote = record_automatic_confirmation(
            session_dir,
            Link(
                target_key=member.key,
                state=CONFIRMED,
                address=candidate.name,
                title=staged.title,
                date=member.date[:10],
                decided_at=datetime.now(UTC)
                .isoformat(timespec="seconds")
                .replace("+00:00", "Z"),
            ),
        )
        if wrote:
            decisions = read_links(session_dir)
            written += 1
    return written


def resolve_frozen_members(
    store,
    session_dir: Path,
    settings: Mapping[str, object],
    *,
    deadline_s: float = series.STAGE_DEADLINE_SECONDS,
    clock=time.monotonic,
) -> dict[str, object]:
    """Resolve staged rename hints on the archive worker and repair link rows."""
    from .library import is_available, is_earlier
    from .signature import signature_for
    from .store import (
        CONFIRMED,
        DENIED,
        REMOVED,
        Link,
        read_links,
        record_automatic_confirmation,
    )
    from .title import recording_date, recording_title

    session_dir = Path(session_dir)
    frozen = series.validate_start_settings(dict(settings))
    if frozen is None:
        raise SeriesStoreError("invalid_start_settings")
    staged = tuple(series.parse_staged_member(value) for value in frozen["members"])
    if any(value is None for value in staged):
        raise SeriesStoreError("invalid_start_settings")
    staged = tuple(value for value in staged if value is not None)
    members = tuple(item.member for item in staged)
    deadline = clock() + deadline_s
    decisions = read_links(session_dir)
    # A user denial/removal is authoritative. Do not let an irrelevant missing
    # member consume the scan budget or mark the frozen selection incomplete.
    pending_members = tuple(
        member
        for member in members
        if (
            decisions.get(member.key) is None
            or decisions.get(member.key).state not in {DENIED, REMOVED}
        )
    )
    paths, resolved_all = series._resolve_member_paths(
        Path(store.recordings_root), pending_members, deadline, clock
    )
    linked = unavailable = pending = 0
    complete = resolved_all
    for item in staged:
        member = item.member
        existing = decisions.get(member.key)
        if existing is not None and existing.state in {DENIED, REMOVED}:
            continue
        path = paths.get(member.key)
        if path is None:
            if not resolved_all:
                pending += 1
                complete = False
            else:
                unavailable += 1
            continue
        if not is_available(store, path) or not is_earlier(path, session_dir):
            unavailable += 1
            continue
        if clock() >= deadline:
            pending += 1
            complete = False
            continue
        signature = signature_for(
            store, path, lock_timeout=min(0.5, max(0.05, deadline - clock()))
        )
        if signature is None or signature.recording_key != member.key:
            pending += 1
            complete = False
            continue
        title = signature.title or recording_title(path)
        day = signature.date or recording_date(path)
        if (
            existing is not None
            and existing.state == CONFIRMED
            and existing.address == path.name
            and existing.title == title
            and existing.date == day
        ):
            continue
        wrote = record_automatic_confirmation(
            session_dir,
            Link(
                target_key=member.key,
                state=CONFIRMED,
                address=path.name,
                title=title,
                date=day,
                decided_at=datetime.now(UTC)
                .isoformat(timespec="seconds")
                .replace("+00:00", "Z"),
            ),
        )
        if wrote:
            decisions = read_links(session_dir)
            linked += 1
    return {
        "complete": complete,
        "linked": linked,
        "pending": pending,
        "unavailable": unavailable,
    }
