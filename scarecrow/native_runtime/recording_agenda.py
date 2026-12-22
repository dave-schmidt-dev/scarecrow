"""Read-only archive command handler for a saved recording's agenda and coverage."""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from scarecrow import agenda, agenda_coverage
from scarecrow import session_layout as layout
from scarecrow.agenda import AgendaDocument, AgendaStore, validate
from scarecrow.live_summary_sections import _Line
from scarecrow.live_transcript_projection import Projection
from scarecrow.recording_document import (
    MAX_FRAME_BYTES,
    DocumentCapacityError,
    DocumentConflictError,
    DocumentCorruptError,
    DocumentNotFoundError,
    DocumentReadOnlyError,
    DocumentValidationError,
)
from scarecrow.runtime_protocol import (
    CommandName,
    RuntimeErrorCode,
    RuntimeResponse,
)

from .agenda_runtime import (
    MAX_ENTRY_ID_CHARS,
    _item_citations,
    load_visible_transcript_projection,
)

ELAPSED_TOLERANCE_SECONDS = 0.5
MAX_EVIDENCE_PER_ITEM = 50
MAX_EVIDENCE_TEXT_CHARS = 500
# Room for the response envelope (command, request id, state) around the payload.
FRAME_ENVELOPE_BYTES = 4096
# Evidence rows per item and characters per row, tried in order until a reply fits.
_EVIDENCE_BUDGETS = (
    (MAX_EVIDENCE_PER_ITEM, MAX_EVIDENCE_TEXT_CHARS),
    (MAX_EVIDENCE_PER_ITEM, 200),
    (MAX_EVIDENCE_PER_ITEM, 80),
    (20, 80),
    (5, 80),
    (0, 0),
)


