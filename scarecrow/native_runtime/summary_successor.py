"""Build a new immutable admission after the pipeline's speaker stage."""

from __future__ import annotations

import json

from scarecrow.recording_document import (
    DocumentRevisionConflictError,
    DocumentSourceConflictError,
)
from scarecrow.recording_document_history import apply_delta, state_at
from scarecrow.recording_document_projection import VOICE_KEY
from scarecrow.summarizer.attempt_lease import RETRY_SUFFIX
from scarecrow.summarizer.backends import SummaryJob
from scarecrow.summarizer.generation import GenerationAdmission
from scarecrow.summarizer.generation_inputs import _admit_generation
from scarecrow.summarizer.requests import canonical, digest
from scarecrow.summarizer.stored_snapshot import expand_snapshot


def _same_except_speaker(before: list[dict], after: list[dict]) -> bool:
    if len(before) != len(after):
        return False
    for left, right in zip(before, after, strict=True):
        if {k: v for k, v in left.items() if k != "speaker"} != {
            k: v for k, v in right.items() if k != "speaker"
        }:
            return False
    return True


def _review_actions_after(doc, revision: int):
    """Prove every post-admission revision is a retained speaker-review mutation."""
    if revision == doc.revision:
        return []
    if revision > doc.revision or revision < doc.base_revision:
        return None
    rows = [row for row in doc.history if row.revision > revision]
    if len(rows) != doc.revision - revision or [row.revision for row in rows] != list(
        range(revision + 1, doc.revision + 1)
    ):
        return None
    return (
        rows
        if {row.action for row in rows} <= {"speaker_split", "assign_voice"}
        else None
    )


def _voice_decisions(corrections: dict):
    """Extract validated assignment and entry decisions from one history state."""
    wrapper = corrections.get(VOICE_KEY, {})
    value = wrapper.get("value", {}) if isinstance(wrapper, dict) else {}
    assignments = value.get("assignments", {}) if isinstance(value, dict) else None
    entries = value.get("entries", {}) if isinstance(value, dict) else None
    if not isinstance(assignments, dict) or not isinstance(entries, dict):
        return None
    return assignments, entries


def _changed_keys(before: dict, after: dict) -> set[str]:
    """Return keys whose values or presence changed between history states."""
    return {
        key
        for key in before.keys() | after.keys()
        if key not in before or key not in after or before[key] != after[key]
    }


def _is_legacy_unknown_mapping(key: str, decision: object) -> bool:
    """Accept a new legacy display name without treating it as reviewed scope."""
    try:
        run_id, _segment, source, _cluster = json.loads(key)
    except (TypeError, ValueError):
        return False
    return (
        run_id is None
        and source == "unknown"
        and isinstance(decision, dict)
        and decision.get("provenance") == "legacy_unknown"
    )


def _is_reviewed_assignment(key: str, decision: object, doc) -> bool:
    """Bind one changed cluster mapping to its exact retained human decision."""
    try:
        scope = json.loads(key)
    except (TypeError, ValueError):
        return False
    if (
        not isinstance(scope, list)
        or len(scope) != 4
        or not isinstance(decision, dict)
        or decision.get("action") != "assign_voice"
        or decision.get("provenance") != "human"
        or decision.get("entry_id") is not None
        or not isinstance(decision.get("name"), str)
        or not decision["name"].strip()
        or [
            decision.get("run_id"),
            decision.get("segment_id"),
            decision.get("source"),
            decision.get("cluster_label"),
        ]
        != scope
    ):
        return False
    run_id, segment_id, source, cluster_label = scope
    return any(
        entry.entry_type == "transcript"
        and not entry.is_deleted
        and entry.membership_proven
        and entry.run_id == run_id
        and entry.segment_id == segment_id
        and entry.source == source
        and entry.cluster_label == cluster_label
        for entry in doc.entries
    )


def _is_reviewed_entry_override(entry_id: str, decision: object, doc) -> bool:
    """Bind one changed entry override to the transcript entry it names."""
    if (
        not isinstance(decision, dict)
        or decision.get("action") != "assign_voice"
        or decision.get("provenance") != "human"
        or decision.get("entry_id") != entry_id
        or not isinstance(decision.get("name"), str)
        or not decision["name"].strip()
    ):
        return False
    entry = next((row for row in doc.entries if row.entry_id == entry_id), None)
    return bool(
        entry is not None
        and entry.entry_type == "transcript"
        and entry.run_id == decision.get("run_id")
        and entry.segment_id == decision.get("segment_id")
        and entry.source == decision.get("source")
    )


