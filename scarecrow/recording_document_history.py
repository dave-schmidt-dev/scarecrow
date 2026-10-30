"""Bounded human checkpoint/delta history; no generic recording projection."""

from __future__ import annotations

import copy
import json
from dataclasses import replace

from .recording_document import (
    MAX_HISTORY_BYTES,
    MAX_HISTORY_ENTRIES,
    MAX_MUTATION_RECEIPTS,
    DocumentCapacityError,
    DocumentCorruptError,
    DocumentNotFoundError,
    DocumentUnsupportedVersionError,
    HistoryEntry,
    MutationReceipt,
    validate_corrections,
    validate_fields,
)

MAX_MACHINE_BYTES = 1024 * 1024
NONUNDOABLE_EXPLANATION = (
    "This change exceeds the undo history byte budget. Saving will checkpoint "
    "the current correction and compact all older undo history. This change "
    "cannot be undone. Acknowledge this explanation to save."
)


class NonUndoableAcknowledgementRequiredError(DocumentCapacityError):
    """No bytes published; caller must display the explanation before retry."""

    def __init__(self) -> None:
        super().__init__(NONUNDOABLE_EXPLANATION)


def encoded(value: object) -> bytes:
    """Match the durable JSON encoding for honest history byte accounting."""
    return json.dumps(value, indent=2, sort_keys=True, allow_nan=False).encode()


def history_bytes(history: list[HistoryEntry]) -> int:
    """Count the encoded retained operation list, including delta values."""
    return len(encoded([h.to_storage_dict() for h in history]))


def make_delta(before: dict, after: dict) -> dict:
    """Retain only changed fields and presence bits, including entry addition."""
    delta = {}
    for identity in before.keys() | after.keys():
        left, right = before.get(identity, {}), after.get(identity, {})
        fields = {}
        for key in left.keys() | right.keys():
            if key in left and key in right and left[key] == right[key]:
                continue
            if identity == "__recording_voices_v1__" and key == "value":
                from .recording_document_voice_deltas import make_voice_delta

                compact = make_voice_delta(left.get(key, {}), right.get(key, {}))
                fields[key] = {
                    "voice_delta_version": 2 if "groups" in compact else 1,
                    "before_present": key in left,
                    "after_present": key in right,
                    "voice_delta": compact,
                }
                continue
            fields[key] = {
                "before_present": key in left,
                "after_present": key in right,
                "before": copy.deepcopy(left.get(key)),
                "after": copy.deepcopy(right.get(key)),
            }
        if fields:
            delta[identity] = fields
    return delta


def validate_delta(delta: object) -> None:
    """Reject malformed recognized deltas independently of future schemas."""
    if not isinstance(delta, dict):
        raise DocumentCorruptError("history delta must be an object")
    for identity, fields in delta.items():
        if (
            not isinstance(identity, str)
            or not identity
            or not isinstance(fields, dict)
        ):
            raise DocumentCorruptError("invalid history delta identity")
        for name, change in fields.items():
            if not isinstance(name, str) or not name:
                raise DocumentCorruptError("invalid history delta field")
            if isinstance(change, dict) and "voice_delta_version" in change:
                from .recording_document_voice_deltas import validate_voice_delta

                if (
                    identity != "__recording_voices_v1__"
                    or name != "value"
                    or set(change)
                    != {
                        "voice_delta_version",
                        "before_present",
                        "after_present",
                        "voice_delta",
                    }
                    or type(change["voice_delta_version"]) is not int
                    or change["voice_delta_version"] not in (1, 2)
                    or type(change["before_present"]) is not bool
                    or type(change["after_present"]) is not bool
                ):
                    raise DocumentCorruptError("invalid compact voice delta")
                validate_voice_delta(
                    change["voice_delta"], change["voice_delta_version"]
                )
                continue
            try:
                validate_fields(change, {"before_present": bool, "after_present": bool})
            except Exception as exc:
                raise DocumentCorruptError("invalid history delta presence") from exc
            if set(change) != {"before_present", "after_present", "before", "after"}:
                raise DocumentCorruptError("invalid history delta shape")
            if any(
                not change[f"{side}_present"] and change[side] is not None
                for side in ("before", "after")
            ):
                raise DocumentCorruptError("absent history field has value")


