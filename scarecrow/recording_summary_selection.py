"""Contained immutable summary bundles and additive metadata publication."""

from __future__ import annotations

import json
import os
import time
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from .recording_document import (
    DocumentCapacityError,
    DocumentConflictError,
    DocumentReadOnlyError,
    DocumentValidationError,
    HistoryEntry,
    MutationReceipt,
    _read_file_safe,
    compute_digest,
    compute_entry_digest,
)
from .recording_document_history import state_at
from .recording_document_mutations import require_guards
from .recording_document_projection import SUMMARY_KEY, project_recording_document
from .recording_root_summary import publish_root_summary
from .session_layout import SUMMARY_VERSIONS

_processing_lease = ContextVar("summary_processing_lease", default=None)


@contextmanager
def processing_summary_lease(session):
    """Grant this worker's extant processing lease; archive writes stay protected."""
    from .session import PHASE_COMPRESS, Session, read_active_marker
    from .session.active_marker import _this_process_create_time

    path = session.session_dir.resolve()
    marker = read_active_marker(path)
    lease = None
    marker_path = path / ".active"
    if marker_path.is_symlink():
        raise DocumentReadOnlyError("symlink processing lease")
    if marker_path.exists() and marker is None:
        raise DocumentReadOnlyError("malformed processing lease")
    if isinstance(session, Session) and (
        not session._finalized or session._transcript_file is not None
    ):
        raise DocumentReadOnlyError("finalized transcript required")
    if marker is not None:
        created = _this_process_create_time()

        def require_identity(value):
            if (
                value is None
                or value.get("owner") != "local-capture"
                or value.get("pid") != os.getpid()
                or created is None
                or value.get("create_time") != created
            ):
                raise DocumentReadOnlyError("current processing lease required")

        require_identity(marker)
        if marker.get("phase") is None:
            if not isinstance(session, Session):
                raise DocumentReadOnlyError("finalized transcript required")
            with session._mutation_lock:
                if marker_path.is_symlink() or read_active_marker(path) != marker:
                    raise DocumentReadOnlyError("processing lease changed")
                session.stamp_active_phase(PHASE_COMPRESS)
                current = read_active_marker(path)
                require_identity(current)
                if marker_path.is_symlink() or current.get("phase") != PHASE_COMPRESS:
                    raise DocumentReadOnlyError("processing lease changed")
                if any(
                    current.get(k) != v
                    for k, v in marker.items()
                    if k not in {"phase", "phase_start"}
                ):
                    raise DocumentReadOnlyError("processing lease changed")
                marker = current
        if marker.get("phase") not in {
            "compress",
            "diarize",
            "summarize",
            "review",
            "awaiting-decision",
        }:
            raise DocumentReadOnlyError("current processing lease required")
        lease = (path, os.getpid(), created)
    token = _processing_lease.set(lease)
    try:
        yield
    finally:
        _processing_lease.reset(token)


def owns_processing_lease(session, doc):
    """Revalidate current marker identity at the guarded commit boundary."""
    from .session import read_active_marker

    lease = _processing_lease.get()
    marker = read_active_marker(session)
    return (
        lease is not None
        and lease[0] == session.resolve()
        and marker is not None
        and marker.get("owner") == "local-capture"
        and marker.get("pid") == lease[1]
        and marker.get("create_time") == lease[2]
        and marker.get("phase") in {"summarize", "review", "awaiting-decision"}
        and doc.conflict_reason
        in {
            "recording is currently active",
            "recording awaits post-processing decision",
        }
        and doc.correction_state_available
    )


def metadata_correction(value: dict) -> dict:
    """Encode bounded metadata in the existing checkpoint/delta stream."""
    return {
        "text": "",
        "is_deleted": False,
        "line_index": -1,
        "source_digest": "",
        "metadata_version": 1,
        "value": value,
    }


def validate_mutation_id(mutation_id: str) -> None:
    """Validate bounded durable identity before any receipt lookup."""
    if (
        not isinstance(mutation_id, str)
        or not mutation_id
        or len(mutation_id.encode()) > 128
    ):
        raise DocumentValidationError("invalid mutation id")


def reconcile(doc, mutation_id: str, request_digest: str):
    """A retry precedes guards; reused IDs with different intent are conflicts."""
    for receipt in doc.receipts:
        if receipt.mutation_id == mutation_id:
            if receipt.request_digest != request_digest:
                raise DocumentConflictError("mutation id collision")
            return receipt
    if any(h.mutation_id == mutation_id for h in doc.history):
        raise DocumentCapacityError("persisted receipt expired; resync")
    return None


