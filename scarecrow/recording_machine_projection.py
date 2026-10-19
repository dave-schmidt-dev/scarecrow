"""Bounded machine checkpoint/delta stream, separate from human undo history.

Machine updates (ASR revisions, diarization labels, clock spans) never create a
``HistoryEntry``. They are retained as the latest field per turn (checkpoint)
plus a byte-bounded tail of deltas; compaction folds the oldest deltas into the
checkpoint. The serialized form fits ``validate_machine`` in the history module.
"""

from __future__ import annotations

import copy
import json

from .recording_document import (
    DocumentCapacityError,
    DocumentCorruptError,
    DocumentValidationError,
)
from .source_sample_clock import ClockEnvelope, canonical_digest

SCHEMA = "machine_projection_v1"
MACHINE_FIELDS = frozenset(
    {
        "text",
        "speaker",
        "visible",
        "clock",
        "span_map",
        "status",
    }
)


DEFAULT_DELTA_BYTES = 64 * 1024
DEFAULT_MAX_BYTES = 512 * 1024


def _size(value: object) -> int:
    return len(json.dumps(value, sort_keys=True, separators=(",", ":")).encode())


def _validate_span_map(value: object, recording_id: str | None) -> None:
    """A turn's frozen ordered span map: every span a valid clock envelope v1."""
    if (
        not isinstance(value, dict)
        or value.keys() != {"frozen", "spans", "digest"}
        or value["frozen"] is not True
        or not isinstance(value["spans"], list)
        or not value["spans"]
    ):
        raise DocumentValidationError("invalid span map")
    for span in value["spans"]:
        try:
            ClockEnvelope.from_dict(span, resource_incarnation="machine-stream")
        except (ValueError, TypeError) as exc:
            raise DocumentValidationError(f"invalid span map entry: {exc}") from exc
        if recording_id is not None and span["recording_id"] != recording_id:
            raise DocumentValidationError("span map recording mismatch")
    if value["digest"] != canonical_digest(value["spans"]):
        raise DocumentValidationError("span map digest mismatch")


def validate_machine_fields(fields: object, recording_id: str | None = None) -> dict:
    """Return a detached validated field map; clocks are taken exactly as supplied."""
    if not isinstance(fields, dict) or not fields:
        raise DocumentValidationError("machine update requires fields")
    if fields.keys() - MACHINE_FIELDS:
        raise DocumentValidationError("unknown machine field")
    checks = {
        "text": lambda v: isinstance(v, str),
        "speaker": lambda v: isinstance(v, str) and bool(v),
        "visible": lambda v: type(v) is bool,
        "status": lambda v: isinstance(v, str) and len(v) <= 64,
    }
    for key, value in fields.items():
        if key == "clock":
            try:
                ClockEnvelope.from_dict(value, resource_incarnation="machine-stream")
            except (ValueError, TypeError) as exc:
                raise DocumentValidationError(f"invalid clock span: {exc}") from exc
            if recording_id is not None and value["recording_id"] != recording_id:
                raise DocumentValidationError("clock recording mismatch")
        elif key == "span_map":
            _validate_span_map(value, recording_id)
        elif not checks[key](value):
            raise DocumentValidationError(f"invalid machine field {key}")
    return copy.deepcopy(fields)


def _member_size(key: str, fields: dict) -> int:
    """Bytes ``"key":{...}`` adds inside the checkpoint's JSON object."""
    return _size(key) + 1 + _size(fields)


