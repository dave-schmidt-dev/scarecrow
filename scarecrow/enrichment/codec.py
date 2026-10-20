"""Strict enrichment sidecar schema and canonical encoding."""

from __future__ import annotations

import json

from scarecrow.transcript_spans import Span

from .models import DecisionEvent, EnrichmentDocument, EnrichmentItem
from .validation import (
    MAX_DECISION_COMMAND_ID,
    MAX_DECISION_HISTORY,
    MAX_DISPLAY_NAME_BYTES,
    MAX_ENTRY_TEXT_BYTES,
    MAX_ITEMS,
    MAX_METADATA_FIELDS,
    MAX_METADATA_KEY_BYTES,
    MAX_METADATA_VALUE_BYTES,
    MAX_SIDECAR_BYTES,
    MAX_TIMESTAMP_BYTES,
    SIDECAR_EVENT_KEYS,
    SIDECAR_ITEM_KEYS,
    EnrichmentCapacityError,
    EnrichmentError,
    decode_json,
    validate_digest,
    validate_https_url,
    validate_identifier,
    validate_text,
)


def serialize_document(document: EnrichmentDocument) -> bytes:
    """Encode the bounded sidecar schema with exact frozen evidence."""
    payload = {
        "schema": 1,
        "recording_id": document.recording_id,
        "transcript_digest": document.transcript_digest,
        "transcript_revision": document.transcript_revision,
        "catalog_id": document.catalog_id,
        "catalog_revision": document.catalog_revision,
        "catalog_digest": document.catalog_digest,
        "revision": document.revision,
        "complete": document.complete,
        "items": [
            {
                "reference_id": item.reference_id,
                "recording_id": item.recording_id,
                "source_id": item.source_id,
                "source_digest": item.source_digest,
                "span": {
                    "entry_id": item.span.entry_id,
                    "start": item.span.start,
                    "end": item.span.end,
                },
                "surface": item.surface,
                "catalog_id": item.catalog_id,
                "catalog_revision": item.catalog_revision,
                "catalog_entry_id": item.catalog_entry_id,
                "display_name": item.display_name,
                "metadata": dict(item.metadata),
                "url": item.url,
                "timestamp": item.timestamp,
                "state": item.state,
                "decision_revision": item.decision_revision,
            }
            for item in document.items
        ],
        "history": [
            {
                "command_id": event.command_id,
                "request_digest": event.request_digest,
                "reference_id": event.reference_id,
                "kind": event.kind,
                "requested_state": event.requested_state,
                "previous_state": event.previous_state,
                "result_state": event.result_state,
                "decision_revision": event.decision_revision,
                "document_revision": event.document_revision,
            }
            for event in document.history
        ],
    }
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")


