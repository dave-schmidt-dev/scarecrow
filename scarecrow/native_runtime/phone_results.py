"""Versioned Mac result evidence paged from one verified phone import.

The Mac keeps the original flat phone layout. This module only reads it: it
verifies the canonical receipt, the import index and the immutable assets before
touching archive state, then projects the canonical effective snapshot into
bounded pages. A page carries the document revision, source digest and an
extraction digest so a caller can detect a mixed page set after archive
mutation. Results own no file; the derived content is returned to native.
"""

from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

from scarecrow.native_runtime.phone_result_paging import (
    content as _content,
)
from scarecrow.native_runtime.phone_result_paging import (
    page as _page,
)
from scarecrow.native_runtime.phone_result_projection import (
    MAX_IDENTIFIER_BYTES,
    MAX_RESULT_LABELS,
)
from scarecrow.native_runtime.phone_result_projection import (
    labels as _labels,
)
from scarecrow.native_runtime.phone_result_projection import (
    phone_transcript_event_ids as _phone_transcript_event_ids,
)
from scarecrow.phone_import_verification import PhoneImportIndexSnapshot
from scarecrow.recording_document import (
    DEFAULT_PAGE_BYTES,
    MAX_DOCUMENT_BYTES,
    MAX_FRAME_BYTES,
    DocumentCapacityError,
    DocumentConflictError,
    DocumentNotFoundError,
    DocumentReadOnlyError,
    DocumentValidationError,
    RecordingDocumentError,
    _read_file_safe,
    validate_fields,
)
from scarecrow.recording_document_io import verify_import_provenance
from scarecrow.runtime_protocol import RuntimeResponse
from scarecrow.session.phone_import_processing import validate_phone_admission

ADMISSION_NAME = "phone_processing_admission.json"
RECEIPT_NAME = "phone_import.json"
MAX_SUMMARY_BYTES = 256 * 1024
_MIN_PAGE_BYTES = 4096
_ADMISSION_REQUIRED = frozenset(
    {
        "v",
        "pair_id",
        "session_id",
        "manifest_digest",
        "receipt_sha256",
        "directory",
        "intent_id",
        "intent_digest",
    }
)
_ADMISSION_OPTIONAL = frozenset({"bound_at", "state", "defer_reason", "updated_at"})
_ADMISSION_STATES = frozenset(
    {"bound", "deferred", "processing", "awaiting_decision", "held", "completed"}
)
_DEFER_REASONS = frozenset({"model_unavailable", "missing_input", "busy", "disconnect"})


def _identifier(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise DocumentValidationError(f"invalid {field}")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise DocumentValidationError(f"invalid {field}") from exc
    if not 1 <= size <= MAX_IDENTIFIER_BYTES or any(
        ord(character) < 0x20 for character in value
    ):
        raise DocumentValidationError(f"invalid {field}")
    return value


def _sha256_hex(value: object, field: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) != 64
        or any(character not in "0123456789abcdef" for character in value)
    ):
        raise DocumentValidationError(f"invalid {field}")
    return value


def read_pair_binding(
    directory: Path,
    *,
    pair_id: str,
    session_id: str,
    manifest_digest: str,
    receipt_bytes: bytes,
) -> str:
    """Return the original pair only from a fully matching admission.

    A legacy import (or any admission that disagrees with the verified receipt)
    proves no original pair ownership, so it cannot grant a result to the
    current pair. The caller maps every failure to a generic not-found.
    """
    try:
        raw = _read_file_safe(directory / ADMISSION_NAME, 4096)
    except FileNotFoundError as exc:
        raise DocumentNotFoundError("phone result ownership is unavailable") from exc
    except RecordingDocumentError as exc:
        raise DocumentNotFoundError("phone result admission is unreadable") from exc
    try:
        admission = json.loads(raw)
    except ValueError as exc:
        raise DocumentNotFoundError("phone result admission is unreadable") from exc
    if (
        not isinstance(admission, dict)
        or not _ADMISSION_REQUIRED.issubset(admission)
        or set(admission).difference(_ADMISSION_REQUIRED | _ADMISSION_OPTIONAL)
    ):
        raise DocumentNotFoundError("phone result admission is invalid")
    if (
        type(admission.get("v")) is not int
        or admission.get("v") != 1
        or admission.get("pair_id") != pair_id
        or admission.get("session_id") != session_id
        or admission.get("manifest_digest") != manifest_digest
        or admission.get("receipt_sha256") != hashlib.sha256(receipt_bytes).hexdigest()
        or admission.get("directory") != directory.name
        or admission.get("intent_id") != session_id
        or admission.get("intent_digest") != hashlib.sha256(receipt_bytes).hexdigest()
    ):
        raise DocumentNotFoundError("phone result admission does not match")
    try:
        _identifier(admission.get("pair_id"), "pair identity")
        _identifier(admission.get("session_id"), "admission session identity")
        _sha256_hex(admission.get("manifest_digest"), "admission manifest digest")
        _sha256_hex(admission.get("receipt_sha256"), "admission receipt digest")
        _identifier(admission.get("directory"), "admission directory")
        _identifier(admission.get("intent_id"), "admission intent")
        _sha256_hex(admission.get("intent_digest"), "admission intent digest")
        _validate_admission_state(admission)
    except DocumentValidationError as exc:
        raise DocumentNotFoundError("phone result admission is invalid") from exc
    return pair_id


