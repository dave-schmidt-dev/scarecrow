"""Validate source-preserving speaker-review changes to summary inputs."""

from __future__ import annotations

import json

from scarecrow.recording_document_history import apply_delta, state_at
from scarecrow.recording_document_projection import VOICE_KEY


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
            if {
                k: v for k, v in part.items() if k not in {"speaker", "speaker_auto"}
            } != {
                k: v for k, v in parent.items() if k not in {"speaker", "speaker_auto"}
            }:
                return None
            ranges[parent_id] = ((0, len(original)),)
            continue
        if parts and all(
            "source_start" not in part and "source_end" not in part for part in parts
        ):
            live_shape = []
            for index, part in enumerate(parts, start=1):
                if (
                    len(parts) < 2
                    or part.get("parent_entry_id") != parent_id
                    or part.get("entry_id") != f"{parent_id}~{index}"
                    or part.get("source_digest") != parent.get("source_digest")
                    or not isinstance(part.get("text"), str)
                    or not part["text"].strip()
                    or {
                        k: v
                        for k, v in part.items()
                        if k
                        not in {
                            "entry_id",
                            "parent_entry_id",
                            "text",
                            "elapsed",
                            "speaker",
                            "speaker_auto",
                        }
                    }
                    != {
                        k: v
                        for k, v in parent.items()
                        if k
                        not in {
                            "entry_id",
                            "text",
                            "elapsed",
                            "speaker",
                            "speaker_auto",
                        }
                    }
                ):
                    return None
                live_shape.append((part["entry_id"], part["text"], part["elapsed"]))
            ranges[parent_id] = ("live", tuple(live_shape))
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
                        "speaker_auto",
                    }
                }
                != {
                    k: v
                    for k, v in parent.items()
                    if k
                    not in {
                        "speaker",
                        "speaker_auto",
                        "entry_id",
                        "text",
                        "original_text",
                    }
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
    # Frozen live rows may include automatic microphone speaker provenance.
    # Unchanged rows need no projection; the caller still checks source drift.
    if previous.get("effective_transcript", []) == current.get(
        "effective_transcript", []
    ):
        return True

    def speaker_neutral(rows):
        return [
            {
                key: value
                for key, value in row.items()
                if key not in {"speaker", "speaker_auto"}
            }
            for row in rows
        ]

    old_rows = previous.get("effective_transcript", [])
    new_rows = current.get("effective_transcript", [])
    if speaker_neutral(old_rows) == speaker_neutral(new_rows):
        return "assign_voice" in actions
    old = _speaker_projection_ranges(previous.get("entries", []), old_rows)
    new = _speaker_projection_ranges(current.get("entries", []), new_rows)
    if old is None or new is None or old.keys() != new.keys():
        return False
    return (old == new and "assign_voice" in actions) or (
        old != new and "speaker_split" in actions
    )


def speaker_review_inputs_preserved(previous, current, doc, revision, rows) -> bool:
    """Check that post-admission drift is limited to retained speaker review."""
    actions = [row.action for row in rows]
    return not (
        not _mapping_changes_are_reviewed(previous, current, rows, doc, revision)
        or not _same_except_speaker(
            previous.get("entries", []), current.get("entries", [])
        )
        or previous.get("annotations") != current.get("annotations")
        or previous.get("visibility") != current.get("visibility")
        or previous.get("source_digest") != current.get("source_digest")
        or previous.get("checkpoint") != current.get("checkpoint")
        or previous.get("voice_evidence_digest") != current.get("voice_evidence_digest")
        or previous.get("archive_journal_digest")
        != current.get("archive_journal_digest")
        or previous.get("archive_export_unavailable")
        != current.get("archive_export_unavailable")
        or current.get("archive_export_unavailable") is not None
        or not _speaker_transcript_change_is_reviewed(previous, current, actions)
        or previous.get("participant_metadata_digest")
        != current.get("participant_metadata_digest")
    )