class _StagedTurns:
    """Copy-on-write staging of one ``turn -> fields`` map for an atomic update.

    Untouched turns stay shared with the committed map. Within one update the
    callers only add or extend turns before they drop any, so ``commit``
    reproduces the key order a full copy would have had. With ``sizes`` it
    also tracks ``_size`` of the staged map without re-serializing it.
    """

    def __init__(
        self, base: dict[str, dict], sizes: dict[str, int] | None = None, total=0
    ) -> None:
        self.base, self.sizes = base, sizes
        self.edits: dict[str, dict | None] = {}
        self.members: dict[str, int | None] = {}
        self.total, self.count = total, len(base)

    def get(self, turn_id: str) -> dict | None:
        return self.edits[turn_id] if turn_id in self.edits else self.base.get(turn_id)

    def turns(self):
        """Staged turns in order: committed ones, then new ones as added."""
        for turn_id in self.base:
            if self.get(turn_id) is not None:
                yield turn_id
        for turn_id in list(self.edits):
            if turn_id not in self.base and self.edits[turn_id] is not None:
                yield turn_id

    def merge(self, turn_id: str, fields: dict) -> None:
        """``setdefault(turn_id, {}).update(fields)`` on a private copy."""
        self._set(turn_id, {**(self.get(turn_id) or {}), **fields})

    def drop(self, turn_id: str, key: str) -> None:
        """Remove one field; a turn left empty is removed."""
        value = {k: v for k, v in self.get(turn_id).items() if k != key}
        self._set(turn_id, value or None)

    def _set(self, turn_id: str, value: dict | None) -> None:
        if self.sizes is not None:
            if turn_id in self.members:
                old = self.members[turn_id]
            else:
                old = self.sizes.get(turn_id)
            new = None if value is None else _member_size(turn_id, value)
            self.total += (new or 0) - (old or 0)
            self.count += (new is not None) - (old is not None)
            self.members[turn_id] = new
        self.edits[turn_id] = value

    def size(self) -> int:
        """``_size`` of the staged map."""
        return 2 + self.total + max(self.count - 1, 0)

    def commit(self) -> int:
        """Apply the staged turns to the base map; returns the member total."""
        for turn_id, value in self.edits.items():
            if value is None:
                self.base.pop(turn_id, None)
                if self.sizes is not None:
                    self.sizes.pop(turn_id, None)
            else:
                self.base[turn_id] = value
                if self.sizes is not None:
                    self.sizes[turn_id] = self.members[turn_id]
        return self.total if self.sizes is not None else 0


