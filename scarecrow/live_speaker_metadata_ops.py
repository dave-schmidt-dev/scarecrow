"""Separate participant metadata journal operations, preserving roster admission."""

from __future__ import annotations

import json
from collections.abc import Mapping

from .live_speaker_assignments import TrackedAssignments
from .participant_metadata import linked_metadata, validate_metadata

OP_KEYS = {"op", "op_id", "ts", "metadata"}


def validate_metadata_op(op, result):
    """Keep the legacy roster schema closed and validate the separate operation."""
    result["metadata"] = validate_metadata(op.get("metadata"))


def roster_identity(ops):
    """The current roster revision is the append identity, never an ls identity."""
    from .live_speaker_roster import active_members

    active = [op for op in ops if op.get("op") == "roster"]
    return active_members(ops), str(active[-1].get("op_id", "")) if active else ""


def fold_metadata(ops, members, note_digest=None, *, active=None):
    """Resolve only explicit metadata under the current note/roster anchors.

    ``active`` may give the undo-resolved roster and metadata ops of ``ops``
    (other kinds are ignored) so a live snapshot need not resolve ``ops`` again.
    """
    from .live_speaker_changes import reconciled_ops

    active = reconciled_ops(ops) if active is None else active
    _, revision = roster_identity(active)
    values = [op["metadata"] for op in active if op.get("op") == "participant_metadata"]
    if not values:
        return {}
    value = values[-1]
    digest = note_digest if note_digest is not None else value["note_sha256"]
    return {**value, "participants": linked_metadata(value, members, digest, revision)}


def require_metadata_links(operation, ops, note_digest):
    """Check fresh roster membership and per-participant revision before append."""
    value = validate_metadata(operation["metadata"])
    members, revision = roster_identity(ops)
    rows = linked_metadata(value, members, note_digest, revision)
    if (
        len(rows) != len(value["participants"])
        or value["note_sha256"] != note_digest
        or value["roster_revision"] != revision
    ):
        raise ValueError("participant association changed; preserve draft and reload")
    from .live_speaker_changes import reconciled_ops

    prior_ops = [
        op for op in reconciled_ops(ops) if op.get("op") == "participant_metadata"
    ]
    prior = prior_ops[-1]["metadata"] if prior_ops else {}
    old = {row["participant_id"]: row for row in prior.get("participants", [])}
    old_member = {row["member_id"]: row["participant_id"] for row in old.values()}
    for row in rows:
        before = old.get(row["participant_id"])
        if (
            old_member.get(row["member_id"], row["participant_id"])
            != row["participant_id"]
        ):
            raise ValueError("participant UUID changed for current roster member")
        if row["revision"] != (before["revision"] + 1 if before else 0):
            raise ValueError("stale participant revision")
    return value


def snapshot(state, *, max_bytes: int = 65536) -> dict[str, object]:
    """Produce the bounded snapshot payload for bridge events and responses."""
    spk = (
        [{"id": sid, **info} for sid, info in state.speakers.items()]
        if isinstance(state.speakers, Mapping)
        else list(state.speakers)
    )
    payload: dict[str, object] = {
        "speakers": spk,
        # A folded map is read-only and shared; any other is copied.
        "assignments": _owned(state.assignments),
        "notices": getattr(state, "notices", 0),
        "splits": {
            str(parent): list(indexes)
            for parent, indexes in getattr(state, "splits", {}).items()
        },
    }
    # Roster facts are small and authoritative, so truncation never trims them.
    if getattr(state, "roster", ()):
        payload["roster"] = [dict(member) for member in state.roster]
        payload["roster_prior"] = dict(state.roster_prior)
    if getattr(state, "excluded", ()):
        payload["excluded"] = list(state.excluded)

    def _size(data: dict[str, object]) -> int:
        return len(json.dumps(data, separators=(",", ":")).encode("utf-8"))

    if _size(payload) <= max_bytes:
        return payload

    payload["truncated"] = True
    # Unknown omitted IDs remain explicit Unidentified on clients. Preserve
    # durable names/IDs as supplied rather than renumbering the remaining tail.
    payload["assignments"] = {}
    while _size(payload) > max_bytes and payload["speakers"]:
        payload["speakers"] = payload["speakers"][1:]
    # Keep the latest assignments that fit. Each kept ``"id":"speaker"`` adds
    # its own bytes plus a comma, so the walk from the end stops after at most
    # max_bytes worth of items, whatever the transcript length.
    items = list(state.assignments.items())
    room, best = max_bytes - _size(payload) + 1, 0
    for key, value in reversed(items):
        room -= len(json.dumps(key)) + len(json.dumps(value)) + 2
        if room < 0:
            break
        best += 1
    if isinstance(state.assignments, TrackedAssignments):
        payload["assignments"] = state.assignments.latest(best)
    else:
        payload["assignments"] = dict(items[-best:] if best else [])
    return payload


def _owned(assignments):
    if isinstance(assignments, TrackedAssignments):
        return assignments
    return dict(assignments)
