"""Bounded catalog-reference archive commands, separate from capture admission."""

from __future__ import annotations

import json

from scarecrow.enrichment.matching import project_reference
from scarecrow.enrichment.persistence import RuntimeEnrichmentStore
from scarecrow.enrichment.scheduler import (
    MAX_PAGE_BYTES,
    MAX_PAGE_ITEMS,
    EnrichmentJob,
)
from scarecrow.enrichment.sources import from_row
from scarecrow.enrichment.validation import (
    EnrichmentCapacityError,
    EnrichmentConflictError,
    EnrichmentError,
    EnrichmentTranscriptChangedError,
    is_exportable,
    validate_digest,
    validate_identifier,
)
from scarecrow.recording_document import (
    DocumentCapacityError,
    DocumentConflictError,
    RecordingDocumentError,
    compute_entry_digest,
)
from scarecrow.recording_effective_snapshot import overlay_document
from scarecrow.recording_human_drafts import read_draft
from scarecrow.runtime_protocol import RuntimeErrorCode, RuntimeResponse, RuntimeState

CAPABILITIES = {
    "schema": 1,
    "catalog_references": True,
    "live_incremental": True,
    "post_release_reconciliation": True,
    "decisions": True,
    "undo": True,
    "max_page_items": MAX_PAGE_ITEMS,
    "max_page_bytes": MAX_PAGE_BYTES,
}
_READS = {"snapshot", "read"}
_ACTIONS = _READS | {"capabilities", "accept", "reject", "undo", "reconcile", "receipt"}
_FIELDS = {
    "action",
    "recording_id",
    "address",
    "cursor",
    "limit",
    "expected_revision",
    "expected_transcript_revision",
    "expected_transcript_digest",
    "expected_projection_digest",
    "reference_id",
    "expected_decision_revision",
    "command_id",
}


def _validate(payload):
    if not isinstance(payload, dict) or set(payload) - _FIELDS:
        raise EnrichmentError("unknown enrichment command fields")
    action = payload.get("action")
    if not isinstance(action, str) or action not in _ACTIONS:
        raise EnrichmentError("unknown enrichment action")
    if action == "capabilities":
        if set(payload) != {"action"}:
            raise EnrichmentError("capabilities accepts no target")
        return action
    validate_identifier(payload.get("recording_id"), "recording ID")
    if payload.get("address") is not None:
        validate_identifier(payload["address"], "recording address")
    for key, default, ceiling in (
        ("cursor", 0, 1000),
        ("limit", MAX_PAGE_ITEMS, MAX_PAGE_ITEMS),
    ):
        value = payload.get(key, default)
        if (
            type(value) is not int
            or value < (1 if key == "limit" else 0)
            or value > ceiling
        ):
            raise EnrichmentError("invalid enrichment page bound")
    if (action not in _READS | {"receipt"}) or payload.get("cursor", 0):
        for key in ("expected_revision", "expected_transcript_revision"):
            if type(payload.get(key)) is not int or payload[key] < 0:
                raise EnrichmentError(f"{key} is required")
        for key in ("expected_transcript_digest", "expected_projection_digest"):
            validate_digest(payload.get(key), key)
    if action in {"accept", "reject", "undo"}:
        validate_identifier(payload.get("reference_id"), "reference ID")
        validate_identifier(payload.get("command_id"), "command ID")
        if (
            type(payload.get("expected_decision_revision")) is not int
            or payload["expected_decision_revision"] < 0
        ):
            raise EnrichmentError("expected decision revision is required")
    return action


def dispatch(runtime, command):
    """Read or decide references using current source and independent sidecar guards."""
    try:
        p = dict(command.payload)
        from .configuration import CONFIGURATION_ACTIONS

        if isinstance(p.get("action"), str) and p["action"] in CONFIGURATION_ACTIONS:
            from .configuration_commands import dispatch as configure

            return configure(runtime, command)
        if p.get("action") == "resolve":
            if set(p) != {"action", "address"}:
                raise EnrichmentError("resolve requires only a recording address")
            validate_identifier(p["address"], "address")
            runtime.document_store.validate_address(p["address"])
            target = runtime.enrichment.address_book().resolve(p["address"])
            return RuntimeResponse(
                command.request_id,
                True,
                runtime.state,
                payload={
                    "recording_id": target.recording_id,
                    "address": target.address or p["address"],
                    "status": target.status
                    if target.status in {"current", "redirect"}
                    else "absent",
                },
                command=command.name.value,
            )
        action = _validate(p)
        if action == "capabilities":
            result = {"capabilities": dict(CAPABILITIES)}
        else:
            result = _target(runtime, p, action)
        if len(json.dumps(result, ensure_ascii=False).encode()) > MAX_PAGE_BYTES:
            raise EnrichmentCapacityError("enrichment response exceeds byte bound")
        return RuntimeResponse(
            command.request_id,
            True,
            runtime.state,
            payload=result,
            command=command.name.value,
        )
    except (EnrichmentCapacityError, DocumentCapacityError) as exc:
        code = RuntimeErrorCode.DOCUMENT_CAPACITY
        error = str(exc)
    except EnrichmentTranscriptChangedError as exc:
        code = RuntimeErrorCode.TRANSCRIPT_CHANGED
        error = str(exc)
    except (EnrichmentConflictError, DocumentConflictError) as exc:
        code = RuntimeErrorCode.STALE
        error = str(exc)
    except EnrichmentError as exc:
        code = RuntimeErrorCode.INVALID_COMMAND
        error = str(exc)
    except (RecordingDocumentError, OSError) as exc:
        code = RuntimeErrorCode.UNAVAILABLE
        error = str(exc)
    return RuntimeResponse(
        command.request_id,
        False,
        runtime.state,
        error_code=code,
        error=error,
        command=command.name.value,
    )


