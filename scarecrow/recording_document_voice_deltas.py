"""Compact per-identity voice changes inside the existing v2 history stream.

Two encodings share one history field (``voice_delta_version``):

* version 1 lists every changed decision as ``{key: [before, after]}``;
* version 2 keeps that form and adds ``groups``, which folds per-entry changes
  that differ only in their entry id into one template plus a sorted id list.
  A publication that names thousands of lines for a few speakers then costs one
  small record per speaker instead of one full decision per line.

Readers accept both; a change with no large group is still written as version 1.
"""

from __future__ import annotations

import copy
import json

from .recording_document import DocumentCorruptError

MAX_VOICE_CHANGES = 10000
# Smaller runs stay in the per-key form so ordinary edits remain easy to read.
MIN_GROUP_SIZE = 8


def _strip(decision: dict | None) -> dict | None:
    """The decision without its ``entry_id``, which a group restores from the key."""
    return (
        None
        if decision is None
        else {k: v for k, v in decision.items() if k != "entry_id"}
    )


def _groupable(key: str, pair: list) -> bool:
    """True when both sides are absent or carry ``entry_id`` equal to ``key``."""
    return all(side is None or side.get("entry_id") == key for side in pair)


def make_voice_delta(before: dict, after: dict) -> dict:
    """Encode changed decisions only; null denotes an absent decision."""
    result = {}
    for bucket in ("assignments", "entries"):
        left, right = before.get(bucket, {}), after.get(bucket, {})
        changes = {
            key: [copy.deepcopy(left.get(key)), copy.deepcopy(right.get(key))]
            for key in sorted(left.keys() | right.keys())
            if left.get(key) != right.get(key)
        }
        if bucket == "entries":
            groups = _fold_groups(changes)
            if groups:
                result["groups"] = groups
        if changes:
            result[bucket] = changes
    return result


def _fold_groups(changes: dict) -> list[dict]:
    """Move large same-template runs out of ``changes`` into sorted groups."""
    runs: dict[str, list[str]] = {}
    for key, pair in changes.items():
        if _groupable(key, pair):
            template = json.dumps([_strip(pair[0]), _strip(pair[1])], sort_keys=True)
            runs.setdefault(template, []).append(key)
    groups = []
    for template, ids in sorted(runs.items()):
        if len(ids) < MIN_GROUP_SIZE:
            continue
        before, after = json.loads(template)
        groups.append({"before": before, "after": after, "ids": ids})
        for key in ids:
            del changes[key]
    return groups


def _validate_groups(groups: object, plain: dict) -> int:
    """Check group shapes and return how many entry changes they carry."""
    if not isinstance(groups, list):
        raise DocumentCorruptError("invalid voice delta groups")
    seen: set[str] = set(plain)
    total = 0
    for group in groups:
        if (
            not isinstance(group, dict)
            or set(group) != {"before", "after", "ids"}
            or any(
                group[side] is not None and not isinstance(group[side], dict)
                for side in ("before", "after")
            )
            or group["before"] == group["after"]
            or any(
                isinstance(side, dict) and "entry_id" in side
                for side in (group["before"], group["after"])
            )
            or not isinstance(group["ids"], list)
            or not group["ids"]
        ):
            raise DocumentCorruptError("invalid voice delta group")
        for key in group["ids"]:
            if not isinstance(key, str) or not key or key in seen:
                raise DocumentCorruptError("invalid voice delta group identity")
            seen.add(key)
        total += len(group["ids"])
    return total


def validate_voice_delta(delta: object, version: int = 1) -> None:
    """Reject malformed shapes before any durable write or history replay."""
    if version not in (1, 2):
        raise DocumentCorruptError("unsupported voice delta version")
    allowed = {"assignments", "entries"} | ({"groups"} if version == 2 else set())
    if not isinstance(delta, dict) or set(delta) - allowed:
        raise DocumentCorruptError("invalid voice delta buckets")
    if (version == 2) != ("groups" in delta):
        raise DocumentCorruptError("voice delta version does not match its shape")
    count = 0
    for bucket, changes in delta.items():
        if bucket == "groups":
            continue
        if not isinstance(changes, dict) or len(changes) > MAX_VOICE_CHANGES:
            raise DocumentCorruptError("invalid voice delta capacity")
        count += len(changes)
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
    if "groups" in delta:
        count += _validate_groups(delta["groups"], delta.get("entries", {}))
    if count > MAX_VOICE_CHANGES:
        raise DocumentCorruptError("invalid voice delta capacity")


def expand_voice_delta(delta: dict, version: int = 1) -> dict:
    """The per-key form of ``delta``; a version 1 delta is returned unchanged."""
    validate_voice_delta(delta, version)
    if "groups" not in delta:
        return delta
    entries = dict(delta.get("entries", {}))
    for group in delta["groups"]:
        for key in group["ids"]:
            entries[key] = [
                None if side is None else {**side, "entry_id": key}
                for side in (group["before"], group["after"])
            ]
    return {
        **{b: c for b, c in delta.items() if b != "groups"},
        "entries": entries,
    }


def apply_voice_delta(state: dict, delta: dict, version: int = 1) -> dict:
    """Replay exact causal decisions; never infer human provenance."""
    delta = expand_voice_delta(delta, version)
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
