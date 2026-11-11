"""Bounded exact-request page for retained summary versions."""

from __future__ import annotations

import json

from scarecrow.recording_document import DocumentCapacityError, DocumentConflictError
from scarecrow.recording_root_summary import legacy_root_summary
from scarecrow.session_layout import SUMMARY_VERSIONS
from scarecrow.summarizer.inspection import page_request, read_version_requests
from scarecrow.summarizer.requests import canonical, digest
from scarecrow.summarizer.versions import _read_regular, read_summary_version

from .summary_admission import version_reference


def summary_request_page(p, base, version, reference, snapshot, session, cursor):
    """Page exact stored request text, bound to version, manifest and digest."""
    entries = read_version_requests(session, version.version_id)
    index = p.get("request_index", 0)
    if type(index) is not int or not 0 <= index < max(len(entries), 1):
        raise ValueError("invalid_request_index")
    if not entries:
        return {
            **base,
            **reference,
            "view": "request",
            "request_count": 0,
            "request_index": 0,
            "request_digest": None,
            "phase": None,
            "request_chunk": "",
            "next_cursor": 0,
            "has_more": False,
            "version_input_digest": version.manifest["input_digest"],
            "stale": version.manifest["input_digest"] != snapshot.input_digest,
        }
    entry = entries[index]
    if ("request_digest" in p or cursor) and p.get("request_digest") != entry[
        "request_digest"
    ]:
        raise DocumentConflictError("summary_request_identity_changed")
    chunk, end, more = page_request(entry, cursor)
    return {
        **base,
        **reference,
        "view": "request",
        "request_count": len(entries),
        "request_index": index,
        "request_digest": entry["request_digest"],
        "phase": entry["phase"],
        "request_chunk": chunk,
        "next_cursor": end,
        "has_more": more,
        "version_input_digest": version.manifest["input_digest"],
        "stale": version.manifest["input_digest"] != snapshot.input_digest,
    }


def summary_list_page(p, base, session, snapshot, cursor):
    directory = SUMMARY_VERSIONS.at(session)
    if directory.is_symlink():
        raise ValueError("summary_namespace_symlink")
    names = (
        sorted(p.name for p in directory.iterdir() if not p.name.startswith("."))
        if directory.exists()
        else []
    )
    if len(names) > 100 or cursor > len(names):
        raise DocumentCapacityError("summary_version_capacity")
    rows = []
    for name in names:
        version = read_summary_version(session, name)
        manifest = version.manifest
        frozen_input = json.loads(_read_regular(directory / name / "input.json"))
        job = frozen_input.get("job")
        receipt = job.get("selection", {}).get("receipt") if job else None
        rows.append(
            {
                **version_reference(session, name),
                "origin": manifest.get("origin", "unknown"),
                "parent": manifest.get("parent"),
                "input_digest": manifest["input_digest"],
                "selected": snapshot.selected_summary_version_id == name,
                "stale": manifest["input_digest"] != snapshot.input_digest,
                "derivatives": manifest.get("derivatives", {}),
                "qualification": {
                    "synthetic": receipt.get("synthetic") if receipt else None,
                    "loaded": bool(receipt),
                },
            }
        )
    identity = digest(canonical(rows))
    if cursor and p.get("list_digest") != identity:
        raise DocumentConflictError("summary_list_identity_changed")
    if p.get("list_digest", identity) != identity:
        raise DocumentConflictError("summary_list_identity_changed")
    end = min(len(rows), cursor + 5)
    return {
        **base,
        "versions": rows[cursor:end],
        "list_digest": identity,
        "next_cursor": end,
        "has_more": end < len(rows),
        "legacy_provenance": "unknown" if legacy_root_summary(session) else None,
    }
