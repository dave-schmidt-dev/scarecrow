"""Per-connection document feature negotiation and safe legacy projection."""

from __future__ import annotations

import copy
import uuid
from collections.abc import Mapping

from .framing import BridgeProtocolError

SUPPORTED_DOCUMENT_VERSIONS = (1, 2, 3, 4)
READ_COMMANDS = {"recording_document", "recording_read", "recording_search"}


def negotiate_document_version(hello: Mapping[str, object]) -> tuple[int, str]:
    """Select a bounded common feature version, independently of bridge version."""
    values = hello.get("recording_document_versions")
    if values is None:
        return 2, uuid.uuid4().hex
    if (
        not isinstance(values, list)
        or not 1 <= len(values) <= 8
        or any(type(v) is not int or not 1 <= v <= 255 for v in values)
        or len(set(values)) != len(values)
    ):
        raise BridgeProtocolError("invalid recording document version advertisement")
    common = set(values).intersection(SUPPORTED_DOCUMENT_VERSIONS)
    if not common:
        raise BridgeProtocolError("no mutually supported recording document version")
    return max(common), uuid.uuid4().hex


def request_feature_error(frame, selected, epoch, runtime):
    """Fence negotiated requests and refuse unsupported corrected operations."""
    command = frame.get("command", frame.get("name", ""))
    payload = frame.get("payload", {})
    if not isinstance(payload, Mapping):
        return None  # The runtime owns malformed command validation.
    is_feature = (
        "participant_metadata" in payload
        or "human_draft" in payload
        or "speaker_split" in payload
        or payload.get("op") == "participant_metadata"
        or payload.get("participant_metadata_context") is True
    )
    if (
        selected >= 3
        and (str(command).startswith("recording_") or is_feature)
        and frame.get("recording_document_epoch") != epoch
    ):
        return "stale or missing recording document connection epoch"
    if "speaker_split" in payload and selected < 4:
        return "saved speaker splits require recording document schema 4"
    if is_feature and selected < 3:
        return "recording metadata requires document schema 3"
    if (
        selected < 4
        and str(command).startswith("recording_")
        and command not in READ_COMMANDS
    ):
        store = getattr(runtime, "document_store", None)
        address = payload.get(
            "recording_id", payload.get("session_id", payload.get("address"))
        )
        if store is not None and isinstance(address, str):
            try:
                doc = store.load_document(address)
            except Exception:
                return None  # Runtime supplies the typed error for invalid addresses.
            if (
                doc is not None
                and type(getattr(doc, "document_version", None)) is int
                and doc.document_version > selected
            ):
                return "unsupported correction document; original source is read-only"
    return None


def compatible_response(message, selected, runtime=None):
    """Never relabel corrected v3 fields as a corrected legacy document."""
    result = copy.deepcopy(dict(message))
    payload = result.get("payload")
    if not isinstance(payload, dict):
        return result
    if result.get("command") == "recording_search" and selected < 4:
        items = payload.get("results", [])
        kept = [
            item
            for item in items
            if not (
                type(item.get("document_version")) is int
                and item["document_version"] > selected
            )
        ]
        payload["results"] = kept
        if len(kept) != len(items):
            payload["incomplete"] = True
        return result
    if payload.get("document_version", 2) <= selected:
        return result
    if result.get("command") not in {"recording_document", "recording_read"}:
        result.update(
            ok=False,
            error_code="unsupported_version",
            error="unsupported correction document",
        )
        result["payload"] = {}
        return result
    payload.update(
        is_read_only=True,
        correction_state_available=False,
        history_complete=False,
        conflict_reason=(
            "correction-state-unavailable: unsupported document schema "
            f"{payload.get('document_version')}; original source only"
        ),
        history=[],
        receipts=[],
        retained_corrections=[],
        history_version=1,
        summary_chunks=[],
        summary_available=False,
    )
    for key in (
        "feature_metadata",
        "participant_metadata",
        "participant_metadata_context",
        "participant_roster",
        "history_metadata",
        "projection_digest",
        "mapping_digest",
        "input_digest",
        "participants",
        "selected_summary_version_id",
        "selected_summary_input_digest",
        "selected_summary_stale",
    ):
        payload.pop(key, None)
    originals = []
    for entry in payload.get("entries", []):
        if entry.get("is_sidecar_addition") or entry.get("line_index", -1) < 0:
            continue
        original = entry.get("original_text")
        if not isinstance(original, str) or not entry.get("source_digest"):
            continue
        entry.update(text=original, is_deleted=False, is_modified=False)
        for key in ("speaker", "annotation_id", "tag"):
            entry.pop(key, None)
        originals.append(entry)
    payload["entries"] = originals
    return result
