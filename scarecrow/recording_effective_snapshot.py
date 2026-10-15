"""Canonical archive snapshot including selected authority and durable human text."""

from __future__ import annotations

import json
import re
from dataclasses import replace

from .recording_document import compute_entry_digest
from .recording_document_history import state_at
from .recording_document_mutations import build_corrections, require_guards
from .recording_document_projection import project_recording_document
from .recording_document_snapshot import RecordingJobSnapshot
from .recording_human_drafts import _receipt_digest, _require_binding, read_draft


def action_items(text: str) -> list[str]:
    """Read the selected summary's reviewed/generated task section only."""
    match = re.search(r"(?ms)^## Action Items\n(.*?)(?=^## |\n---\n|\Z)", text)
    return (
        [
            re.sub(r"^- \[[ xX]\]\s*", "", line.strip()).strip()
            for line in match[1].splitlines()
            if re.match(r"^- \[[ xX]\]", line.strip())
        ]
        if match
        else []
    )


def overlay_document(doc, session):
    """Detach and project durable text; source anchors survive unsupported timing."""
    draft = read_draft(session)
    if not draft or draft["state"] in {"committed", "cancelled"}:
        return doc, draft
    from .recording_summary_selection import reconcile

    receipt = reconcile(doc, draft["intent_id"], _receipt_digest(draft))
    if receipt:
        return doc, {**draft, "state": "committed", "receipt": receipt.to_dict()}
    _require_binding(doc, draft, session)
    result = replace(doc, entries=list(doc.entries), document_version=3)
    if draft["kind"] == "transcript":
        corrections = state_at(
            doc.history_checkpoint, doc.base_revision, doc.history, doc.revision
        )
        corrections, _ = build_corrections(
            draft["payload"]["edits"],
            {e.entry_id: e for e in doc.entries},
            corrections,
            draft["intent_id"],
        )
        result.entries = [
            replace(
                e,
                text=corrections[e.entry_id]["text"],
                is_deleted=corrections[e.entry_id]["is_deleted"],
                is_modified=True,
            )
            if e.entry_id in corrections
            else e
            for e in doc.entries
        ]
    elif draft["kind"] == "summary":
        from .summarizer.footer import _split_summary_footer

        _, footer = _split_summary_footer(doc.summary_text or "")
        tasks = action_items(doc.summary_text or "")
        from .task_review import reviewed_tasks_text

        result.summary_text = (
            reviewed_tasks_text(draft["payload"]["text"], tasks).rstrip() + footer
        )
    else:
        from .task_review import reviewed_tasks_text

        result.summary_text = reviewed_tasks_text(
            doc.summary_text or "", draft["payload"]["tasks"]
        )
    return result, draft


def effective_snapshot(
    store, recording_id, expected_revision, *, expected_source_sha256=None
):
    """Freeze one guarded authority for export, native reads and later reports."""
    session = store.validate_address(recording_id)
    with store._lock_session(session):
        doc = store.load_document(recording_id)
        require_guards(
            doc, expected_revision, expected_source_sha256 or doc.source_sha256
        )
        doc, draft = overlay_document(doc, session)
        result = project_recording_document(doc)
        result.update(
            summary_text=doc.summary_text or "",
            tasks=action_items(doc.summary_text or ""),
        )
        result["human_draft"] = draft
        result["text_edit_mapping"] = {
            e.entry_id: {
                "source_digest": e.source_digest,
                "original_text": e.original_text,
                "text": e.text,
                "alignment_supported": not e.is_modified,
            }
            for e in doc.entries
            if e.is_modified
        }
        if draft and draft["state"] in {"saved", "sealing"}:
            result["projection_digest"] = compute_entry_digest(
                {"projection": result["projection_digest"], "draft": draft}
            )
        return RecordingJobSnapshot(
            json.dumps(result, sort_keys=True, separators=(",", ":")).encode()
        )
