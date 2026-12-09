"""Append-only annotation projection for transcript JSONL history.

Creates remain canonical ``note`` events.  Update and delete controls are
removed from the semantic view, leaving readers a stable, active event stream.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable, Mapping

log = logging.getLogger(__name__)

UPDATE_EVENT = "annotation_update"
DELETE_EVENT = "annotation_delete"
_EMPTY_TEXT_TAGS: frozenset[str] = frozenset({"TASK", "CONTEXT"})


def _identifier(value: object) -> str | None:
    """Return a bounded non-empty identifier, or ``None`` when invalid."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if value and len(value) <= 128 else None


def _annotation_identifier(value: object) -> str | None:
    """Return a canonical annotation ID, tolerating legacy non-UUID IDs.

    UUID spellings (uppercase, dashed, 32-hex) share one canonical key; any
    other bounded non-empty ID stays readable so old recordings keep their notes.
    """
    if not isinstance(value, str):
        return None
    try:
        return str(uuid.UUID(value.strip()))
    except ValueError:
        return _identifier(value)


def _diagnostic(reason: str) -> None:
    """Record structural diagnostics without logging annotation text."""
    log.warning("Ignoring annotation history event: %s", reason)


def project_annotations(events: Iterable[Mapping[str, object]]) -> list[dict]:
    """Return the active semantic projection of an append-only event stream.

    Legacy notes without an ``annotation_id`` pass through unchanged and cannot
    be targeted.  A valid update replaces only an identified note's text and
    records its mutation provenance; a valid delete removes that note.  Invalid
    or duplicate operations are safe no-ops.  Non-annotation event order is
    retained and applying this function to its own output is idempotent.
    """
    projected: list[dict] = []
    active_by_id: dict[str, int] = {}
    deleted: set[str] = set()
    operation_ids: set[str] = set()

    for raw_event in events:
        if not isinstance(raw_event, Mapping):
            _diagnostic("event is not an object")
            continue
        event = dict(raw_event)
        event_type = event.get("type")
        if event_type == "note":
            annotation_id = event.get("annotation_id")
            if annotation_id is None:
                projected.append(event)
                continue
            stable_id = _annotation_identifier(annotation_id)
            tag = event.get("tag")
            text = event.get("text")
            is_valid_create = (
                stable_id is not None
                and isinstance(tag, str)
                and bool(tag.strip())
                and isinstance(text, str)
                and (bool(text.strip()) or tag.strip().upper() in _EMPTY_TEXT_TAGS)
            )
            if not is_valid_create:
                _diagnostic("malformed annotation create")
                continue
            if stable_id in active_by_id or stable_id in deleted:
                _diagnostic("duplicate annotation create")
                continue
            event["annotation_id"] = stable_id
            event["tag"] = tag.strip().upper()
            active_by_id[stable_id] = len(projected)
            projected.append(event)
            continue

        if event_type not in {UPDATE_EVENT, DELETE_EVENT}:
            projected.append(event)
            continue

        annotation_id = _annotation_identifier(event.get("annotation_id"))
        operation_id = _identifier(event.get("operation_id"))
        if annotation_id is None or operation_id is None:
            _diagnostic("malformed annotation mutation")
            continue
        if operation_id in operation_ids:
            _diagnostic("duplicate annotation operation")
            continue
        operation_ids.add(operation_id)
        index = active_by_id.get(annotation_id)
        if index is None or annotation_id in deleted:
            _diagnostic("annotation mutation target is inactive")
            continue
        if event_type == UPDATE_EVENT:
            text = event.get("text")
            if not isinstance(text, str) or not text.strip():
                _diagnostic("annotation update text is invalid")
                continue
            original = dict(projected[index])
            original["text"] = text
            original["mutation"] = {
                "type": UPDATE_EVENT,
                "operation_id": operation_id,
                **{
                    key: event[key]
                    for key in ("source", "timestamp", "elapsed")
                    if key in event
                },
            }
            projected[index] = original
            continue

        projected[index] = {}
        deleted.add(annotation_id)

    return [event for event in projected if event]


def active_annotations(events: Iterable[Mapping[str, object]]) -> list[dict]:
    """Return active notes, including immutable legacy notes without IDs.

    The effective Name is the last active NAME note.
    """
    return [
        event for event in project_annotations(events) if event.get("type") == "note"
    ]
