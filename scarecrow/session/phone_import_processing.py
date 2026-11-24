"""Pair-bound phone-import admission into the existing imported processor.

Reuses the verified import index for discovery and completion checks, but never
starts a second diarization or postprocessing owner. Phone imports keep their
own receipt and admission sidecar; local-file import receipts are never forged.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any

from scarecrow.atomic_io import atomic_write_bytes, fsync_directory
from scarecrow.recording_document import RecordingDocumentError
from scarecrow.recording_document_io import _read_file_safe, verify_import_provenance
from scarecrow.recording_document_store import RecordingDocumentStore
from scarecrow.session import read_active_marker

ADMISSION_FILENAME = "phone_processing_admission.json"
COMPLETION_FILENAME = "phone_import_complete.json"
ORIGIN = "phone-import"
_PAIR_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\Z")
_SHA256 = re.compile(r"[0-9a-f]{64}\Z")
_DEFER_REASONS = frozenset(
    {
        "model_unavailable",
        "missing_input",
        "busy",
        "disconnect",
    }
)


def receipt_sha256(receipt_bytes: bytes) -> str:
    return hashlib.sha256(receipt_bytes).hexdigest()


def _load_json(path: Path, *, limit: int = 256 * 1024) -> dict[str, Any]:
    raw = _read_file_safe(path, limit)
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("phone_import_admission_invalid")
    return value


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    atomic_write_bytes(
        path,
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode(),
        mode=0o600,
    )


def load_admission(directory: Path) -> dict[str, Any] | None:
    path = directory / ADMISSION_FILENAME
    if path.is_symlink():
        raise ValueError("phone_import_admission_unsafe")
    if not path.exists():
        return None
    return _load_json(path)


def admission_complete(directory: Path, admission: dict[str, Any]) -> bool:
    # Completion is written immediately before the processing owner releases
    # its marker. A crash between those durable writes still needs startup
    # reconciliation to adopt the exact owner and finish marker release.
    if (directory / ".active").exists() or (directory / ".active").is_symlink():
        return False
    return _phone_completion_matches(directory, admission)


def record_completion(directory: Path, admission: dict[str, Any]) -> None:
    _write_json(
        directory / COMPLETION_FILENAME,
        {
            "version": 1,
            "pair_id": admission["pair_id"],
            "session_id": admission["session_id"],
            "recording_id": admission["directory"],
            "receipt_sha256": admission["receipt_sha256"],
            "intent_id": admission["intent_id"],
            "intent_digest": admission["intent_digest"],
            "completed_at": time.time(),
        },
    )
    fsync_directory(directory)


def validate_phone_admission(
    root: Path,
    *,
    directory_name: str,
    pair_id: str | None = None,
    intent_id: str | None = None,
    intent_digest: str | None = None,
    verification_cache=None,
) -> dict[str, Any]:
    """Verify the durable import, pair binding and receipt before processing."""
    store = RecordingDocumentStore(root)
    try:
        directory = store.validate_address(directory_name)
        verify_import_provenance(root, directory, verification_cache)
        receipt_bytes = _read_file_safe(directory / "phone_import.json", 1024**2)
        receipt = json.loads(receipt_bytes)
        if not isinstance(receipt, dict) or receipt.get("status") != "imported":
            raise ValueError("phone_import_receipt_invalid")
        admission = load_admission(directory)
        if admission is None:
            raise ValueError("phone_import_admission_missing")
        if admission.get("v") != 1:
            raise ValueError("phone_import_admission_version")
        bound_pair = admission.get("pair_id")
        if not isinstance(bound_pair, str) or _PAIR_ID.fullmatch(bound_pair) is None:
            raise ValueError("phone_import_pair_invalid")
        if pair_id is not None and pair_id != bound_pair:
            raise ValueError("phone_import_pair_mismatch")
        if admission.get("session_id") != receipt.get("session_id"):
            raise ValueError("phone_import_session_mismatch")
        if admission.get("manifest_digest") != receipt.get("manifest_digest"):
            raise ValueError("phone_import_manifest_mismatch")
        digest = receipt_sha256(receipt_bytes)
        if admission.get("receipt_sha256") != digest:
            raise ValueError("phone_import_receipt_digest_mismatch")
        if admission.get("directory") != directory_name:
            raise ValueError("phone_import_directory_mismatch")
        if intent_id is not None and admission.get("intent_id") != intent_id:
            raise ValueError("phone_import_intent_mismatch")
        if (
            intent_digest is not None
            and admission.get("intent_digest") != intent_digest
        ):
            raise ValueError("phone_import_intent_digest_mismatch")
        if (
            not isinstance(admission.get("intent_id"), str)
            or not isinstance(admission.get("intent_digest"), str)
            or _SHA256.fullmatch(admission["intent_digest"]) is None
        ):
            raise ValueError("phone_import_intent_invalid")
        return {
            "directory": directory,
            "directory_name": directory_name,
            "receipt": receipt,
            "receipt_bytes": receipt_bytes,
            "admission": admission,
            "receipt_sha256": digest,
        }
    finally:
        store.close()


def persist_admission_state(
    directory: Path,
    admission: dict[str, Any],
    *,
    state: str,
    defer_reason: str | None = None,
) -> dict[str, Any]:
    if defer_reason is not None and defer_reason not in _DEFER_REASONS:
        raise ValueError("phone_import_defer_reason_invalid")
    updated = {
        **admission,
        "state": state,
        "defer_reason": defer_reason,
        "updated_at": time.time(),
    }
    current = load_admission(directory)
    if current is not None and current.get("pair_id") != admission.get("pair_id"):
        raise ValueError("phone_import_pair_rebind_forbidden")
    _write_json(directory / ADMISSION_FILENAME, updated)
    fsync_directory(directory)
    return updated


def _model_available(runtime) -> bool:
    selection = runtime.component_selection_snapshot()
    receipt = getattr(selection, "receipt", None)
    processing_owner = getattr(runtime, "component_processing_owner", None)
    return bool(
        selection is not None
        and getattr(selection, "asset", None) is not None
        and getattr(selection, "load_verified", False)
        and getattr(processing_owner, "owner_id", None)
        == getattr(receipt, "owner_id", None)
    )


def _status_payload(
    *,
    directory_name: str,
    admission: dict[str, Any],
    marker: dict[str, Any] | None,
    completed: bool,
) -> dict[str, Any]:
    phase = None if marker is None else marker.get("phase")
    held = bool(marker and marker.get("import_held") is True)
    state = admission.get("state") or "bound"
    if completed:
        state = "completed"
    elif marker is not None and phase == "awaiting-decision":
        state = "awaiting_decision"
    elif held:
        state = "held"
    elif marker is not None:
        state = "processing"
    return {
        "directory": directory_name,
        "session_id": admission["session_id"],
        "pair_id": admission["pair_id"],
        "intent_id": admission["intent_id"],
        "intent_digest": admission["intent_digest"],
        "state": state,
        "phase": phase,
        "held": held,
        "defer_reason": admission.get("defer_reason"),
        "completed": completed,
        "transfer_received": True,
    }


def phone_import_status(
    runtime,
    *,
    directory: str,
    intent_id: str,
    intent_digest: str,
) -> dict[str, Any]:
    evidence = validate_phone_admission(
        runtime.document_store.recordings_root,
        directory_name=directory,
        intent_id=intent_id,
        intent_digest=intent_digest,
    )
    admission = evidence["admission"]
    marker = read_active_marker(evidence["directory"])
    if marker is not None and marker.get("origin") not in {ORIGIN, "audio-file-import"}:
        marker = None
    return _status_payload(
        directory_name=directory,
        admission=admission,
        marker=marker,
        completed=admission_complete(evidence["directory"], admission),
    )


def admit_phone_import(
    runtime,
    *,
    directory: str,
    pair_id: str,
    intent_id: str,
    intent_digest: str,
    resume: bool = True,
) -> dict[str, Any]:
    """Admit or resume one bound phone import on the shared processor."""
    evidence = validate_phone_admission(
        runtime.document_store.recordings_root,
        directory_name=directory,
        pair_id=pair_id,
        intent_id=intent_id,
        intent_digest=intent_digest,
    )
    admission = evidence["admission"]
    session_dir = evidence["directory"]
    if admission_complete(session_dir, admission):
        admission = persist_admission_state(session_dir, admission, state="completed")
        return _status_payload(
            directory_name=directory,
            admission=admission,
            marker=None,
            completed=True,
        )

    completion_proof_pending_release = (
        _phone_completion_matches(session_dir, admission)
        and read_active_marker(session_dir) is not None
    )

    if not completion_proof_pending_release and not _model_available(runtime):
        admission = persist_admission_state(
            session_dir,
            admission,
            state="deferred",
            defer_reason="model_unavailable",
        )
        return _status_payload(
            directory_name=directory,
            admission=admission,
            marker=read_active_marker(session_dir),
            completed=False,
        )

    from scarecrow.capture_executor.imported_postprocessing import (
        mark_import_for_processing,
        start_phone_imported_postprocessing,
    )

    marker = read_active_marker(session_dir)
    if marker is None:
        mark_import_for_processing(
            session_dir,
            intent_id=intent_id,
            intent_digest=intent_digest,
            origin=ORIGIN,
        )
    try:
        started = start_phone_imported_postprocessing(
            runtime,
            directory,
            intent_id=intent_id,
            intent_digest=intent_digest,
            resume=resume,
        )
    except ValueError as exc:
        detail = str(exc)
        if "busy" in detail:
            admission = persist_admission_state(
                session_dir, admission, state="deferred", defer_reason="busy"
            )
            return _status_payload(
                directory_name=directory,
                admission=admission,
                marker=read_active_marker(session_dir),
                completed=False,
            )
        if "pausing" in detail or "held" in detail:
            admission = persist_admission_state(
                session_dir, admission, state="held", defer_reason=None
            )
            return _status_payload(
                directory_name=directory,
                admission=admission,
                marker=read_active_marker(session_dir),
                completed=False,
            )
        raise

    admission = persist_admission_state(
        session_dir,
        admission,
        state="processing" if started else admission.get("state") or "bound",
        defer_reason=None,
    )
    return _status_payload(
        directory_name=directory,
        admission=admission,
        marker=read_active_marker(session_dir),
        completed=False,
    )


def hold_phone_import(runtime, *, directory: str) -> dict[str, Any]:
    evidence = validate_phone_admission(
        runtime.document_store.recordings_root,
        directory_name=directory,
    )
    hold = getattr(runtime, "hold_imported_postprocessing", None)
    if not callable(hold):
        raise ValueError("phone_import_hold_unavailable")
    hold(directory)
    admission = persist_admission_state(
        evidence["directory"], evidence["admission"], state="held"
    )
    return _status_payload(
        directory_name=directory,
        admission=admission,
        marker=read_active_marker(evidence["directory"]),
        completed=False,
    )


def _phone_completion_matches(directory: Path, admission: dict[str, Any]) -> bool:
    """Check terminal phone proof while the active marker is being released."""
    path = directory / COMPLETION_FILENAME
    if path.is_symlink() or not path.is_file():
        return False
    try:
        recorded = _load_json(path, limit=4096)
    except (OSError, ValueError, RecordingDocumentError, json.JSONDecodeError):
        return False
    return (
        recorded.get("version", recorded.get("v")) == 1
        and recorded.get("pair_id") == admission.get("pair_id")
        and recorded.get("session_id") == admission.get("session_id")
        and recorded.get("recording_id") == admission.get("directory")
        and recorded.get("receipt_sha256") == admission.get("receipt_sha256")
        and recorded.get("intent_id") == admission.get("intent_id")
        and recorded.get("intent_digest") == admission.get("intent_digest")
    )


def ownership_for_pair(directory: Path, pair_id: str) -> str:
    """Return ownership relative to the requesting pair."""
    try:
        admission = load_admission(directory)
    except ValueError:
        return "unavailable"
    if admission is None:
        return "unavailable"
    bound = admission.get("pair_id")
    if not isinstance(bound, str) or _PAIR_ID.fullmatch(bound) is None:
        return "unavailable"
    if bound != pair_id:
        return "foreign"
    return "owner"


__all__ = [
    "ADMISSION_FILENAME",
    "COMPLETION_FILENAME",
    "ORIGIN",
    "admission_complete",
    "admit_phone_import",
    "hold_phone_import",
    "load_admission",
    "ownership_for_pair",
    "persist_admission_state",
    "phone_import_status",
    "receipt_sha256",
    "record_completion",
    "validate_phone_admission",
]
