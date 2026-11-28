"""Bounded recording and corrected-passage catalog for voice references."""

from __future__ import annotations

import base64
import json
from pathlib import Path

from .recording_document import DocumentConflictError, compute_entry_digest
from .recording_document_projection import project_recording_document

_MAX_CURSOR_BYTES = 2048
_RECORDING_PAGE_SIZE = 50
_PASSAGE_PAGE_SIZE = 100
_MAX_RECORDING_SCAN = 100_000


def _error(message: str):
    from .managed_voice_evidence import ManagedVoiceEvidenceError

    return ManagedVoiceEvidenceError(message)


def _cursor_encode(offset: int, binding: str) -> str:
    value = json.dumps(
        {"v": 1, "offset": offset, "binding": binding},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(value).decode("ascii").rstrip("=")


def _cursor_decode(value: object, binding: str, limit: int) -> int:
    if value is None:
        return 0
    try:
        size = len(value.encode("utf-8")) if isinstance(value, str) else 0
    except UnicodeEncodeError as exc:
        raise _error("invalid evidence cursor") from exc
    if not isinstance(value, str) or not 1 <= size <= _MAX_CURSOR_BYTES:
        raise _error("invalid evidence cursor")
    try:
        decoded = base64.b64decode(
            value + "=" * (-len(value) % 4), altchars=b"-_", validate=True
        )
        cursor = json.loads(decoded)
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise _error("invalid evidence cursor") from exc
    if (
        not isinstance(cursor, dict)
        or set(cursor) != {"v", "offset", "binding"}
        or type(cursor["v"]) is not int
        or cursor["v"] != 1
        or type(cursor["offset"]) is not int
        or cursor["offset"] < 0
        or cursor["binding"] != binding
        or cursor["offset"] > limit
    ):
        raise DocumentConflictError("evidence list changed; reload it")
    return cursor["offset"]


def _safe_recording_names(root: Path) -> list[str]:
    try:
        children = list(root.iterdir())
    except OSError as exc:
        raise _error("recordings folder is unavailable") from exc
    if len(children) > _MAX_RECORDING_SCAN:
        raise _error("recording catalog exceeds its scan bound")
    names = []
    for child in children:
        if (
            child.name.startswith(".")
            or child.is_symlink()
            or not child.is_dir()
            or (child / ".discarded").exists()
        ):
            continue
        transcript = child / "transcript.jsonl"
        if transcript.is_symlink() or not transcript.is_file():
            continue
        names.append(child.name)
    return sorted(names)


class ManagedVoiceEvidenceCatalogMixin:
    """List recordings and human-confirmed passages without loading audio."""

    def recordings(self, cursor: str | None = None) -> dict:
        """Return a bounded directory catalog without loading recordings or models."""
        names = _safe_recording_names(self.document_store.recordings_root)
        binding = compute_entry_digest({"recordings": names})
        offset = _cursor_decode(cursor, binding, len(names))
        rows = [
            {"recording_id": name, "title": name}
            for name in names[offset : offset + _RECORDING_PAGE_SIZE]
        ]
        next_offset = offset + len(rows)
        next_cursor = (
            _cursor_encode(next_offset, binding) if next_offset < len(names) else None
        )
        return {
            "schema": "managed_recordings_v1",
            "recordings": rows,
            "next_cursor": next_cursor,
            "has_more": next_cursor is not None,
        }

    def passages(self, recording_id: str, cursor: str | None = None) -> dict:
        """List human-confirmed whole entries from one recording document."""
        from .managed_voice_evidence import (
            _bounded_text,
            _has_split,
            _human_correction,
        )

        recording_id = _bounded_text(recording_id, "recording_id")
        document = self.document_store.load_document(recording_id)
        projection = project_recording_document(document)
        rows = []
        for entry in document.entries:
            if (
                entry.entry_type != "transcript"
                or entry.is_deleted
                or entry.source not in {"mic", "sys"}
                or _has_split(document, entry.entry_id)
            ):
                continue
            decision = _human_correction(document, entry)
            if decision is None:
                continue
            person_id = decision.get("library_person_id")
            if person_id is not None and (
                not isinstance(person_id, str) or not 0 < len(person_id.encode()) <= 256
            ):
                continue
            rows.append(
                {
                    "entry_id": entry.entry_id,
                    "display_name": decision["name"][:80],
                    "label": f"{entry.source} · {decision['name'][:80]}",
                    "status": "needs_person_binding" if person_id is None else "bound",
                    "library_person_id": person_id,
                    "revision": document.revision,
                    "projection_digest": projection["projection_digest"],
                }
            )
        binding = compute_entry_digest(
            {
                "recording_id": recording_id,
                "revision": document.revision,
                "projection_digest": projection["projection_digest"],
                "entries": [row["entry_id"] for row in rows],
            }
        )
        offset = _cursor_decode(cursor, binding, len(rows))
        page = rows[offset : offset + _PASSAGE_PAGE_SIZE]
        next_offset = offset + len(page)
        next_cursor = (
            _cursor_encode(next_offset, binding) if next_offset < len(rows) else None
        )
        return {
            "schema": "managed_passages_v1",
            "recording_id": recording_id,
            "revision": document.revision,
            "projection_digest": projection["projection_digest"],
            "passages": page,
            "next_cursor": next_cursor,
            "has_more": next_cursor is not None,
        }