def apply_delta(state: dict, delta: dict) -> dict:
    """Reconstruct a history checkpoint, checking the causal before values."""
    validate_delta(delta)
    result = copy.deepcopy(state)
    for identity, fields in delta.items():
        entry = result.setdefault(identity, {})
        for key, change in fields.items():
            if "voice_delta_version" in change:
                from .recording_document_voice_deltas import apply_voice_delta

                if (key in entry) != change["before_present"]:
                    raise DocumentCorruptError("voice delta presence mismatch")
                value = apply_voice_delta(
                    entry.get(key, {}),
                    change["voice_delta"],
                    change["voice_delta_version"],
                )
                if change["after_present"]:
                    entry[key] = value
                else:
                    if any(value.values()):
                        raise DocumentCorruptError(
                            "removed voice delta retains decisions"
                        )
                    entry.pop(key, None)
                continue
            if (key in entry) != change["before_present"] or (
                change["before_present"] and entry[key] != change["before"]
            ):
                raise DocumentCorruptError("history delta before-state mismatch")
            if change["after_present"]:
                entry[key] = copy.deepcopy(change["after"])
            else:
                entry.pop(key, None)
        if not entry:
            result.pop(identity, None)
    validate_corrections(result)
    return result


def state_at(
    checkpoint: dict, base: int, history: list[HistoryEntry], target: int
) -> dict:
    """Rebuild a retained state or report an expired target without inventing it."""
    if target < base:
        raise DocumentNotFoundError("undo history expired; reload/resync the document")
    state = copy.deepcopy(checkpoint)
    for item in history:
        if item.revision > target:
            break
        state = apply_delta(state, item.details["delta"])
    return state


def legacy_history_state(history: list[HistoryEntry]) -> tuple:
    """Compact validated schema1 snapshots in memory without writing a migration."""
    state, converted = {}, []
    for item in history:
        snapshot = item.details["snapshot"]
        converted.append(replace(item, details={"delta": make_delta(state, snapshot)}))
        state = snapshot
    checkpoint, base, shortened = {}, 0, False
    while (
        len(converted) > MAX_HISTORY_ENTRIES
        or history_bytes(converted) > MAX_HISTORY_BYTES
    ):
        oldest = converted.pop(0)
        checkpoint = apply_delta(checkpoint, oldest.details["delta"])
        base = oldest.revision
        shortened = shortened or len(converted) < MAX_HISTORY_ENTRIES
    return state, converted, checkpoint, base, shortened


def history_envelope(raw: bytes) -> dict:
    """Read checkpoint metadata after the caller has validated the complete chain."""
    from .recording_document_io import parse_sidecar_envelope

    data = parse_sidecar_envelope(raw)
    if data["version"] == 1:
        _, _, checkpoint, base, shortened = legacy_history_state(
            [HistoryEntry.from_dict(h) for h in data.get("history", [])]
        )
        data.update(
            history_checkpoint=checkpoint,
            base_revision=base,
            horizon_shortened=shortened,
        )
    return data


def parse_history_document(raw: bytes) -> tuple:
    """Read legacy snapshots or validate recognized v2 checkpoint/delta chains."""
    from .recording_document_io import parse_sidecar_envelope

    data = parse_sidecar_envelope(raw)
    revision, digest = data["revision"], data["source_sha256"]
    version = data["version"]
    limit = 500 if version == 1 else MAX_HISTORY_ENTRIES
    if (
        len(data.get("history", [])) > limit
        or len(data.get("receipts", [])) > MAX_MUTATION_RECEIPTS
    ):
        raise DocumentCorruptError("sidecar exceeds history or receipt capacity")
    expected_wire = 1 if version == 1 else 2
    wire_versions = [data.get("history_version", expected_wire)] + [
        h.get("version", expected_wire)
        for h in data.get("history", [])
        if isinstance(h, dict)
    ]
    if version == 2 and any(wire == 1 for wire in wire_versions):
        raise DocumentCorruptError("recognized v2 history requires version 2 deltas")
    if data.get("history_version", expected_wire) != expected_wire or any(
        isinstance(h, dict) and h.get("version", expected_wire) != expected_wire
        for h in data.get("history", [])
    ):
        raise DocumentUnsupportedVersionError(
            revision, digest, "unsupported history wire version"
        )
    try:
        history = [HistoryEntry.from_dict(h) for h in data.get("history", [])]
        receipts = [MutationReceipt.from_dict(r) for r in data.get("receipts", [])]
    except Exception as exc:
        raise DocumentCorruptError(f"invalid history or receipt: {exc}") from exc
    if len({h.mutation_id for h in history}) != len(history):
        raise DocumentCorruptError("duplicate history mutation identity")
    if version == 1:
        current = data.get("corrections", {})
        validate_corrections(current)
        if [h.revision for h in history] != list(range(1, revision + 1)):
            raise DocumentCorruptError(
                "legacy history revisions do not match document revision"
            )
        state, history, _, base, _ = legacy_history_state(history)
        if state != current:
            raise DocumentCorruptError("legacy history state differs from corrections")
    else:
        if any("delta" not in h.details or "snapshot" in h.details for h in history):
            raise DocumentCorruptError("v2 history requires changed-field delta")
        if (
            type(data.get("base_revision")) is not int
            or not 0 <= data["base_revision"] <= revision
        ):
            raise DocumentCorruptError("invalid history base revision")
        base = data["base_revision"]
        if "history_checkpoint" not in data:
            raise DocumentCorruptError("missing history checkpoint")
        validate_corrections(data["history_checkpoint"])
        if type(data.get("horizon_shortened")) is not bool:
            raise DocumentCorruptError("invalid shortened history horizon")
        if history_bytes(history) > MAX_HISTORY_BYTES:
            raise DocumentCorruptError("history exceeds byte budget")
        current = state_at(data["history_checkpoint"], base, history, revision)
        validate_corrections(data.get("corrections"))
        if data["corrections"] != current:
            raise DocumentCorruptError("history state differs from corrections")
        machine = data.get("machine", {"revision": 0, "state": {}})
        validate_machine(machine)
    if [h.revision for h in history] != list(range(base + 1, revision + 1)):
        raise DocumentCorruptError("history revisions do not match document revision")
    if len({h.mutation_id for h in history}) != len(history) or len(
        {r.mutation_id for r in receipts}
    ) != len(receipts):
        raise DocumentCorruptError("duplicate history or receipt mutation identity")
    if any(r.revision > revision or r.source_sha256 != digest for r in receipts):
        raise DocumentCorruptError("receipt identity conflicts with sidecar")
    return revision, digest, current, history, receipts


