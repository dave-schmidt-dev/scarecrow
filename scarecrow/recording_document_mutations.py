"""Pure anchored mutation construction; persistence belongs to the store."""

from __future__ import annotations

import time

from .recording_document import (
    DocumentCapacityError,
    DocumentConflictError,
    DocumentRevisionConflictError,
    DocumentSourceConflictError,
    DocumentValidationError,
    RecordingDocument,
    RecordingEntry,
    RecordingEntryEdit,
    compute_entry_digest,
)


def require_guards(
    doc: RecordingDocument, revision: int | None, source: str | None
) -> None:
    """Reject unguarded or stale writes after durable receipt reconciliation."""
    if type(revision) is not int or revision < 0 or not isinstance(source, str):
        raise DocumentValidationError("expected revision and source SHA are required")
    if revision != doc.revision:
        raise DocumentRevisionConflictError("stale expected revision")
    if source != doc.source_sha256:
        raise DocumentSourceConflictError("stale source sha")


def undo_request_intent(
    expected_revision: int | None,
    expected_source_sha256: str | None,
    target_revision: int | None,
    acknowledge_nonundoable: bool,
) -> tuple[int, str]:
    """Validate and bind an Undo to the original guarded, normalized intent.

    The archive address is deliberately excluded: portable recordings retain
    their immutable transcript identity when their directory is renamed.
    """
    if type(expected_revision) is not int or expected_revision < 0:
        raise DocumentValidationError("expected revision is required")
    if (
        not isinstance(expected_source_sha256, str)
        or len(expected_source_sha256) != 64
        or any(c not in "0123456789abcdef" for c in expected_source_sha256)
    ):
        raise DocumentValidationError("expected source SHA256 is required")
    if type(acknowledge_nonundoable) is not bool:
        raise DocumentValidationError("nonundoable acknowledgement must be boolean")
    target = expected_revision - 1 if target_revision is None else target_revision
    if type(target) is not int or target < 0 or target >= expected_revision:
        raise DocumentValidationError(f"invalid target undo revision: {target}")
    return target, compute_entry_digest(
        {
            "action": "undo",
            "source_sha256": expected_source_sha256,
            "expected_revision": expected_revision,
            "target_revision": target,
            "acknowledge_nonundoable": acknowledge_nonundoable,
        }
    )


def build_corrections(
    edits: list[dict[str, object] | RecordingEntryEdit],
    entries_by_id: dict[str, RecordingEntry],
    existing_corrections: dict[str, dict[str, object]],
    mutation_id: str,
) -> tuple[dict[str, dict[str, object]], dict[str, object]]:
    """Build a validated correction candidate without modifying prior snapshots."""
    new_corrections = dict(existing_corrections)
    changes_detail: dict[str, object] = {}

    for raw_edit in edits:
        edit = (
            raw_edit
            if isinstance(raw_edit, RecordingEntryEdit)
            else RecordingEntryEdit.from_dict(raw_edit)
        )

        # Only an explicit note addition may introduce a new anchor.
        edit = RecordingEntryEdit.from_dict(edit.to_dict())
        if len(edit.text.encode("utf-8")) > 64 * 1024:
            raise DocumentCapacityError("entry text exceeds limit")
        if edit.entry_id not in entries_by_id and edit.entry_type != "note":
            raise DocumentValidationError("unknown edit anchor")
        if (
            edit.entry_id not in entries_by_id
            or entries_by_id[edit.entry_id].is_sidecar_addition
        ):
            note_id = edit.entry_id or f"sidecar_note_{mutation_id}"
            before_info = new_corrections.get(note_id, {})
            if edit.entry_type not in (None, "note"):
                raise DocumentValidationError("only explicit notes may be added")
            if (
                note_id in entries_by_id
                and edit.expected_digest != entries_by_id[note_id].source_digest
            ):
                raise DocumentConflictError("missing or stale note anchor digest")
            corr_entry = {
                "entry_id": note_id,
                "line_index": -1,
                "source_digest": "",
                "entry_type": "note",
                "original_text": "",
                "is_sidecar_addition": True,
                "source": "sidecar",
                "elapsed": 0.0,
                "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "tag": "NOTE",
                "speaker": None,
                **before_info,
                "text": edit.text,
                "is_deleted": edit.is_deleted,
            }
            for field in ("source", "elapsed", "timestamp", "tag", "speaker"):
                value = getattr(edit, field)
                if value is not None:
                    corr_entry[field] = value
            new_corrections[note_id] = corr_entry
            changes_detail[note_id] = {
                "before": before_info,
                "after": dict(corr_entry),
            }
            continue

        entry = entries_by_id[edit.entry_id]
        if edit.expected_digest != entry.source_digest:
            raise DocumentConflictError(
                f"anchor digest mismatch for {edit.entry_id}: "
                f"expected {edit.expected_digest}, "
                f"current {entry.source_digest}"
            )

        before_info = new_corrections.get(
            entry.entry_id,
            {
                "line_index": entry.line_index,
                "source_digest": entry.source_digest,
                "text": entry.text,
                "is_deleted": entry.is_deleted,
            },
        )
        corr_entry = {
            "line_index": entry.line_index,
            "source_digest": entry.source_digest,
            "text": edit.text,
            "is_deleted": edit.is_deleted,
            "entry_type": entry.entry_type,
            "source": entry.source,
            "elapsed": entry.elapsed,
            "timestamp": entry.timestamp,
            "speaker": entry.speaker,
            "annotation_id": entry.annotation_id,
            "tag": entry.tag,
        }
        new_corrections[entry.entry_id] = corr_entry
        changes_detail[entry.entry_id] = {
            "before": before_info,
            "after": dict(corr_entry),
        }
    return new_corrections, changes_detail