def _reviewed_voice_changes(doc, revision: int, rows):
    """Return only mapping keys directly changed by retained assign_voice rows."""
    try:
        state = state_at(
            doc.history_checkpoint, doc.base_revision, doc.history, revision
        )
        assignment_keys: set[str] = set()
        entry_ids: set[str] = set()
        for row in rows:
            updated = apply_delta(state, row.details["delta"])
            before = _voice_decisions(state)
            after = _voice_decisions(updated)
            if before is None or after is None:
                return None
            assignment_changes = _changed_keys(before[0], after[0])
            entry_changes = _changed_keys(before[1], after[1])
            if row.action != "assign_voice":
                if assignment_changes or entry_changes:
                    return None
            else:
                if len(assignment_changes) > 1 or any(
                    not _is_reviewed_assignment(key, after[0].get(key), doc)
                    for key in assignment_changes
                ):
                    return None
                if any(
                    not _is_reviewed_entry_override(key, after[1].get(key), doc)
                    for key in entry_changes
                ):
                    return None
                assignment_keys.update(assignment_changes)
                entry_ids.update(entry_changes)
            state = updated
        return assignment_keys, entry_ids
    except Exception:
        return None


def _mapping_changes_are_reviewed(
    previous: dict, current: dict, rows, doc, admission_revision: int
) -> bool:
    old_map = previous.get("effective_mapping", {})
    new_map = current.get("effective_mapping", {})
    old_entries = previous.get("entry_voice_overrides", {})
    new_entries = current.get("entry_voice_overrides", {})
    if old_map == new_map and old_entries == new_entries:
        return True
    if (
        not isinstance(old_map, dict)
        or not isinstance(new_map, dict)
        or not isinstance(old_entries, dict)
        or not isinstance(new_entries, dict)
        or not old_map.keys() <= new_map.keys()
        or not old_entries.keys() <= new_entries.keys()
    ):
        return False
    reviewed = _reviewed_voice_changes(doc, admission_revision, rows)
    if reviewed is None:
        return False
    assignment_keys, entry_ids = reviewed
    changed_mapping_keys = _changed_keys(old_map, new_map)
    changed_entry_ids = _changed_keys(old_entries, new_entries)
    if any(
        key not in assignment_keys
        and (key in old_map or not _is_legacy_unknown_mapping(key, new_map[key]))
        for key in changed_mapping_keys
    ):
        return False
    return changed_entry_ids <= entry_ids


def _speaker_projection_ranges(entries: list[dict], rows: list[dict]):
    """Validate projected split children against exact source parents."""
    parents = {row["entry_id"]: row for row in entries}
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        parent_id = row.get("parent_entry_id", row.get("entry_id"))
        if not isinstance(parent_id, str) or parent_id not in parents:
            return None
        grouped.setdefault(parent_id, []).append(row)
    ranges = {}
    for parent_id, parts in grouped.items():
        parent = parents[parent_id]
        original = parent.get("original_text")
        if (
            parent.get("entry_type") != "transcript"
            or parent.get("is_deleted")
            or not isinstance(original, str)
        ):
            return None
        if len(parts) == 1 and parts[0].get("entry_id") == parent_id:
            part = parts[0]
            if {k: v for k, v in part.items() if k != "speaker"} != {
                k: v for k, v in parent.items() if k != "speaker"
            }:
                return None
            ranges[parent_id] = ((0, len(original)),)
            continue
        cursor = 0
        actual = []
        if not 1 <= len(parts) <= 2:
            return None
        for index, part in enumerate(parts, start=1):
            start, end = part.get("source_start"), part.get("source_end")
            if (
                part.get("parent_entry_id") != parent_id
                or part.get("parent_source_digest") != parent.get("source_digest")
                or part.get("entry_id") != f"{parent_id}~human-{index}"
                or type(start) is not int
                or type(end) is not int
                or start != cursor
                or end <= start
                or end > len(original)
                or part.get("text") != original[start:end]
                or part.get("original_text") != part.get("text")
                or not isinstance(part.get("speaker"), str)
                or {
                    k: v
                    for k, v in part.items()
                    if k
                    not in {
                        "entry_id",
                        "parent_entry_id",
                        "parent_source_digest",
                        "source_start",
                        "source_end",
                        "text",
                        "original_text",
                        "speaker",
                    }
                }
                != {
                    k: v
                    for k, v in parent.items()
                    if k not in {"speaker", "entry_id", "text", "original_text"}
                }
            ):
                return None
            actual.append((start, end))
            cursor = end
        if cursor != len(original):
            return None
        ranges[parent_id] = tuple(actual)
    return ranges


def _speaker_transcript_change_is_reviewed(
    previous: dict, current: dict, actions: list[str]
) -> bool:
    old = _speaker_projection_ranges(
        previous.get("entries", []), previous.get("effective_transcript", [])
    )
    new = _speaker_projection_ranges(
        current.get("entries", []), current.get("effective_transcript", [])
    )
    if old is None or new is None or old.keys() != new.keys():
        return False
    return old == new or "speaker_split" in actions


