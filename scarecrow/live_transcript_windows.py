"""Pure bounded windows for display-only transcript punctuation."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Collection, Mapping, Sequence

MAX_WINDOW_BYTES = 4096
MAX_WINDOW_LINES = 16
MAX_WINDOW_TOKENS = 160


def window_at_capacity(window: Mapping) -> bool:
    """Whether no additional token or entry can fit into this window."""
    members = window["members"]
    return (
        len(members) >= MAX_WINDOW_LINES
        or sum(len(member["raw"].encode()) for member in members) >= MAX_WINDOW_BYTES
        or sum(len(member["raw"].split()) for member in members) >= MAX_WINDOW_TOKENS
    )


def valid_sealed_after(lines, speakers, parents, sealed_after: Mapping) -> dict:
    """Keep recent boundaries whose last member still matches canonical input."""
    unresolved = set(sealed_after)
    valid = set()
    for line in reversed(lines):
        if line.entry_id not in unresolved:
            continue
        signature = (
            parents.get(line.entry_id, line.entry_id),
            line.source,
            speakers.get(line.entry_id, f"ls:{line.source}"),
            line.text,
        )
        if sealed_after[line.entry_id] == signature:
            valid.add(line.entry_id)
        unresolved.remove(line.entry_id)
        if not unresolved:
            break
    return {
        entry_id: signature
        for entry_id, signature in sealed_after.items()
        if entry_id in valid
    }


def prune_sealed_after(
    lines, window_list, sealed_after: Mapping, horizon_size: int
) -> dict:
    """Retain recent quiet boundaries and one earlier capacity-phase anchor."""
    horizon = window_list[-horizon_size:]
    recent_members = {
        member["entry_id"] for window in horizon for member in window["members"]
    }
    positions = {line.entry_id: index for index, line in enumerate(lines)}
    first_recent = (
        min(positions[member["entry_id"]] for member in horizon[0]["members"])
        if horizon
        else 0
    )
    earlier = [
        entry_id
        for entry_id in sealed_after
        if positions.get(entry_id, first_recent) < first_recent
    ]
    anchor = max(earlier, key=positions.__getitem__) if earlier else None
    retained = recent_members | ({anchor} if anchor is not None else set())
    return {
        entry_id: signature
        for entry_id, signature in sealed_after.items()
        if entry_id in retained
    }


def windows(
    lines: Sequence,
    speakers: Mapping,
    parents: Mapping,
    *,
    sealed_after: Collection[str] = (),
) -> list[dict]:
    """Partition same-source/speaker runs without crossing stable boundaries."""
    sealed = set(sealed_after)
    result, current, used, tokens = [], [], 0, 0

    def finish():
        if current:
            members = [
                dict(
                    entry_id=line.entry_id,
                    parent_id=parents.get(line.entry_id, line.entry_id),
                    source=line.source,
                    speaker_id=speakers.get(line.entry_id, f"ls:{line.source}"),
                    raw=line.text,
                )
                for line in current
            ]
            fingerprint = hashlib.sha256(
                json.dumps(
                    members, ensure_ascii=False, sort_keys=True, separators=(",", ":")
                ).encode()
            ).hexdigest()
            result.append(dict(window_id=fingerprint, members=members))

    for line in lines:
        cost, count = len(line.text.encode()), len(line.text.split())
        sid = speakers.get(line.entry_id, f"ls:{line.source}")
        if current and (
            current[-1].entry_id in sealed
            or len(current) >= MAX_WINDOW_LINES
            or used + cost > MAX_WINDOW_BYTES
            or tokens + count > MAX_WINDOW_TOKENS
            or line.source != current[-1].source
            or sid != speakers.get(current[-1].entry_id, f"ls:{current[-1].source}")
        ):
            finish()
            current, used, tokens = [], 0, 0
        current.append(line)
        used += cost
        tokens += count
        if cost > MAX_WINDOW_BYTES or count > MAX_WINDOW_TOKENS:
            finish()
            current, used, tokens = [], 0, 0
    finish()
    return result