def _target(runtime, p, action):
    service = runtime.enrichment
    current_catalog = service.catalog
    address = service.resolve(p["recording_id"], p.get("address"))
    directory = runtime.document_store.validate_address(address)
    with runtime.document_store._lock_session(directory):
        doc = runtime.document_store.load_document(address, _resolve_summary=False)
        job = service.job
        owned_live = bool(
            job
            and job.recording_id == p["recording_id"]
            and job.confirmed
            and job.session is not None
            and runtime.state
            in {RuntimeState.RECORDING, RuntimeState.PAUSED, RuntimeState.PROCESSING}
            and not job.cancelled.is_set()
            and job.session is getattr(runtime.capture, "session", None)
        )
        marker_only = doc.conflict_reason in {
            "recording is currently active",
            "recording awaits post-processing decision",
        }
        # Mode off admits no job. A marker-only read is an empty catalog, not a
        # missing source. Mutations and every other read-only reason still conflict.
        allow_idle_read = (
            action in _READS
            and marker_only
            and not doc.has_conflict
            and service.settings.mode == "off"
        )
        if not allow_idle_read and (
            doc.has_conflict or (doc.is_read_only and not (owned_live and marker_only))
        ):
            raise EnrichmentConflictError("recording source is unavailable")
        doc, _ = overlay_document(doc, directory)
        projection_digest = compute_entry_digest(
            {
                "source": doc.source_sha256,
                "revision": doc.revision,
                "draft": read_draft(directory),
            }
        )
        storage = RuntimeEnrichmentStore(
            runtime.document_store.recordings_root,
            address,
            p["recording_id"],
            **(
                {"publication_guard": lambda: service.gate.publication(job)}
                if owned_live
                else {}
            ),
        )
        loaded = storage.load(doc.source_sha256)
        document = loaded.document
        if loaded.status == "invalid":
            raise EnrichmentConflictError("enrichment sidecar is invalid")
        binding = {
            "recording_id": p["recording_id"],
            "address": address,
            "revision": document.revision if document else 0,
            "transcript_revision": doc.revision,
            "transcript_digest": doc.source_sha256,
            "projection_digest": projection_digest,
            "catalog_id": document.catalog_id if document else None,
            "catalog_revision": document.catalog_revision if document else None,
            "catalog_digest": document.catalog_digest if document else None,
            "current_catalog_digest": service.catalog.digest
            if service.catalog
            else None,
        }
        if action not in _READS | {"receipt"} or p.get("cursor", 0):
            for key in (
                "transcript_revision",
                "transcript_digest",
                "projection_digest",
            ):
                if p.get("expected_" + key) != binding[key]:
                    raise EnrichmentTranscriptChangedError(
                        "enrichment transcript identity changed"
                    )
            replay = (
                document
                and any(
                    event.command_id == p.get("command_id")
                    for event in document.history
                )
            ) or (
                action == "reconcile"
                and service.job is not None
                and service.job.operation_id == p.get("command_id")
            )
            if p["expected_revision"] != binding["revision"] and not replay:
                raise EnrichmentConflictError("enrichment document revision changed")
        if action == "receipt":
            validate_identifier(p.get("command_id"), "command ID")
            storage.frozen_catalog()
            found = (
                next(
                    (
                        event
                        for event in document.history
                        if event.command_id == p["command_id"]
                    ),
                    None,
                )
                if document
                else None
            )
            from dataclasses import asdict

            return {
                **binding,
                "receipt": asdict(found) if found else None,
                "status": loaded.status,
            }
        if action in {"accept", "reject", "undo"}:
            if loaded.status != "valid":
                raise EnrichmentConflictError(
                    "enrichment transcript is stale or absent"
                )
            if document.transcript_revision != doc.revision:
                raise EnrichmentConflictError("enrichment transcript revision is stale")
            if action == "undo":
                document = storage.undo(
                    p["command_id"],
                    p["reference_id"],
                    p["expected_decision_revision"],
                    transcript_digest=doc.source_sha256,
                )
            else:
                document = storage.decide(
                    p["command_id"],
                    p["reference_id"],
                    p["expected_decision_revision"],
                    "accepted" if action == "accept" else "rejected",
                    transcript_digest=doc.source_sha256,
                )
            binding["revision"] = document.revision
        elif action == "reconcile":
            return _queue_reconcile(runtime, storage, binding, p)
        referenced = {item.source_id for item in document.items} if document else set()
        sources = {}
        oversized_sources = set()
        skipped_entries = 0
        for entry in doc.entries:
            if entry.entry_type != "transcript":
                continue
            row = entry.to_dict()
            if not is_exportable(row):
                skipped_entries += 1
                oversized_sources.add(entry.entry_id)
            elif entry.entry_id in referenced:
                sources[entry.entry_id] = from_row(row)
        stale = bool(
            document
            and (
                loaded.status == "stale" or document.transcript_revision != doc.revision
            )
        )
        status = (
            "stale"
            if stale
            else "incomplete"
            if document and not document.complete
            else loaded.status
        )
        start, limit = p.get("cursor", 0), p.get("limit", MAX_PAGE_ITEMS)
        items = (
            tuple(
                item
                for item in document.items
                if item.source_id not in oversized_sources
            )
            if document
            else ()
        )
        if start > len(items):
            raise EnrichmentError("enrichment cursor exceeds result count")
        rows = []
        for item in items[start : start + limit]:
            projected = project_reference(
                item, sources.get(item.source_id), current_catalog
            )
            row = {
                "reference_id": item.reference_id,
                "source_id": item.source_id,
                "source_digest": item.source_digest,
                "span": {
                    "entry_id": item.span.entry_id,
                    "start": item.span.start,
                    "end": item.span.end,
                },
                "surface": item.surface,
                "timestamp": item.timestamp,
                "catalog_id": item.catalog_id,
                "catalog_revision": item.catalog_revision,
                "catalog_entry_id": item.catalog_entry_id,
                "display_name": item.display_name,
                "metadata": dict(item.metadata),
                "url": item.url,
                "state": item.state,
                "decision_revision": item.decision_revision,
                "mapping_status": projected.mapping_status,
                "effective_start": projected.effective_start,
                "effective_end": projected.effective_end,
                "catalog_available": projected.catalog_available,
                "warning": projected.warning,
                "exportable": not stale and projected.exportable,
            }
            if (
                len(
                    json.dumps(
                        {**binding, "items": [*rows, row]}, ensure_ascii=False
                    ).encode()
                )
                > MAX_PAGE_BYTES - 2048
            ):
                if not rows:
                    raise EnrichmentCapacityError(
                        "reference exceeds response byte bound"
                    )
                break
            rows.append(row)
        next_index = start + len(rows)
        from dataclasses import asdict

        receipt = (
            next(
                (
                    event
                    for event in document.history
                    if event.command_id == p.get("command_id")
                ),
                None,
            )
            if document
            else None
        )
        return {
            **binding,
            "receipt": asdict(receipt) if receipt else None,
            "status": status,
            "complete": bool(document and document.complete and not stale),
            "items": rows,
            "total": len(items),
            "skipped_entries": skipped_entries,
            "next_cursor": next_index if next_index < len(items) else None,
            "capabilities": dict(CAPABILITIES),
            "work_status": job.status
            if job and job.recording_id == p["recording_id"]
            else None,
            "incomplete_reason": job.error
            if job and job.recording_id == p["recording_id"]
            else None,
        }


