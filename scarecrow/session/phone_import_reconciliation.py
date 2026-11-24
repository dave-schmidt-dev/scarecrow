"""Discover and reconcile verified phone imports through the shared processor."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from scarecrow.recording_document import RecordingDocumentError
from scarecrow.recording_document_io import _read_file_safe
from scarecrow.session import read_active_marker
from scarecrow.session.phone_import_processing import (
    _status_payload,
    admission_complete,
    admit_phone_import,
    validate_phone_admission,
)


def iter_indexed_phone_directories(root: Path) -> list[str]:
    """Return safe directory names listed by the canonical import index."""
    path = root / ".native-import-index.json"
    if not path.is_file():
        return []
    try:
        index = json.loads(_read_file_safe(path))
    except (OSError, ValueError, RecordingDocumentError, json.JSONDecodeError):
        return []
    if not isinstance(index, dict):
        return []
    addresses: list[str] = []
    for entry in index.values():
        if isinstance(entry, dict) and isinstance(entry.get("directory"), str):
            name = entry["directory"]
            if name and "/" not in name and not name.startswith("."):
                addresses.append(name)
    return addresses


def reconcile_phone_imports(runtime) -> dict[str, Any]:
    """Scan the verified index once and admit bound imports that still need work."""
    root = runtime.document_store.recordings_root
    admitted = 0
    deferred = 0
    completed = 0
    skipped = 0
    results: list[dict[str, Any]] = []
    for directory_name in iter_indexed_phone_directories(root):
        try:
            evidence = validate_phone_admission(root, directory_name=directory_name)
        except (OSError, ValueError, RecordingDocumentError, json.JSONDecodeError):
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
            resume=True,
        )
        results.append(status)
        if status.get("completed"):
            completed += 1
        elif status.get("defer_reason"):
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
