"""Canonical archive snapshot including selected authority and durable human text."""

from __future__ import annotations

import json
import re
from dataclasses import replace
from pathlib import Path

from .recording_document import compute_entry_digest
from .recording_document_history import state_at
from .recording_document_mutations import build_corrections, require_guards
from .recording_document_projection import project_recording_document
from .recording_document_snapshot import RecordingJobSnapshot
from .recording_human_drafts import _receipt_digest, _require_binding, read_draft
from .session_layout import SPEAKER_OPS


def action_item_rows(text: str) -> list[tuple[str, bool]]:
    """Read ``(task, done)`` rows from the selected summary's task section only."""
    match = re.search(r"(?ms)^## Action Items\n(.*?)(?=^## |\n---\n|\Z)", text)
    return (
        [
            (
                re.sub(r"^- \[[ xX]\]\s*", "", line.strip()).strip(),
                line.strip()[3] in "xX",
            )
            for line in match[1].splitlines()
            if re.match(r"^- \[[ xX]\]", line.strip())
        ]
        if match
        else []
    )


def action_items(text: str) -> list[str]:
    """Read the selected summary's reviewed/generated task section only."""
    return [task for task, _done in action_item_rows(text)]


def action_items_done(text: str) -> list[int]:
    """Indices into :func:`action_items` whose task is checked ``- [x]``."""
    return [i for i, (_task, done) in enumerate(action_item_rows(text)) if done]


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
    result = replace(
        doc, entries=list(doc.entries), document_version=max(doc.document_version, 3)
    )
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
    else:
        from .summary_compose import compose_human_summary, summary_body

        parent = doc.summary_text or ""
        payload = draft["payload"]
        # The same composer publishes the sealed child, so an export taken
        # before blur is byte-identical to one taken after.
        if draft["kind"] == "summary":
            result.summary_text = compose_human_summary(parent, payload["text"])
        else:
            result.summary_text = compose_human_summary(
                parent,
                summary_body(parent),
                payload["tasks"],
                done=payload.get("done"),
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
        return effective_snapshot_for_document(doc, session)


def effective_snapshot_for_document(
    doc, session, *, phone_result_speaker_evidence: dict | None = None
):
    """Build the same immutable snapshot while the caller owns the session lock."""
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
    before_resolved = result["effective_transcript"]
    before_projection_digest = result["projection_digest"]
    _resolve_archive_transcript(
        doc,
        session,
        result,
        phone_result_speaker_evidence=phone_result_speaker_evidence,
    )
    if (
        doc.summary_selection
        and (
            result["effective_transcript"] != before_resolved
            or result["projection_digest"] != before_projection_digest
        )
        and result.get("archive_export_unavailable") is None
    ):
        try:
            from .recording_live_publication import _summary_saw

            if not _summary_saw(
                doc.summary_selection,
                session,
                result,
                resolved_transcript=result["effective_transcript"],
            ):
                result["selected_summary_stale"] = True
        except Exception:
            result["selected_summary_stale"] = True
    receipt = doc.voice_evidence.get("poststop_reconciliation")
    if receipt is not None:
        result["poststop_reconciliation"] = receipt
    return RecordingJobSnapshot(
        json.dumps(result, sort_keys=True, separators=(",", ":")).encode()
    )


def _resolve_archive_transcript(
    doc, session, result, *, phone_result_speaker_evidence: dict | None = None
):
    """Resolve the canonical speaker view without applying currency checks."""
    from .live_speaker_changes import active_ops, canonicalizer
    from .live_speaker_fold import fold_active
    from .live_speaker_journal_reads import JournalUnavailable, read_journal_strict
    from .live_speaker_labels import (
        speaker_entries,
        validate_op,
    )
    from .live_transcript_projection import project_document
    from .mic_speaker_defaults import (
        is_generic_speaker_name,
        read_session_mic_speaker_default_identity,
    )
    from .recording_document_projection import project_events

    session = Path(session)
    path = SPEAKER_OPS.at(session)
    configured_identity = read_session_mic_speaker_default_identity(session)
    try:
        ops, raw, journal_exists = read_journal_strict(path, validate_op)
    except JournalUnavailable:
        # Snapshot readers may still display the immutable document, but a
        # summary admission or currency proof must reject this partial view.
        result["archive_export_unavailable"] = "speaker_journal_invalid"
        if result.get("selected_summary_version_id"):
            result["selected_summary_stale"] = True
        return
    if not ops and configured_identity is None:
        return
    from .recording_document import compute_digest

    if journal_exists:
        result["archive_journal_digest"] = compute_digest(raw)
        result["projection_digest"] = compute_entry_digest(
            {
                "document_projection_digest": result["projection_digest"],
                "archive_journal_digest": result["archive_journal_digest"],
            }
        )
    if configured_identity is not None:
        result["projection_digest"] = compute_entry_digest(
            {
                "projection_digest": result["projection_digest"],
                "configured_mic_default": configured_identity,
            }
        )
    source_defaults = {"mic": configured_identity} if configured_identity else None
    projected = project_events(
        [
            {"type": "transcript", "_source_entry_digest": e.source_digest}
            for e in doc.entries
            if e.entry_type == "transcript"
        ],
        result,
    )
    protected = {
        event["_source_entry_digest"]
        for event in projected
        if event.get("_human_voice_override")
    }
    automatic_voice_entries = {
        event["_source_entry_digest"]
        for event in projected
        if event.get("speaker_auto") is True
        and isinstance(event.get("speaker"), str)
        and not is_generic_speaker_name(event["speaker"])
    }
    by_id = {e.entry_id: e for e in doc.entries}
    ops = [
        op
        for op in ops
        if op.get("op") != "split"
        or by_id.get(op.get("entry_id")) is None
        or by_id[op["entry_id"]].source_digest not in protected
    ]
    working = replace(
        doc,
        entries=[replace(e, words=None) if e.is_modified else e for e in doc.entries],
    )
    transcript = project_document(working, ops, source_default_names=source_defaults)
    active = active_ops(ops)
    state, fold_run = fold_active(
        active,
        canonicalizer(active),
        speaker_entries(working.entries),
        resumable=True,
        source_default_names=source_defaults,
    )
    values = {entry["entry_id"]: entry for entry in result["entries"]}
    resolved = []
    result_speaker_evidence = {}
    for line in transcript.lines:
        parent_id = transcript.parents[line.entry_id]
        parent = values[parent_id]
        entry = {
            **parent,
            "entry_id": line.entry_id,
            "text": line.text,
            "elapsed": line.elapsed,
        }
        if line.entry_id != parent_id:
            entry["parent_entry_id"] = parent_id
        info = state.speakers.get(transcript.speakers[line.entry_id], {})
        source_attributed = (
            line.entry_id in fold_run.detected_entries
            or line.entry_id in fold_run.human_assigned
            or line.entry_id in fold_run.following_protected
            or line.entry_id in state.human_entries
            or parent_id in state.human_entries
        )
        result_speaker_evidence[line.entry_id] = {
            "speaker_identity": (
                transcript.speakers[line.entry_id]
                if source_attributed and transcript.speakers[line.entry_id] != "unknown"
                else None
            ),
            "human_confirmed": source_attributed and info.get("human") is True,
            "confirmed_name": (
                info.get("name")
                if source_attributed and info.get("human") is True
                else None
            ),
        }
        known = info.get("configured") is True or not (
            info.get("default") or info.get("placeholder") or info.get("provisional")
        )
        source_digest = parent["source_digest"]
        configured_human = info.get("configured") is True and (
            info.get("human") is True or line.entry_id in state.human_entries
        )
        if (
            source_digest not in protected
            and info.get("name")
            and known
            and (
                info.get("configured") is not True
                or source_digest not in automatic_voice_entries
                or configured_human
            )
        ):
            entry["speaker"] = info["name"]
            if line.entry_id != parent_id:
                entry["speaker_auto"] = not (
                    info.get("human") or line.entry_id in state.human_entries
                )
            if info.get("configured") is True:
                if configured_human:
                    if line.entry_id != parent_id:
                        entry["speaker_auto"] = False
                    else:
                        entry.pop("speaker_auto", None)
                else:
                    entry["speaker_auto"] = True
        elif (
            info.get("configured") is True and source_digest in automatic_voice_entries
        ):
            entry["speaker_auto"] = True
        resolved.append(entry)

    original_transcript = result["effective_transcript"]
    protected_parent_ids = {
        entry["entry_id"]
        for entry in result["entries"]
        if entry.get("source_digest") in protected
    }
    preserved: dict[str, list[dict]] = {}
    for entry in original_transcript:
        parent_id = entry.get("parent_entry_id")
        if parent_id in protected_parent_ids and "parent_source_digest" in entry:
            preserved.setdefault(parent_id, []).append(entry)
    if preserved:
        restored: list[dict] = []
        emitted: set[str] = set()
        for entry in resolved:
            parent_id = entry.get("parent_entry_id", entry["entry_id"])
            if parent_id in preserved:
                if parent_id not in emitted:
                    restored.extend(preserved[parent_id])
                    emitted.add(parent_id)
            else:
                restored.append(entry)
        resolved = restored

    if resolved != original_transcript:
        result["effective_transcript"] = resolved

    if phone_result_speaker_evidence is not None:
        for entry in result["effective_transcript"]:
            entry_id = entry.get("entry_id")
            if isinstance(entry_id, str):
                phone_result_speaker_evidence[entry_id] = result_speaker_evidence.get(
                    entry_id,
                    {
                        "speaker_identity": None,
                        "human_confirmed": False,
                        "confirmed_name": None,
                    },
                )


# Identity and guard fields of a job snapshot that may cross the bridge.
SNAPSHOT_WIRE_FIELDS = (
    "recording_id",
    "revision",
    "source_digest",
    "projection_digest",
    "input_digest",
    "mapping_digest",
    "selected_summary_version_id",
    "selected_summary_input_digest",
    "selected_summary_stale",
)


def snapshot_wire_identity(snapshot) -> dict:
    """Return a job snapshot's bounded identity for the bridge.

    The transcript body grows with recording length and would exceed the wire
    frame budget for an ordinary call; clients only compare these guards, and
    jobs read the full snapshot inside Python.
    """
    value = snapshot.to_dict()
    return {key: value[key] for key in SNAPSHOT_WIRE_FIELDS if key in value}


def document_page_payload(
    doc, effective, human_draft, *, state, entry_enrichment=None, **page
):
    """Budget one DTO page with frozen speaker labels and draft identity."""
    from .live_speaker_split import MAX_SUB_ENTRIES
    from .recording_document import budget_document_response_payload

    # Keep the revisioned document rows as the editable source of identity,
    # text and audio seek evidence. Effective rows are display-only and may
    # have child IDs after a speaker split, so fold them back under their
    # original parent entry before they cross the bridge.
    effective_value = effective.to_dict()
    effective_rows = effective_value.get("effective_transcript", [])
    effective_by_parent: dict[str, list[dict]] = {}
    for row in effective_rows:
        entry_id = row.get("entry_id")
        parent_id = row.get("parent_entry_id", entry_id)
        if isinstance(entry_id, str) and isinstance(parent_id, str):
            effective_by_parent.setdefault(parent_id, []).append(row)

    def speaker_name(row: dict) -> str | None:
        value = row.get("speaker")
        return value if isinstance(value, str) and value.strip() else None

    def enrich_entry(entry):
        extra = {}
        if entry.get("entry_type") == "transcript":
            rows = [
                row
                for row in effective_by_parent.get(entry.get("entry_id"), [])
                if row.get("source_digest") == entry.get("source_digest")
            ]
            if rows:
                extra["effective_speaker_resolved"] = True
                if len(rows) == 1 and rows[0].get("entry_id") == entry.get("entry_id"):
                    extra["effective_speaker"] = speaker_name(rows[0])
                elif (
                    len(rows) <= MAX_SUB_ENTRIES
                    and all(
                        isinstance(r.get("text"), str) and r["text"].strip()
                        for r in rows
                    )
                    and any(speaker_name(row) is not None for row in rows)
                ):
                    extra["effective_speaker_parts"] = [
                        {
                            "speaker": speaker_name(row),
                            "text": row["text"],
                        }
                        for row in rows
                    ]

        if entry_enrichment is not None:
            audio = entry_enrichment(dict(entry))
            if audio is not None:
                extra.update(audio)
        return extra or None

    response = budget_document_response_payload(
        doc=doc,
        state_str=state.value if hasattr(state, "value") else str(state),
        entry_enrichment=enrich_entry,
        **page,
    )
    response["projection_digest"] = effective.projection_digest
    response["input_digest"] = effective.input_digest
    response["selected_summary_stale"] = bool(
        effective_value.get("selected_summary_stale", False)
    )
    if human_draft is not None:
        response["human_draft"] = {
            key: value for key, value in human_draft.items() if key != "payload"
        }
    return response
