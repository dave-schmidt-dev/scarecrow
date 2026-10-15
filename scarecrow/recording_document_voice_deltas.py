"""Compact per-identity voice changes inside the existing v2 history stream."""

from __future__ import annotations

import copy

from .recording_document import DocumentCorruptError


def make_voice_delta(before: dict, after: dict) -> dict:
    """Encode changed decisions only; null denotes an absent decision."""
    result = {}
    for bucket in ("assignments", "entries"):
        left, right = before.get(bucket, {}), after.get(bucket, {})
        changes = {
            key: [copy.deepcopy(left.get(key)), copy.deepcopy(right.get(key))]
            for key in left.keys() | right.keys()
            if left.get(key) != right.get(key)
        }
        if changes:
            result[bucket] = changes
    return result


def validate_voice_delta(delta: object) -> None:
    """Reject malformed shapes before any durable write or history replay."""
    if not isinstance(delta, dict) or set(delta) - {"assignments", "entries"}:
        raise DocumentCorruptError("invalid voice delta buckets")
    for changes in delta.values():
        if not isinstance(changes, dict) or len(changes) > 10000:
            raise DocumentCorruptError("invalid voice delta capacity")
        for key, pair in changes.items():
            if (
                not isinstance(key, str)
                or not key
                or not isinstance(pair, list)
                or len(pair) != 2
                or any(v is not None and not isinstance(v, dict) for v in pair)
                or pair[0] == pair[1]
            ):
                raise DocumentCorruptError("invalid voice delta decision")


def apply_voice_delta(state: dict, delta: dict) -> dict:
    """Replay exact causal decisions; never infer human provenance."""
    validate_voice_delta(delta)
    result = {"assignments": {}, "entries": {}, **copy.deepcopy(state)}
    for bucket, changes in delta.items():
        values = result.setdefault(bucket, {})
        for key, (before, after) in changes.items():
            if values.get(key) != before:
                raise DocumentCorruptError("voice delta before-state mismatch")
            if after is None:
                values.pop(key, None)
            else:
                values[key] = copy.deepcopy(after)
    return result