def _queue_reconcile(runtime, storage, binding, p):
    active = {RuntimeState.RECORDING, RuntimeState.PAUSED, RuntimeState.PROCESSING}
    if runtime.state in active:
        raise EnrichmentConflictError("reconciliation waits for capture marker release")
    service = runtime.enrichment
    epoch = service.epoch
    operation_id = p.get("command_id")
    validate_identifier(operation_id, "reconciliation command ID")
    marker = storage.directory / ".active"
    if marker.exists() or marker.is_symlink():
        raise EnrichmentConflictError("protected marker has not been released")
    frozen = storage.frozen_catalog()  # all storage work precedes admission
    job = EnrichmentJob(
        p["recording_id"],
        binding["address"],
        operation_id,
        runtime.lifecycle.generation,
        frozen,
        confirmed=True,
        released=True,
    )
    with service.gate._lock:
        # _transition owns the runtime lock before calling started(). Read its
        # atomic enum here without taking that lock in the reverse order.
        if (
            service.closed
            or service.start_pending
            or service.epoch != epoch
            or runtime._state in active
        ):
            raise EnrichmentConflictError(
                "reconciliation superseded by capture admission"
            )
        current = service.job
        if current and current.operation_id == operation_id:
            if current.recording_id != p["recording_id"]:
                raise EnrichmentConflictError(
                    "reconciliation command ID target changed"
                )
            return {
                **binding,
                "status": current.status,
                "operation_id": current.operation_id,
                "generation": current.generation,
            }
        if current and current.scheduled and not current.cancelled.is_set():
            raise EnrichmentConflictError("enrichment worker is already active")
        if current is not None:
            current.cancelled.set()
        service.job = job
    service._schedule(job)
    return {
        **binding,
        "status": "queued",
        "operation_id": operation_id,
        "generation": job.generation,
    }
