"""Complete live-summary snapshots partitioned within the existing bridge cap."""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Mapping

from scarecrow.live_summary_sections import _LIST_KEYS
from scarecrow.recording_document import MAX_FRAME_BYTES

log = logging.getLogger(__name__)
MAX_SNAPSHOT_PARTS = 128
MAX_SNAPSHOT_BYTES = 32 * 1024 * 1024
SNAPSHOT_MAX_AGE_SECONDS = 30


class SummaryTransportCapacityError(ValueError):
    """A whole legacy item or finite assembly limit cannot fit safely."""


def event_size(payload: Mapping) -> int:
    """Budget the real wire envelope using conservative finite scalar overhead."""
    # native_bridge package imports runtime; resolve framing only at call time.
    from scarecrow.native_bridge.framing import BRIDGE_PROTOCOL

    envelope = {
        "protocol": BRIDGE_PROTOCOL,
        "version": 1,
        "type": "event",
        "sequence": 9223372036854775807,
        "event": "live_summary",
        "state": "awaiting_postprocess_decision",
        "timestamp": 253402300799.999999,
        "payload": dict(payload),
    }
    return (
        len(
            json.dumps(
                envelope, ensure_ascii=False, separators=(",", ":"), sort_keys=True
            ).encode()
        )
        + 1
    )


def snapshot_parts(
    payload: Mapping, *, byte_budget: int = MAX_FRAME_BYTES
) -> list[dict]:
    """Keep normal messages unchanged; oversized snapshots contain every item.

    Metadata/overview appear once, in part zero. Session/schema/revision/content
    timestamp/activity identify the coherent snapshot on every part. Receivers
    must assemble all parts before replacing visible content. A capacity failure
    is explicit and never truncates or silently drops history.
    """
    budget = min(byte_budget, MAX_FRAME_BYTES)
    original = dict(payload)
    if event_size(original) <= budget:
        return [original]
    coherent = {
        key: original.get(key)
        for key in ("session_id", "schema", "revision", "updated_at", "activity")
    }
    snapshot_id = str(uuid.uuid4())
    sections = original.get("sections", {})
    if not isinstance(sections, Mapping):
        raise SummaryTransportCapacityError("summary sections are malformed")
    metadata = {
        key: value
        for key, value in original.items()
        if key not in coherent and key != "sections"
    }
    chunks = []

    def fresh(index):
        result = {
            **coherent,
            "summary_chunk": {
                "snapshot_id": snapshot_id,
                "index": index,
                "count": MAX_SNAPSHOT_PARTS,
            },
            "sections": {key: [] for key in _LIST_KEYS},
        }
        if index == 0:
            result.update(metadata)
            result["sections"]["overview"] = sections.get("overview", "")
        return result

    current = fresh(0)
    current_size = event_size(current)
    if current_size > budget:
        raise SummaryTransportCapacityError("summary metadata exceeds frame budget")
    for key in _LIST_KEYS:
        items = sections.get(key, [])
        if not isinstance(items, list):
            raise SummaryTransportCapacityError("summary section is malformed")
        for item in items:
            item_bytes = len(
                json.dumps(
                    item, ensure_ascii=False, separators=(",", ":"), sort_keys=True
                ).encode()
            )
            cost = item_bytes + bool(current["sections"][key])
            if current_size + cost > budget:
                chunks.append(current)
                current = fresh(len(chunks))
                current_size = event_size(current)
                cost = item_bytes
                if current_size + cost > budget:
                    raise SummaryTransportCapacityError(
                        "summary item exceeds frame budget"
                    )
                if len(chunks) >= MAX_SNAPSHOT_PARTS:
                    raise SummaryTransportCapacityError(
                        "summary snapshot exceeds part budget"
                    )
            current["sections"][key].append(item)
            current_size += cost
    chunks.append(current)
    if sum(event_size(chunk) for chunk in chunks) > MAX_SNAPSHOT_BYTES:
        raise SummaryTransportCapacityError("summary snapshot exceeds assembly budget")
    for chunk in chunks:
        chunk["summary_chunk"]["count"] = len(chunks)
    log.debug(
        "Live summary transport snapshot parts=%d bytes=%d",
        len(chunks),
        sum(event_size(chunk) for chunk in chunks),
    )
    return chunks


def capacity_error_payload(payload: Mapping) -> dict:
    """A small explicit failure retains visible good content on the client."""
    return {
        "session_id": payload.get("session_id"),
        "schema": payload.get("schema", 2),
        "revision": payload.get("revision"),
        "updated_at": payload.get("updated_at"),
        "activity": payload.get("activity"),
        "summary_transport_error": {
            "code": "capacity",
            "recovery": "live_summary_snapshot",
        },
        "warnings": sorted(
            set(payload.get("warnings", [])) | {"summary_transport_unavailable"}
        ),
    }