def parse_enrichment_document(raw: bytes) -> EnrichmentDocument:
    """Strictly parse known schema, identities, spans and decision history."""
    value = decode_json(raw, MAX_SIDECAR_BYTES, "enrichment sidecar")
    envelope = {
        "schema",
        "recording_id",
        "transcript_digest",
        "catalog_id",
        "catalog_revision",
        "catalog_digest",
        "revision",
        "complete",
        "items",
        "history",
    }
    if not isinstance(value, dict) or value.keys() not in (
        envelope,
        envelope | {"transcript_revision"},
    ):
        raise EnrichmentError("unknown enrichment sidecar schema")
    if type(value["schema"]) is not int or value["schema"] != 1:
        raise EnrichmentError("unknown enrichment sidecar schema")
    recording_id = validate_identifier(value["recording_id"], "recording ID")
    transcript_digest = validate_digest(value["transcript_digest"], "transcript digest")
    transcript_revision = value.get("transcript_revision", 0)
    if type(transcript_revision) is not int or transcript_revision < 0:
        raise EnrichmentError("invalid transcript revision")
    catalog_id = validate_identifier(value["catalog_id"], "catalog ID")
    catalog_hash = validate_digest(value["catalog_digest"], "catalog digest")
    if (
        type(value["catalog_revision"]) is not int
        or value["catalog_revision"] < 1
        or type(value["revision"]) is not int
        or value["revision"] < 0
        or type(value["complete"]) is not bool
        or not isinstance(value["items"], list)
        or not isinstance(value["history"], list)
    ):
        raise EnrichmentError("invalid enrichment sidecar envelope")
    items_data, history_data = value["items"], value["history"]
    if len(items_data) > MAX_ITEMS or len(history_data) > MAX_DECISION_HISTORY:
        raise EnrichmentCapacityError("enrichment sidecar count exceeds limit")
    items: list[EnrichmentItem] = []
    for row in items_data:
        if not isinstance(row, dict) or row.keys() != SIDECAR_ITEM_KEYS:
            raise EnrichmentError("invalid enrichment item schema")
        span_data, metadata = row["span"], row["metadata"]
        if (
            not isinstance(span_data, dict)
            or span_data.keys() != {"entry_id", "start", "end"}
            or not isinstance(metadata, dict)
            or len(metadata) > MAX_METADATA_FIELDS
            or any(
                not isinstance(key, str) or not isinstance(item, str)
                for key, item in metadata.items()
            )
        ):
            raise EnrichmentError("invalid enrichment item fields")
        try:
            span = Span(span_data["entry_id"], span_data["start"], span_data["end"])
        except (TypeError, ValueError) as exc:
            raise EnrichmentError("invalid enrichment span") from exc
        if row["state"] not in ("proposed", "accepted", "rejected"):
            raise EnrichmentError("invalid enrichment decision state")
        if (
            type(row["catalog_revision"]) is not int
            or row["catalog_revision"] != value["catalog_revision"]
            or type(row["decision_revision"]) is not int
            or row["decision_revision"] < 0
        ):
            raise EnrichmentError("invalid enrichment item revision")
        item = EnrichmentItem(
            reference_id=validate_identifier(row["reference_id"], "reference ID"),
            recording_id=validate_identifier(row["recording_id"], "recording ID"),
            source_id=validate_identifier(row["source_id"], "source ID"),
            source_digest=validate_digest(row["source_digest"], "source digest"),
            span=span,
            surface=validate_text(
                row["surface"], "reference surface", MAX_ENTRY_TEXT_BYTES
            ),
            catalog_id=validate_identifier(row["catalog_id"], "catalog ID"),
            catalog_revision=row["catalog_revision"],
            catalog_entry_id=validate_identifier(
                row["catalog_entry_id"], "catalog entry ID"
            ),
            display_name=validate_text(
                row["display_name"], "display name", MAX_DISPLAY_NAME_BYTES
            ),
            metadata=tuple(metadata.items()),
            url=validate_https_url(row["url"]),
            timestamp=(
                None
                if row["timestamp"] is None
                else validate_text(row["timestamp"], "timestamp", MAX_TIMESTAMP_BYTES)
            ),
            state=row["state"],
            decision_revision=row["decision_revision"],
        )
        for key, item_value in item.metadata:
            validate_text(key, "metadata key", MAX_METADATA_KEY_BYTES)
            validate_text(item_value, "metadata value", MAX_METADATA_VALUE_BYTES)
        if (
            item.recording_id != recording_id
            or item.catalog_id != catalog_id
            or item.span.entry_id != item.source_id
            or item.span.end - item.span.start != len(item.surface)
        ):
            raise EnrichmentError("enrichment item identity mismatch")
        from .matching import stable_reference_id

        if item.reference_id != stable_reference_id(
            item.recording_id,
            item.source_id,
            item.span.start,
            item.span.end,
        ):
            raise EnrichmentError("reference ID does not bind to its source span")
        items.append(item)
    if len({item.reference_id for item in items}) != len(items):
        raise EnrichmentError("duplicate enrichment reference ID")
    known_items = {item.reference_id: item for item in items}
    history: list[DecisionEvent] = []
    seen_commands: set[str] = set()
    latest: dict[str, DecisionEvent] = {}
    previous_document_revision = 0
    for row in history_data:
        if not isinstance(row, dict) or row.keys() != SIDECAR_EVENT_KEYS:
            raise EnrichmentError("invalid enrichment history schema")
        if (
            row["kind"] not in ("decision", "undo")
            or row["previous_state"] not in ("proposed", "accepted", "rejected")
            or row["result_state"] not in ("proposed", "accepted", "rejected")
            or row["requested_state"] not in (None, "accepted", "rejected")
            or type(row["decision_revision"]) is not int
            or row["decision_revision"] < 1
            or type(row["document_revision"]) is not int
            or not previous_document_revision
            < row["document_revision"]
            <= value["revision"]
        ):
            raise EnrichmentError("invalid enrichment history event")
        command_id = validate_identifier(row["command_id"], "command ID")
        reference_id = validate_identifier(row["reference_id"], "reference ID")
        if len(command_id) > MAX_DECISION_COMMAND_ID or command_id in seen_commands:
            raise EnrichmentError("duplicate or overlong decision command ID")
        if reference_id not in known_items:
            raise EnrichmentError("decision references an absent item")
        event = DecisionEvent(
            command_id=command_id,
            request_digest=validate_digest(row["request_digest"], "request digest"),
            reference_id=reference_id,
            kind=row["kind"],
            requested_state=row["requested_state"],
            previous_state=row["previous_state"],
            result_state=row["result_state"],
            decision_revision=row["decision_revision"],
            document_revision=row["document_revision"],
        )
        prior = latest.get(reference_id)
        prior_state = prior.result_state if prior else "proposed"
        expected_decision_revision = prior.decision_revision + 1 if prior else 1
        if (
            event.previous_state != prior_state
            or event.decision_revision != expected_decision_revision
        ):
            raise EnrichmentError("decision history is not monotonic")
        if event.kind == "decision":
            if (
                event.previous_state != "proposed"
                or event.result_state != event.requested_state
            ):
                raise EnrichmentError("invalid decision transition")
        elif (
            event.requested_state is not None
            or event.previous_state == "proposed"
            or prior is None
            or prior.kind != "decision"
            or event.result_state != prior.previous_state
        ):
            raise EnrichmentError("invalid undo transition")
        history.append(event)
        latest[reference_id] = event
        seen_commands.add(command_id)
        previous_document_revision = event.document_revision
    for item in items:
        event = latest.get(item.reference_id)
        if event and (
            event.decision_revision != item.decision_revision
            or event.result_state != item.state
        ):
            raise EnrichmentError("item decision does not match history")
        if event is None and (item.decision_revision != 0 or item.state != "proposed"):
            raise EnrichmentError("item decision history is missing")
    return EnrichmentDocument(
        recording_id=recording_id,
        transcript_digest=transcript_digest,
        transcript_revision=transcript_revision,
        catalog_id=catalog_id,
        catalog_revision=value["catalog_revision"],
        catalog_digest=catalog_hash,
        revision=value["revision"],
        complete=value["complete"],
        items=tuple(items),
        history=tuple(history),
    )