def _validate_admission_state(admission: dict) -> None:
    """Validate the admission's processing fields without changing its bind."""
    state = admission.get("state")
    if not isinstance(state, str) or state not in _ADMISSION_STATES:
        raise DocumentValidationError("invalid phone result admission state")
    reason = admission.get("defer_reason")
    if reason is not None and (
        not isinstance(reason, str) or reason not in _DEFER_REASONS
    ):
        raise DocumentValidationError("invalid phone result defer reason")
    if "bound_at" in admission:
        value = admission["bound_at"]
        if not isinstance(value, str):
            raise DocumentValidationError("invalid phone result admission time")
        try:
            from datetime import datetime

            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                raise ValueError("timezone missing")
        except ValueError as exc:
            raise DocumentValidationError(
                "invalid phone result admission time"
            ) from exc
    if "updated_at" in admission:
        value = admission["updated_at"]
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise DocumentValidationError("invalid phone result admission update time")


def build_result_page(
    store,
    *,
    session_id: str,
    pair_id: str,
    manifest_digest: str,
    cursor: int = 0,
    summary_cursor: int = 0,
    byte_budget: int = DEFAULT_PAGE_BYTES,
    expected_revision: int | None = None,
    expected_source_sha256: str | None = None,
) -> dict:
    """Read one verified page; never mutates the archive or result files."""
    _identifier(pair_id, "pair identity")
    _sha256_hex(manifest_digest, "manifest digest")
    if type(cursor) is not int or cursor < 0:
        raise DocumentValidationError("invalid result cursor")
    if type(summary_cursor) is not int or summary_cursor < 0:
        raise DocumentValidationError("invalid result summary cursor")
    if (
        type(byte_budget) is not int
        or not _MIN_PAGE_BYTES <= byte_budget <= MAX_FRAME_BYTES
    ):
        raise DocumentValidationError("invalid result byte budget")
    if expected_revision is not None and (
        type(expected_revision) is not int or expected_revision < 0
    ):
        raise DocumentValidationError("invalid expected revision")
    if expected_source_sha256 is not None:
        _sha256_hex(expected_source_sha256, "expected source digest")

    # Resolve one operation-scoped index snapshot. Nested document and speaker
    # loads reuse it, then the complete bytes are checked again before return.
    snapshot = PhoneImportIndexSnapshot.read(store.recordings_root)
    entry = snapshot.entry(session_id)
    if (
        not isinstance(entry, dict)
        or not isinstance(entry.get("directory"), str)
        or not entry["directory"]
        or "/" in entry["directory"]
        or entry["directory"] in {".", ".."}
        or entry.get("manifest_digest") != manifest_digest
    ):
        raise DocumentNotFoundError("verified phone import was not found")
    directory = store.validate_address(entry["directory"])
    with store.trash_fence.acquire(directory.name) as permit:
        permit.check_current()
        snapshot.assert_current(store._import_cache)
        with snapshot.verify_current_on_exit(store._import_cache):
            try:
                evidence = validate_phone_admission(
                    store.recordings_root,
                    directory_name=directory.name,
                    pair_id=pair_id,
                    verification_cache=store._import_cache,
                    phone_index_snapshot=snapshot,
                )
            except DocumentNotFoundError:
                raise
            except (OSError, ValueError) as exc:
                raise DocumentNotFoundError(
                    "verified phone import was not found"
                ) from exc
            receipt_bytes = evidence["receipt_bytes"]
            receipt = evidence["receipt"]
            if (
                type(receipt.get("v")) is not int
                or receipt.get("v") != 1
                or receipt.get("status") != "imported"
                or receipt.get("session_id") != session_id
                or receipt.get("manifest_digest") != manifest_digest
            ):
                raise DocumentNotFoundError("verified phone import was not found")
            read_pair_binding(
                directory,
                pair_id=pair_id,
                session_id=session_id,
                manifest_digest=manifest_digest,
                receipt_bytes=receipt_bytes,
            )
            return _build_verified_result_page(
                store,
                directory=directory,
                permit=permit,
                phone_index_snapshot=snapshot,
                phone_admission_evidence=evidence,
                session_id=session_id,
                pair_id=pair_id,
                manifest_digest=manifest_digest,
                cursor=cursor,
                summary_cursor=summary_cursor,
                byte_budget=byte_budget,
                expected_revision=expected_revision,
                expected_source_sha256=expected_source_sha256,
            )


