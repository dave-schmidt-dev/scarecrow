"""Discover and reconcile verified phone imports through the shared processor."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from scarecrow.phone_import_verification import PhoneImportIndexSnapshot
from scarecrow.recording_document import RecordingDocumentError
from scarecrow.session import read_active_marker
from scarecrow.session.phone_import_processing import (
    _status_payload,
    admission_complete,
    admit_phone_import,
    validate_phone_admission,
)


def iter_indexed_phone_directories(
    root: Path,
    *,
    phone_index_snapshot: PhoneImportIndexSnapshot | None = None,
) -> list[str]:
    """Return safe directory names listed by the canonical import index."""
    try:
        snapshot = phone_index_snapshot or PhoneImportIndexSnapshot.read(root)
    except (OSError, ValueError, RecordingDocumentError):
        return []
    return snapshot.directories()


def reconcile_phone_imports(runtime) -> dict[str, Any]:
    """Scan the verified index once and admit bound imports that still need work."""
    root = runtime.document_store.recordings_root
    admitted = 0
    deferred = 0
    completed = 0
    skipped = 0
    results: list[dict[str, Any]] = []
    cache = runtime.document_store._import_cache
    try:
        snapshot = PhoneImportIndexSnapshot.read(root)
    except (OSError, ValueError, RecordingDocumentError):
        return {
            "admitted": admitted,
            "deferred": deferred,
            "completed": completed,
            "skipped": skipped,
            "results": results,
        }

    with snapshot.verify_current_on_exit(cache):
        for directory_name in iter_indexed_phone_directories(
            root, phone_index_snapshot=snapshot
        ):
            try:
                evidence = validate_phone_admission(
                    root,
                    directory_name=directory_name,
                    verification_cache=cache,
                    phone_index_snapshot=snapshot,
                )
            except (OSError, ValueError, RecordingDocumentError):
                skipped += 1
                continue
            admission = evidence["admission"]
            if admission_complete(evidence["directory"], admission):
                completed += 1
                continue
            marker = read_active_marker(evidence["directory"])
            if marker is not None and marker.get("import_held") is True:
                results.append(
                    _status_payload(
                        directory_name=directory_name,
                        admission=admission,
                        marker=marker,
                        completed=False,
                    )
                )
                deferred += 1
                continue
            status = admit_phone_import(
                runtime,
                directory=directory_name,
                pair_id=admission["pair_id"],
                intent_id=admission["intent_id"],
                intent_digest=admission["intent_digest"],
                resume=False,
                verification_cache=cache,
                phone_index_snapshot=snapshot,
            )
            results.append(status)
            if status.get("completed"):
                completed += 1
            elif status.get("held") or status.get("defer_reason"):
                deferred += 1
            else:
                admitted += 1
                # One live processor: stop after the first successful claim.
                break
    return {
        "admitted": admitted,
        "deferred": deferred,
        "completed": completed,
        "skipped": skipped,
        "results": results,
    }