class _CommandError(Exception):
    """Typed failure mapped directly to a ``RuntimeResponse`` error."""

    def __init__(self, code: RuntimeErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code


def _validate_payload(payload: object) -> str:
    """Validate ``{"address": "<recording address>"}`` strictly.

    Args:
        payload: Raw command payload mapping.

    Returns:
        The recording address string.

    Raises:
        _CommandError: With ``INVALID_COMMAND`` when the payload is not an
            object containing solely a non-empty string ``address``.
    """
    if not isinstance(payload, Mapping) or set(payload.keys()) != {"address"}:
        raise _CommandError(
            RuntimeErrorCode.INVALID_COMMAND,
            "recording_agenda payload must contain only 'address'",
        )
    address = payload["address"]
    if type(address) is not str or not address.strip():
        raise _CommandError(
            RuntimeErrorCode.INVALID_COMMAND,
            "recording_agenda address must be a non-empty string",
        )
    return address


def _load_coverage_strict(session_dir: Path) -> dict[str, Any] | None:
    """Read and validate ``agenda_coverage.json`` without mutating disk.

    Args:
        session_dir: Path to the saved recording directory.

    Returns:
        The normalized coverage mapping when the file exists and is valid, or
        ``None`` when absent, unreadable, or corrupt.
    """
    path = layout.AGENDA_COVERAGE.at(session_dir)
    try:
        raw_bytes = agenda._read_regular_bounded(path, agenda.MAX_COVERAGE_BYTES)
        raw = json.loads(
            raw_bytes.decode("utf-8"),
            parse_constant=agenda._reject_json_constant,
        )
    except (
        OSError,
        DocumentCorruptError,
        UnicodeDecodeError,
        ValueError,
        RecursionError,
    ):
        return None
    if not isinstance(raw, dict) or type(raw.get("schema")) is not int:
        return None
    if raw["schema"] != agenda.SCHEMA:
        return None
    processed_raw = raw.get("processed_entry_ids")
    horizon_raw = raw.get("horizon_elapsed")
    skipped_raw = raw.get("skipped")
    citations_raw = raw.get("citations")
    owner_raw = raw.get("line_owner")
    reasons_raw = raw.get("reasons_fired")
    if (
        not isinstance(processed_raw, list)
        or not all(isinstance(x, str) and x for x in processed_raw)
        or type(horizon_raw) not in (int, float)
        or not math.isfinite(horizon_raw)
        or horizon_raw < 0
        or type(skipped_raw) is not int
        or skipped_raw < 0
        or not isinstance(citations_raw, dict)
        or not isinstance(owner_raw, dict)
        or not isinstance(reasons_raw, list)
        or not all(isinstance(x, str) and x for x in reasons_raw)
    ):
        return None

    citations: dict[str, list[dict[str, object]]] = {}
    for item_id, rows in citations_raw.items():
        if not isinstance(item_id, str) or not item_id or not isinstance(rows, list):
            return None
        normalized_rows: list[dict[str, object]] = []
        for row in rows:
            if not isinstance(row, dict):
                return None
            entry_id = row.get("entry_id")
            elapsed = row.get("elapsed")
            seconds = row.get("seconds")
            if (
                not isinstance(entry_id, str)
                or not entry_id
                or len(entry_id) > MAX_ENTRY_ID_CHARS
                or type(elapsed) not in (int, float)
                or not math.isfinite(elapsed)
                or elapsed < 0
                or type(seconds) not in (int, float)
                or not math.isfinite(seconds)
                or seconds < 0
            ):
                return None
            normalized_rows.append(
                {
                    "entry_id": entry_id,
                    "elapsed": float(elapsed),
                    "seconds": float(seconds),
                }
            )
        citations[item_id] = normalized_rows

    for entry_id, item_id in owner_raw.items():
        if (
            not isinstance(entry_id, str)
            or not entry_id
            or not isinstance(item_id, str)
            or not item_id
        ):
            return None

    return {
        "schema": agenda.SCHEMA,
        "processed_entry_ids": list(dict.fromkeys(processed_raw)),
        "horizon_elapsed": float(horizon_raw),
        "skipped": skipped_raw,
        "citations": citations,
        "line_owner": dict(owner_raw),
        "reasons_fired": list(dict.fromkeys(reasons_raw)),
    }


def _visible_line_lookup(projection: Projection) -> dict[str, tuple[float, str]]:
    """Map visible line ids and split parent ids to ``(elapsed, text)``."""
    lookup: dict[str, tuple[float, str]] = {}
    children_by_parent: dict[str, list[_Line]] = {}
    for line in projection.lines:
        lookup[line.entry_id] = (float(line.elapsed), line.text)
        parent_id = projection.parents.get(line.entry_id)
        if parent_id and parent_id != line.entry_id:
            children_by_parent.setdefault(parent_id, []).append(line)
    for parent_id, children in children_by_parent.items():
        if parent_id not in lookup:
            lookup[parent_id] = (
                float(children[0].elapsed),
                " ".join(child.text for child in children),
            )
    return lookup


def project_recording_agenda(
    document: AgendaDocument | Mapping[str, object] | None,
    coverage: Mapping[str, object] | None,
    projection: Projection | None,
) -> dict[str, object]:
    """Build the read-only ``recording_agenda`` response payload.

    Args:
        document: Validated :class:`AgendaDocument`, raw document mapping, or
            ``None`` when no agenda exists.
        coverage: Validated coverage mapping, or ``None`` when coverage is
            missing or corrupt.
        projection: Visible transcript :class:`Projection`, or ``None`` when
            the transcript cannot be read.

    Returns:
        JSON-serializable dictionary with exact keys ``present``,
        ``coverage_available``, and ``items``.
    """
    if document is None:
        return {"present": False, "coverage_available": False, "items": []}
    doc = document if isinstance(document, AgendaDocument) else validate(document)
    if not doc.items:
        return {"present": False, "coverage_available": False, "items": []}

    has_coverage = isinstance(coverage, Mapping)
    coverage_available = has_coverage and projection is not None
    raw_citations = coverage.get("citations") if has_coverage else None
    citations_map = raw_citations if isinstance(raw_citations, Mapping) else {}
    line_lookup = (
        _visible_line_lookup(projection)
        if coverage_available and projection is not None
        else {}
    )

    items_payload: list[dict[str, object]] = []
    for item in doc.items:
        rows = _item_citations(citations_map.get(item.id), None) if has_coverage else []
        avail_count = 0
        avail_seconds = 0.0
        evidence_rows: list[tuple[float, int, dict[str, object]]] = []
        for row_idx, entry_id, elapsed, seconds in rows:
            if coverage_available:
                resolved = line_lookup.get(entry_id)
                available = (
                    resolved is not None
                    and abs(resolved[0] - elapsed) <= ELAPSED_TOLERANCE_SECONDS
                )
                text = (
                    resolved[1][:MAX_EVIDENCE_TEXT_CHARS]
                    if available and resolved is not None
                    else None
                )
                if available:
                    avail_count += 1
                    avail_seconds += seconds
            else:
                available = False
                text = None
            evidence_rows.append(
                (
                    elapsed,
                    row_idx,
                    {
                        "entry_id": entry_id,
                        "elapsed": elapsed,
                        "available": available,
                        "text": text,
                    },
                )
            )
        evidence_rows.sort(key=lambda entry: (entry[0], entry[1]))
        evidence = [entry[2] for entry in evidence_rows[:MAX_EVIDENCE_PER_ITEM]]
        state = agenda_coverage.item_state(avail_seconds, avail_count)
        items_payload.append(
            {
                "id": item.id,
                "text": item.text,
                "priority": item.priority,
                "manual": item.manual,
                "state": state,
                "seconds": float(avail_seconds),
                "cited_count": avail_count,
                "evidence": evidence,
            }
        )

    return {
        "present": True,
        "coverage_available": coverage_available,
        "items": items_payload,
    }


def _fit_to_frame(result: dict[str, Any]) -> dict[str, Any]:
    """Shorten evidence until the reply fits one bridge frame.

    Topics, states, times and cited counts are never dropped.

    Raises:
        _CommandError: When the topics alone exceed the frame.
    """
    for rows, chars in _EVIDENCE_BUDGETS:
        items = [
            {
                **item,
                "evidence": [
                    {**row, "text": row["text"] and row["text"][:chars]}
                    for row in item["evidence"][:rows]
                ],
            }
            for item in result["items"]
        ]
        candidate = {**result, "items": items}
        encoded = json.dumps(candidate, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) + FRAME_ENVELOPE_BYTES <= MAX_FRAME_BYTES:
            return candidate
    raise _CommandError(
        RuntimeErrorCode.DOCUMENT_CAPACITY,
        "recording agenda response exceeds bridge frame capacity",
    )


def dispatch_recording_agenda_command(runtime, command) -> RuntimeResponse:
    """Validate and execute a read-only ``recording_agenda`` archive command.

    Args:
        runtime: Active ``RuntimeCoordinator`` owning ``document_store``.
        command: Validated ``RuntimeCommand`` with ``address`` payload.

    Returns:
        A ``RuntimeResponse`` carrying the projected agenda payload or a typed
        error; never lets an exception escape.
    """
    try:
        address = _validate_payload(command.payload)
        store = getattr(runtime, "document_store", None)
        if store is None:
            raise _CommandError(RuntimeErrorCode.UNAVAILABLE, "unavailable")
        session_dir = store.validate_address(address)
        doc = AgendaStore(session_dir).load()
        if not doc.items:
            result = project_recording_agenda(doc, None, None)
        else:
            coverage = _load_coverage_strict(session_dir)
            projection = (
                load_visible_transcript_projection(session_dir, store)
                if coverage is not None
                else None
            )
            result = project_recording_agenda(doc, coverage, projection)
        result = _fit_to_frame(result)
        return RuntimeResponse(
            command.request_id,
            True,
            runtime.state,
            payload=result,
            command=CommandName.RECORDING_AGENDA.value,
        )
    except _CommandError as exc:
        return _failure(runtime, command, exc.code, str(exc))
    except (DocumentCorruptError, DocumentValidationError) as exc:
        return _failure(
            runtime, command, RuntimeErrorCode.DOCUMENT_VALIDATION, str(exc)
        )
    except DocumentCapacityError as exc:
        message = str(exc)
        code = (
            RuntimeErrorCode.BUSY
            if "timed out waiting" in message
            else RuntimeErrorCode.DOCUMENT_CAPACITY
        )
        return _failure(runtime, command, code, message)
    except (
        DocumentNotFoundError,
        DocumentReadOnlyError,
        DocumentConflictError,
        layout.LayoutInTransitionError,
        OSError,
    ) as exc:
        return _failure(runtime, command, RuntimeErrorCode.UNAVAILABLE, str(exc))
    except Exception:
        from scarecrow.native_runtime.primitives import log

        log.exception("recording-agenda command failed")
        return _failure(
            runtime,
            command,
            RuntimeErrorCode.UNAVAILABLE,
            "recording agenda data could not be read",
        )


def _failure(runtime, command, code: RuntimeErrorCode, message: str) -> RuntimeResponse:
    """Build a failed ``RuntimeResponse`` for ``recording_agenda``."""
    return RuntimeResponse(
        command.request_id,
        False,
        runtime.state,
        error_code=code,
        error=message,
        command=CommandName.RECORDING_AGENDA.value,
    )