def publish_metadata(
    store, session, doc, corrections, mutation_id, request_digest, action
):
    """Use the actual 1.1 bounded history commit seam."""
    now = time.time()
    receipt = MutationReceipt(
        mutation_id,
        doc.revision + 1,
        doc.source_sha256,
        now,
        session_id=doc.session_id,
        request_digest=request_digest,
        action=action,
    )
    history = HistoryEntry(
        doc.revision + 1, now, mutation_id, action, {"snapshot": corrections}
    )
    store._persist_revision(session, doc, history, receipt, corrections)
    return receipt


def select_summary_version(
    store,
    recording_id,
    version_id,
    expected_revision,
    mutation_id,
    expected_source_sha256=None,
):
    """Select only a digest-verified bundle at summary_versions/<id>/manifest.json.

    Manifest v1: schema_version, recording_id, version_id, input_digest,
    artifacts (relative path -> SHA256). No generated text is written here.
    A client passes ``expected_source_sha256`` so a selection made against a
    replaced transcript is refused as stale, like every other document write.
    Internal publishers that select right after generating omit it.
    """
    validate_mutation_id(mutation_id)
    if (
        not isinstance(version_id, str)
        or not version_id
        or version_id.startswith(".")
        or "/" in version_id
        or "\\" in version_id
        or len(version_id) > 128
    ):
        raise DocumentValidationError("invalid summary version id")
    request_digest = compute_entry_digest(
        {
            "action": "select_summary",
            "version_id": version_id,
            "recording_id": recording_id,
        }
    )
    session = store.validate_address(recording_id)
    with store._lock_session(session):
        doc = store.load_document(recording_id, _resolve_summary=False)
        receipt = reconcile(doc, mutation_id, request_digest)
        if receipt:
            publish_root_summary(session)  # a retry heals a failed publish
            return receipt
        require_guards(
            doc,
            expected_revision,
            doc.source_sha256
            if expected_source_sha256 is None
            else expected_source_sha256,
        )
        if doc.has_conflict or (
            doc.is_read_only and not owns_processing_lease(session, doc)
        ):
            raise DocumentReadOnlyError("summary selection requires editable document")
        root = SUMMARY_VERSIONS.at(session)
        bundle = root / version_id
        if root.is_symlink() or bundle.is_symlink():
            raise DocumentValidationError("symlink summary bundle")
        try:
            bundle = bundle.resolve(strict=True)
            if not bundle.is_relative_to(session) or not bundle.is_dir():
                raise DocumentValidationError("escaped summary bundle")
            raw = _read_file_safe(bundle / "manifest.json")
            manifest = json.loads(raw)
            if (
                type(manifest.get("schema_version")) is not int
                or manifest.get("schema_version") != 1
                or manifest.get("recording_id") != recording_id
                or manifest.get("version_id") != version_id
                or manifest.get("input_digest")
                != project_recording_document(doc)["input_digest"]
            ):
                raise DocumentValidationError("foreign or stale summary input")
            artifacts = manifest.get("artifacts")
            if not isinstance(artifacts, dict) or not artifacts or len(artifacts) > 64:
                raise DocumentValidationError("invalid summary artifacts")
            for relative, digest in artifacts.items():
                path = Path(relative)
                if (
                    path.is_absolute()
                    or not path.parts
                    or any(p in (".", "..") for p in path.parts)
                ):
                    raise DocumentValidationError("escaped summary artifact")
                target = bundle / path
                if any(
                    (bundle.joinpath(*path.parts[:i])).is_symlink()
                    for i in range(1, len(path.parts) + 1)
                ):
                    raise DocumentValidationError("symlink summary artifact")
                if not target.resolve(strict=True).is_relative_to(bundle):
                    raise DocumentValidationError("escaped summary artifact")
                if compute_digest(_read_file_safe(target)) != digest:
                    raise DocumentValidationError("summary artifact digest mismatch")
            if _read_file_safe(bundle / "manifest.json") != raw:
                raise DocumentValidationError("summary manifest changed")
        except (OSError, ValueError, TypeError, AttributeError) as exc:
            raise DocumentValidationError("invalid immutable summary bundle") from exc
        corrections = state_at(
            doc.history_checkpoint, doc.base_revision, doc.history, doc.revision
        )
        corrections[SUMMARY_KEY] = metadata_correction(
            {
                "version_id": version_id,
                "input_digest": manifest["input_digest"],
                "manifest_digest": compute_digest(raw),
                "artifacts": artifacts,
            }
        )
        if doc.is_read_only and not owns_processing_lease(session, doc):
            raise DocumentReadOnlyError("processing lease changed before selection")
        receipt = publish_metadata(
            store,
            session,
            doc,
            corrections,
            mutation_id,
            request_digest,
            "select_summary",
        )
        # A publish failure never fails or rolls back the committed selection.
        publish_root_summary(session)
        return receipt