def _build_verified_result_page(
    store,
    *,
    directory: Path,
    permit,
    phone_index_snapshot: PhoneImportIndexSnapshot,
    phone_admission_evidence: dict,
    session_id: str,
    pair_id: str,
    manifest_digest: str,
    cursor: int,
    summary_cursor: int,
    byte_budget: int,
    expected_revision: int | None,
    expected_source_sha256: str | None,
) -> dict:
    """Build a page while Trash and the archive mutation lock stay admitted."""
    with store._lock_session(directory):
        permit.check_current()
        evidence = phone_admission_evidence
        receipt_bytes = evidence["receipt_bytes"]
        doc = store._load_document(
            directory.name,
            phone_admission_evidence=evidence,
            phone_index_snapshot=phone_index_snapshot,
        )
        if doc.session_id != directory.name or not (
            isinstance(doc.source_sha256, str) and len(doc.source_sha256) == 64
        ):
            raise DocumentConflictError("phone result source identity changed")
        if expected_revision is not None and doc.revision != expected_revision:
            raise DocumentConflictError("phone result revision changed")
        if (
            expected_source_sha256 is not None
            and doc.source_sha256 != expected_source_sha256
        ):
            raise DocumentConflictError("phone result source digest changed")
        if (
            doc.is_read_only
            and doc.conflict_reason
            and "unverified" in doc.conflict_reason
        ):
            raise DocumentReadOnlyError("phone result source is not verifiable")

        from scarecrow.recording_effective_snapshot import (
            effective_snapshot_for_document,
        )

        phone_event_ids = _phone_transcript_event_ids(directory, doc)
        speaker_evidence: dict = {}
        effective = effective_snapshot_for_document(
            doc,
            directory,
            phone_result_speaker_evidence=speaker_evidence,
        ).to_dict()
        labels = _labels(
            effective,
            doc=doc,
            session_id=session_id,
            phone_event_ids=phone_event_ids,
            speaker_evidence=speaker_evidence,
        )
        if len(labels) > MAX_RESULT_LABELS:
            raise DocumentCapacityError("phone result labels exceed the bound")
        raw_summary = effective.get("summary_text")
        summary = raw_summary if isinstance(raw_summary, str) and raw_summary else None
        if summary is not None and len(summary.encode("utf-8")) > MAX_SUMMARY_BYTES:
            raise DocumentCapacityError("phone result summary exceeds the bound")
        stale = bool(effective.get("selected_summary_stale")) or bool(
            effective.get("archive_export_unavailable")
        )
        content = _content(
            pair_id=pair_id,
            session_id=session_id,
            manifest_digest=manifest_digest,
            revision=doc.revision,
            source_sha256=doc.source_sha256,
            summary=summary,
            summary_currency="stale" if stale else "current",
            labels=labels,
        )
        response = _page(
            content,
            labels,
            cursor=cursor,
            summary_cursor=summary_cursor,
            byte_budget=byte_budget,
            projection_digest=effective.get("projection_digest"),
        )

        # Recheck every source binding while the shared Trash permit and
        # session lock still fence deletion and concurrent archive writes.
        permit.check_current()
        verify_import_provenance(
            store.recordings_root,
            directory,
            store._import_cache,
            phone_index_snapshot=phone_index_snapshot,
        )
        receipt_after = _read_file_safe(directory / RECEIPT_NAME, 1024**2)
        if receipt_after != receipt_bytes:
            raise DocumentConflictError(
                "phone import receipt changed during result read"
            )
        read_pair_binding(
            directory,
            pair_id=pair_id,
            session_id=session_id,
            manifest_digest=manifest_digest,
            receipt_bytes=receipt_after,
        )
        if (
            hashlib.sha256(
                _read_file_safe(directory / "transcript.jsonl", MAX_DOCUMENT_BYTES)
            ).hexdigest()
            != doc.source_sha256
        ):
            raise DocumentConflictError("phone transcript changed during result read")
        permit.check_current()
        return response


def result_response(store, command, state):
    """Validate and serve one bounded result page response."""
    payload = command.payload
    validate_fields(
        payload,
        {"session_id": str, "pair_id": str, "manifest_digest": str},
        {
            "cursor": int,
            "summary_cursor": int,
            "byte_budget": int,
            "expected_revision": int,
            "expected_source_sha256": str,
        },
    )
    result = build_result_page(
        store,
        session_id=payload["session_id"],
        pair_id=payload["pair_id"],
        manifest_digest=payload["manifest_digest"],
        cursor=payload.get("cursor", 0),
        summary_cursor=payload.get("summary_cursor", 0),
        byte_budget=payload.get("byte_budget", DEFAULT_PAGE_BYTES),
        expected_revision=payload.get("expected_revision"),
        expected_source_sha256=payload.get("expected_source_sha256"),
    )
    return RuntimeResponse(
        command.request_id,
        True,
        state,
        payload=result,
        command=command.name.value,
    )