def validate_machine(machine: object) -> None:
    """Bound producer-only state without introducing recording projection semantics."""
    try:
        validate_fields(machine, {"revision": int, "state": dict})
        if machine["revision"] < 0 or len(encoded(machine)) > MAX_MACHINE_BYTES:
            raise ValueError("machine capacity")
    except Exception as exc:
        raise DocumentCorruptError("invalid bounded machine state") from exc


def build_history_payload(
    doc,
    operation: HistoryEntry | None,
    receipt,
    corrections: dict,
    *,
    max_bytes: int,
    acknowledge_nonundoable: bool = False,
) -> dict:
    """Compact oldest operations under the caller's session lock, preserving state."""
    checkpoint, base = copy.deepcopy(doc.history_checkpoint), doc.base_revision
    history = list(doc.history)
    shortened = doc.horizon_shortened
    revision = doc.revision if receipt is None else receipt.revision
    if operation is not None:
        current = state_at(checkpoint, base, history, doc.revision)
        operation = replace(
            operation, details={"delta": make_delta(current, corrections)}
        )
        if history_bytes([operation]) > max_bytes:
            if not acknowledge_nonundoable:
                raise NonUndoableAcknowledgementRequiredError()
            checkpoint, base, history, shortened = (
                copy.deepcopy(corrections),
                revision,
                [],
                True,
            )
        else:
            history.append(operation)
    while len(history) > MAX_HISTORY_ENTRIES or history_bytes(history) > max_bytes:
        oldest = history.pop(0)
        checkpoint = apply_delta(checkpoint, oldest.details["delta"])
        base = oldest.revision
        shortened = shortened or bool(
            history_bytes(history) > max_bytes or len(history) < MAX_HISTORY_ENTRIES
        )
    receipts = [r.to_dict() for r in doc.receipts]
    if receipt is not None:
        receipts = [*receipts[-MAX_MUTATION_RECEIPTS + 1 :], receipt.to_dict()]
    from .recording_document_metadata import FEATURE_KEYS, V4_FEATURE_KEYS

    feature_version = (
        4
        if V4_FEATURE_KEYS & corrections.keys()
        else 3
        if FEATURE_KEYS & corrections.keys()
        else 2
    )
    version = max(doc.document_version, feature_version)
    return {
        "version": version,
        "history_version": 2,
        "session_id": doc.session_id,
        "source_sha256": doc.source_sha256,
        "revision": revision,
        "base_revision": base,
        "history_checkpoint": checkpoint,
        "corrections": corrections,
        "horizon_shortened": shortened,
        "history": [h.to_storage_dict() for h in history],
        "receipts": receipts,
        "machine": {"revision": doc.machine_revision, "state": doc.machine_state},
    }
