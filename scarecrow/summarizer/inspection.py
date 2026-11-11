"""Read-only exact request inspection for any published summary version.

Entries are the stored call evidence verbatim (the same messages and settings
the owner received); nothing is regenerated or re-rendered. Versions without
model evidence (for example human revisions or legacy-adopted bundles) report
no requests rather than inventing any.
"""

from __future__ import annotations

import json
from pathlib import Path

from scarecrow.session_layout import SUMMARY_VERSIONS

from .requests import canonical, digest, safe_id
from .versions import _read_regular, read_summary_version

PAGE_CODEPOINTS = 4096
MAX_REQUESTS = 256


def read_version_requests(session: Path, version_id: str) -> list[dict]:
    """Return verified, ordered request entries stored with *version_id*."""
    version = read_summary_version(session, safe_id(version_id))
    expected = version.manifest["artifacts"].get("requests.json")
    if expected is None:
        return []
    raw = _read_regular(
        SUMMARY_VERSIONS.at(Path(session)) / version_id / "requests.json"
    )
    if digest(raw) != expected:
        raise ValueError("artifact_drift")
    records = json.loads(raw)
    # Exact GGUF call records supersede the owner-level record, as in
    # validate_call_evidence; synthetic owners expose only owner records.
    kind = (
        "request"
        if any(r.get("kind") == "request" for r in records)
        else "owner_request"
    )
    entries = []
    for record in records:
        if record.get("kind") != kind:
            continue
        request = record["request"]
        if digest(canonical(request)) != record["digest"]:
            raise ValueError("request_digest_mismatch")
        if record["kind"] == "request":
            messages = request["kwargs"]["messages"]
            settings = {k: v for k, v in request["kwargs"].items() if k != "messages"}
        else:
            messages = [
                {"role": "system", "content": request["system"]},
                {"role": "user", "content": request["user"]},
            ]
            settings = request["identity"]["job"]["generation"]
        entries.append(
            {
                "kind": record["kind"],
                "phase": request["phase"],
                "context_budget": request["context_budget"],
                "messages": messages,
                "settings": settings,
                "request_digest": record["digest"],
            }
        )
    if len(entries) > MAX_REQUESTS:
        raise ValueError("request_capacity")
    return entries


def request_text(entry: dict) -> str:
    """Deterministic exact text for paging; Unicode is kept unescaped."""
    return json.dumps(entry, ensure_ascii=False, sort_keys=True, indent=1)


def page_request(entry: dict, cursor: int) -> tuple[str, int, bool]:
    """Return ``(chunk, next_cursor, has_more)`` in codepoints; reject bad cursors."""
    text = request_text(entry)
    if type(cursor) is not int or not 0 <= cursor <= len(text):
        raise ValueError("invalid_summary_cursor")
    end = min(len(text), cursor + PAGE_CODEPOINTS)
    return text[cursor:end], end, end < len(text)