class MachineStream:
    """Latest-wins machine fields with byte-driven checkpoint compaction."""

    def __init__(
        self,
        *,
        delta_bytes: int = DEFAULT_DELTA_BYTES,
        max_bytes: int = DEFAULT_MAX_BYTES,
        recording_id: str | None = None,
    ) -> None:
        self.delta_budget, self.max_bytes = delta_bytes, max_bytes
        self.recording_id = recording_id
        self.checkpoint: dict[str, dict] = {}
        self.deltas: list[dict] = []
        self.revision = 0
        self.compacted_revision = 0
        self._delta_size = 0
        self._effective: dict[str, dict] = {}
        self._checkpoint_sizes: dict[str, int] = {}
        self._checkpoint_total = 0

    def update(self, turn_id: str, fields: dict) -> int:
        """Append one delta; no-op updates keep the revision unchanged.

        Staging copies only the turns this update touches and keeps the
        checkpoint's serialized size incrementally, so an update costs the same
        at any transcript length. A refused update leaves no trace.
        """
        if not isinstance(turn_id, str) or not turn_id:
            raise DocumentValidationError("machine update requires a turn id")
        fields = validate_machine_fields(fields, self.recording_id)
        current = self._effective.get(turn_id, {})
        fields = {k: v for k, v in fields.items() if current.get(k) != v}
        if not fields:
            return self.revision

        next_revision = self.revision + 1
        delta = {"revision": next_revision, "turn_id": turn_id, "fields": fields}
        delta_sz = _size(delta)

        # Stage candidate state without mutating self
        candidate_deltas = [*self.deltas, delta]
        candidate_delta_size = self._delta_size + delta_sz
        checkpoint = _StagedTurns(
            self.checkpoint, self._checkpoint_sizes, self._checkpoint_total
        )
        candidate_compacted_revision = self.compacted_revision
        effective = _StagedTurns(self._effective)
        effective.merge(turn_id, copy.deepcopy(fields))

        # Compact deltas exceeding budget into candidate checkpoint
        while candidate_deltas and candidate_delta_size > self.delta_budget:
            oldest = candidate_deltas.pop(0)
            checkpoint.merge(oldest["turn_id"], oldest["fields"])
            candidate_compacted_revision = oldest["revision"]
            candidate_delta_size -= _size(oldest)

        # Bound checkpoint growth: prune span_map from oldest checkpoint turns
        # if exceeding max_bytes
        if checkpoint.size() + candidate_delta_size > self.max_bytes:
            for ck_turn_id in checkpoint.turns():
                if "span_map" in checkpoint.get(ck_turn_id):
                    checkpoint.drop(ck_turn_id, "span_map")
                    # A retained delta re-supplies span_map on replay, so the
                    # live effective value must survive to keep them equal.
                    if "span_map" in (effective.get(ck_turn_id) or {}) and not any(
                        d["turn_id"] == ck_turn_id and "span_map" in d["fields"]
                        for d in candidate_deltas
                    ):
                        effective.drop(ck_turn_id, "span_map")
                    if checkpoint.size() + candidate_delta_size <= self.max_bytes:
                        break

        # Check total byte budget atomically
        if checkpoint.size() + candidate_delta_size > self.max_bytes:
            raise DocumentCapacityError("machine projection exceeds byte budget")

        # Commit candidate state
        self.revision = next_revision
        self.deltas = candidate_deltas
        self._delta_size = candidate_delta_size
        self._checkpoint_total = checkpoint.commit()
        self.compacted_revision = candidate_compacted_revision
        effective.commit()
        return self.revision

    def _reset_checkpoint_sizes(self) -> None:
        """Recount the checkpoint's serialized member sizes after a rebuild."""
        self._checkpoint_sizes = {
            k: _member_size(k, v) for k, v in self.checkpoint.items()
        }
        self._checkpoint_total = sum(self._checkpoint_sizes.values())

    def fields(self, turn_id: str) -> dict:
        """Latest machine fields of one turn (shallow; values are not copied)."""
        return dict(self._effective.get(turn_id, {}))

    def effective(self) -> dict[str, dict]:
        """Detached latest machine fields by turn id."""
        return copy.deepcopy(self._effective)

    def retain(self, turn_ids: set[str]) -> None:
        """Drop machine state for turns removed by explicit tail recovery."""
        merged = {k: v for k, v in self._effective.items() if k in turn_ids}
        self.checkpoint, self.deltas, self._delta_size = merged, [], 0
        self._reset_checkpoint_sizes()
        self.revision += 1
        self.compacted_revision = self.revision
        self._effective = copy.deepcopy(merged)

    def to_state(self) -> dict:
        """Serialized state for the bounded ``machine`` sidecar slot."""
        return {
            "schema": SCHEMA,
            "compacted_revision": self.compacted_revision,
            "checkpoint": copy.deepcopy(self.checkpoint),
            "deltas": copy.deepcopy(self.deltas),
        }

    @classmethod
    def replay(cls, state: object, **kwargs) -> MachineStream:
        """Rebuild from checkpoint plus deltas, validating contiguity and fields."""
        stream = cls(**kwargs)
        if (
            not isinstance(state, dict)
            or state.get("schema") != SCHEMA
            or type(state.get("compacted_revision")) is not int
            or not isinstance(state.get("checkpoint"), dict)
            or not isinstance(state.get("deltas"), list)
        ):
            raise DocumentCorruptError("invalid machine projection state")
        try:
            for turn_id, fields in state["checkpoint"].items():
                if not isinstance(turn_id, str):
                    raise DocumentValidationError("bad checkpoint turn")
                stream.checkpoint[turn_id] = validate_machine_fields(
                    fields, stream.recording_id
                )
            expected = state["compacted_revision"]
            stream._effective = copy.deepcopy(stream.checkpoint)
            for delta in state["deltas"]:
                expected += 1
                if (
                    not isinstance(delta, dict)
                    or delta.get("revision") != expected
                    or not isinstance(delta.get("turn_id"), str)
                ):
                    raise DocumentValidationError("machine delta out of sequence")
                fields = validate_machine_fields(
                    delta.get("fields"), stream.recording_id
                )
                stream.deltas.append(
                    {
                        "revision": expected,
                        "turn_id": delta["turn_id"],
                        "fields": fields,
                    }
                )
                stream._delta_size += _size(stream.deltas[-1])
                stream._effective.setdefault(delta["turn_id"], {}).update(fields)
        except DocumentValidationError as exc:
            raise DocumentCorruptError(f"invalid machine projection: {exc}") from exc
        stream.compacted_revision = state["compacted_revision"]
        stream.revision = expected
        stream._reset_checkpoint_sizes()
        if _size(stream.checkpoint) + stream._delta_size > stream.max_bytes:
            raise DocumentCapacityError("machine projection exceeds byte budget")
        return stream