def finalize_speaker_admission(store, session: str, admission: GenerationAdmission):
    """Re-admit changed speaker labels after verifying the pinned document.

    Only additive, unscoped legacy names created by speaker review are accepted
    as stage drift. Transcript text, annotation, visibility, source, revision,
    and all previously effective mappings remain guarded.
    """
    from scarecrow.recording_effective_snapshot import effective_snapshot_for_document

    value = admission.to_dict()
    recording_id = value["recording_id"]
    if session != recording_id:
        raise ValueError("summary_admission_session_mismatch")
    with store.trash_fence.acquire(recording_id) as permit:
        address = store.validate_address(recording_id)
        with store.session_lock(recording_id):
            doc = store.load_document(recording_id)
            if value.get("expected_revision") != value.get("snapshot", {}).get(
                "revision"
            ):
                raise DocumentRevisionConflictError(
                    "summary admission revision does not match its snapshot"
                )
            if doc.source_sha256 != value["snapshot"]["source_digest"]:
                raise DocumentSourceConflictError(
                    "summary source changed after speaker review"
                )
            review_rows = _review_actions_after(doc, value["expected_revision"])
            if review_rows is None:
                raise DocumentRevisionConflictError(
                    "unrelated or unretained change after summary admission"
                )
            actions = [row.action for row in review_rows]
            current = effective_snapshot_for_document(doc, address).to_dict()
            old = expand_snapshot(value["snapshot"])
            if (
                not _mapping_changes_are_reviewed(
                    old,
                    current,
                    review_rows,
                    doc,
                    value["expected_revision"],
                )
                or not _same_except_speaker(
                    old.get("entries", []), current.get("entries", [])
                )
                or old.get("annotations") != current.get("annotations")
                or old.get("visibility") != current.get("visibility")
                or old.get("source_digest") != current.get("source_digest")
                or old.get("checkpoint") != current.get("checkpoint")
                or old.get("voice_evidence_digest")
                != current.get("voice_evidence_digest")
                or old.get("archive_journal_digest")
                != current.get("archive_journal_digest")
                or old.get("archive_export_unavailable")
                != current.get("archive_export_unavailable")
                or current.get("archive_export_unavailable") is not None
                or not _speaker_transcript_change_is_reviewed(old, current, actions)
                or old.get("participant_metadata_digest")
                != current.get("participant_metadata_digest")
            ):
                raise ValueError("summary_input_changed_after_speaker_review")
            if current["input_digest"] == old["input_digest"]:
                return admission

            from scarecrow.summarizer.versions import _read_regular

            checkpoint = json.loads(_read_regular(address / ".native-pipeline.json"))
            retry_match = RETRY_SUFFIX.search(value["admission_id"])
            original_id = (
                value["admission_id"][: retry_match.start()]
                if retry_match
                else value["admission_id"]
            )
            if retry_match and int(retry_match.group(1)) < 1:
                raise ValueError("summary_admission_checkpoint_changed")
            checkpoint_ref = checkpoint.get("admission")
            checkpoint_id = (
                checkpoint_ref.get("admission_id")
                if isinstance(checkpoint_ref, dict)
                else None
            )
            if checkpoint_id != original_id:
                raise ValueError("summary_admission_checkpoint_changed")
            from scarecrow.native_runtime.summary_admission import load_admission

            checkpoint_admission = load_admission(store, recording_id, checkpoint_ref)
            candidate_value = {**value, "admission_id": checkpoint_id}
            if canonical(candidate_value) != checkpoint_admission.canonical_json:
                raise ValueError("summary_admission_checkpoint_changed")
            if not {"diarize", "speaker_review"} <= set(
                checkpoint.get("completed", [])
            ) or {"summarize", "review"} & set(checkpoint.get("completed", [])):
                raise ValueError("speaker_review_not_checkpointed")

            spec = value.get("rich_transcript", {})
            if spec.get("connected_sources"):
                if "rich_context" not in value:
                    raise ValueError("frozen_rich_context_unavailable")
                rich_context = value["rich_context"]
            else:
                rich_context = value.get("rich_context", value.get("context", ""))
            admission_id = (
                "speaker-"
                + digest(canonical([value["admission_id"], current["input_digest"]]))[
                    :32
                ]
            )
            next_admission = _admit_generation(
                store,
                recording_id,
                current["revision"],
                job=SummaryJob.from_payload(value["job"]),
                admission_id=admission_id,
                context_budget=value["context_budget"],
                context=value.get("context", ""),
                task_guidance=value.get("task_guidance", ""),
                live_draft=value.get("live_draft", ""),
                template=value.get("template"),
                prior_context=value.get("prior_context"),
                citations=spec.get("mode") != "uncited",
                frozen_snapshot=effective_snapshot_for_document(doc, address),
                stable_key=spec.get("recording_key"),
                connected_sources=spec.get("connected_sources", ()),
                rich_context=rich_context,
            )
            permit.check_current()
            return next_admission
