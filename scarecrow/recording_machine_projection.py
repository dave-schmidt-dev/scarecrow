"""Bounded machine checkpoint/delta stream, separate from human undo history.

Machine updates (ASR revisions, diarization labels, clock spans) never create a
``HistoryEntry``. They are retained as the latest field per turn (checkpoint)
plus a byte-bounded tail of deltas; compaction folds the oldest deltas into the
checkpoint. The serialized form fits ``validate_machine`` in the history module.
"""

from __future__ import annotations

import copy
import hashlib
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
        "suggestion",
        "echo_suggestion",
    }
)
SUGGESTION_SCHEMA = "live_suggestion_v1"
SUGGESTION_FIELDS = {"suggestion": "speaker", "echo_suggestion": "echo"}
SUGGESTION_KEYS = frozenset(
    {
        "schema",
        "kind",
        "run_id",
        "config_digest",
        "status",
        "reason",
        "label",
        "score",
        "applied",
        "visibility",
        "visibility_pinned",
        "field_precedence",
        "evidence",
        "history",
        "folded",
        "digest",
    }
)
SUGGESTION_STATUSES = frozenset({"suggested", "withheld", "unavailable", "superseded"})
MAX_SUGGESTION_BYTES = 3072
MAX_SUGGESTION_HISTORY = 8


def suggestion_digest(value: dict) -> str:
    """Canonical digest of a candidate body (every key except ``digest``).

    The one encoding shared by the producer (``merge``) and this validator.
    """
    body = {k: v for k, v in value.items() if k != "digest"}
    data = json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(data.encode()).hexdigest()


def validate_suggestion(value: object, kind: str | None = None) -> None:
    """A shadow candidate is read-only evidence: never applied, always visible.

    It lives beside the machine fields that materialization reads and can never
    set ``speaker``/``visible``/``text``; the bounded history tail records every
    status, reason and visibility the candidate had. Its ``digest`` must be
    the canonical digest of the body, so stale or missing digests reject.
    """
    bad = DocumentValidationError("invalid suggestion")
    kinds = (kind,) if kind else ("speaker", "echo")
    if (
        not isinstance(value, dict)
        or not value.keys() <= SUGGESTION_KEYS
        or not {"schema", "kind", "status", "reason", "applied", "history", "digest"}
        <= value.keys()
        or value["schema"] != SUGGESTION_SCHEMA
        or value["kind"] not in kinds
        or value["status"] not in SUGGESTION_STATUSES
        or value["applied"] is not False
        or value.get("visibility", "visible") != "visible"
        or type(value.get("visibility_pinned", False)) is not bool
        or not isinstance(value["reason"], str)
        or not 0 < len(value["reason"]) <= 96
        or not isinstance(value["history"], list)
        or len(value["history"]) > MAX_SUGGESTION_HISTORY
        or type(value.get("folded", 0)) is not int
        or value.get("folded", 0) < 0
        or not isinstance(value.get("evidence", []), list)
        or len(value.get("evidence", [])) > 4
        or _size(value) > MAX_SUGGESTION_BYTES
    ):
        raise bad
    score = value.get("score")
    if score is not None and (
        type(score) not in (int, float) or score != score or abs(score) > 1.0001
    ):
        raise bad
    for row in value["history"]:
        if not isinstance(row, dict) or row.keys() != {
            "seq",
            "status",
            "reason",
            "visibility",
        }:
            raise bad
    if not isinstance(value["digest"], str) or value["digest"] != suggestion_digest(
        value
    ):
        raise bad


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
        elif key in SUGGESTION_FIELDS:
            validate_suggestion(value, SUGGESTION_FIELDS[key])
        elif not checks[key](value):
            raise DocumentValidationError(f"invalid machine field {key}")
    return copy.deepcopy(fields)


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

    def update(self, turn_id: str, fields: dict) -> int:
        """Append one delta; no-op updates keep the revision unchanged."""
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
        candidate_checkpoint = {k: dict(v) for k, v in self.checkpoint.items()}
        candidate_compacted_revision = self.compacted_revision
        candidate_effective = {k: dict(v) for k, v in self._effective.items()}
        candidate_effective.setdefault(turn_id, {}).update(copy.deepcopy(fields))

        # Compact deltas exceeding budget into candidate checkpoint
        while candidate_deltas and candidate_delta_size > self.delta_budget:
            oldest = candidate_deltas.pop(0)
            candidate_checkpoint.setdefault(oldest["turn_id"], {}).update(
                oldest["fields"]
            )
            candidate_compacted_revision = oldest["revision"]
            candidate_delta_size -= _size(oldest)

        # Bound checkpoint growth: prune span_map from oldest checkpoint turns
        # if exceeding max_bytes
        if _size(candidate_checkpoint) + candidate_delta_size > self.max_bytes:
            for ck_turn_id in list(candidate_checkpoint.keys()):
                if "span_map" in candidate_checkpoint[ck_turn_id]:
                    del candidate_checkpoint[ck_turn_id]["span_map"]
                    if not candidate_checkpoint[ck_turn_id]:
                        del candidate_checkpoint[ck_turn_id]
                    # A retained delta re-supplies span_map on replay, so the
                    # live effective value must survive to keep them equal.
                    if (
                        ck_turn_id in candidate_effective
                        and "span_map" in candidate_effective[ck_turn_id]
                        and not any(
                            d["turn_id"] == ck_turn_id and "span_map" in d["fields"]
                            for d in candidate_deltas
                        )
                    ):
                        del candidate_effective[ck_turn_id]["span_map"]
                        if not candidate_effective[ck_turn_id]:
                            del candidate_effective[ck_turn_id]
                    if (
                        _size(candidate_checkpoint) + candidate_delta_size
                        <= self.max_bytes
                    ):
                        break

        # Check total byte budget atomically
        if _size(candidate_checkpoint) + candidate_delta_size > self.max_bytes:
            raise DocumentCapacityError("machine projection exceeds byte budget")

        # Commit candidate state
        self.revision = next_revision
        self.deltas = candidate_deltas
        self._delta_size = candidate_delta_size
        self.checkpoint = candidate_checkpoint
        self.compacted_revision = candidate_compacted_revision
        self._effective = candidate_effective
        return self.revision

    def effective(self) -> dict[str, dict]:
        """Detached latest machine fields by turn id."""
        return copy.deepcopy(self._effective)

    def retain(self, turn_ids: set[str]) -> None:
        """Drop machine state for turns removed by explicit tail recovery."""
        merged = {k: v for k, v in self._effective.items() if k in turn_ids}
        self.checkpoint, self.deltas, self._delta_size = merged, [], 0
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
        if _size(stream.checkpoint) + stream._delta_size > stream.max_bytes:
            raise DocumentCapacityError("machine projection exceeds byte budget")
        return stream
