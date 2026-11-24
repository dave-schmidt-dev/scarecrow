"""Source-bound transcript and speaker projection for phone result pages."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from scarecrow.phone_import_source import phone_transcript_event_sources
from scarecrow.recording_document import (
    DocumentCapacityError,
    DocumentValidationError,
)
from scarecrow.recording_document_projection import scope_key

MAX_RESULT_LABELS = 20_000
MAX_IDENTIFIER_BYTES = 128


def _identifier(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise DocumentValidationError(f"invalid {field}")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise DocumentValidationError(f"invalid {field}") from exc
    if not 1 <= size <= MAX_IDENTIFIER_BYTES or any(
        ord(character) < 0x20 for character in value
    ):
        raise DocumentValidationError(f"invalid {field}")
    return value


def phone_transcript_event_ids(directory: Path, doc) -> dict[int, str]:
    """Map generated transcript source rows back to verified phone event IDs."""
    return {
        line_index: source.event_id
        for line_index, source in phone_transcript_event_sources(directory, doc).items()
    }


def _verified_membership_key(doc, parent) -> str | None:
    """Return the cluster scope only when archive provenance verified it."""
    if (
        parent is None
        or parent.membership_proven is not True
        or not isinstance(parent.run_id, str)
        or not parent.run_id
        or not isinstance(parent.segment_id, str)
        or not isinstance(parent.source, str)
        or not isinstance(parent.cluster_label, str)
        or not parent.cluster_label
    ):
        return None
    key = scope_key(
        parent.run_id, parent.segment_id, parent.source, parent.cluster_label
    )
    if parent.is_audio_import is True:
        return key
    voice_evidence = getattr(doc, "voice_evidence", {})
    reconciliation = (
        voice_evidence.get("poststop_reconciliation")
        if isinstance(voice_evidence, dict)
        else None
    )
    memberships = (
        reconciliation.get("memberships") if isinstance(reconciliation, dict) else None
    )
    if isinstance(memberships, dict) and memberships.get(parent.entry_id) == key:
        return key
    return None


def _confirmed_document_name(
    doc, row: dict, speaker: str, entries: dict, *, membership_key: str | None
) -> bool:
    """Return true only for an explicit, source-bound human naming decision."""
    entry_id = row.get("entry_id")
    parent_id = row.get("parent_entry_id", entry_id)
    if not isinstance(parent_id, str):
        return False
    override = doc.entry_voice_overrides.get(entry_id) or doc.entry_voice_overrides.get(
        parent_id
    )
    if (
        isinstance(override, dict)
        and override.get("provenance") == "human"
        and override.get("name") == speaker
    ):
        return True
    parent = entries.get(parent_id)
    if parent is not None and membership_key is not None:
        assignment = doc.voice_assignments.get(membership_key)
        if (
            isinstance(assignment, dict)
            and assignment.get("provenance") == "human"
            and assignment.get("name") == speaker
        ):
            return True
    if row.get("parent_entry_id"):
        from scarecrow.recording_document_split_metadata import (
            HUMAN_SPEAKER_SPLITS_KEY,
        )

        wrapper = doc.feature_metadata.get(HUMAN_SPEAKER_SPLITS_KEY, {})
        value = wrapper.get("value", {}) if isinstance(wrapper, dict) else {}
        split = (
            value.get("splits", {}).get(parent_id, {})
            if isinstance(value, dict)
            else {}
        )
        if isinstance(split, dict) and split.get("source_digest") == row.get(
            "parent_source_digest"
        ):
            return any(
                isinstance(part, dict)
                and part.get("start") == row.get("source_start")
                and part.get("end") == row.get("source_end")
                and part.get("speaker") == speaker
                for part in split.get("parts", [])
            )
    return False


def _local_speaker_id(
    session_id: str,
    row: dict,
    evidence: dict,
    *,
    membership_key: str | None,
) -> str | None:
    identity = evidence.get("speaker_identity")
    if isinstance(identity, str) and identity and identity != "unknown":
        key = identity
    elif (
        membership_key is not None
        and row.get("membership_proven") is True
        and isinstance(row.get("run_id"), str)
        and isinstance(row.get("segment_id"), str)
        and isinstance(row.get("source"), str)
        and isinstance(row.get("cluster_label"), str)
        and row["cluster_label"]
        and scope_key(
            row["run_id"],
            row["segment_id"],
            row["source"],
            row["cluster_label"],
        )
        == membership_key
    ):
        key = json.dumps(
            [row["run_id"], row["segment_id"], row["source"], row["cluster_label"]],
            separators=(",", ":"),
        )
    else:
        return None
    digest = hashlib.sha256(f"{session_id}\0{key}".encode()).hexdigest()
    return f"local_{digest[:24]}"


def labels(
    effective: dict,
    *,
    doc,
    session_id: str,
    phone_event_ids: dict[int, str],
    speaker_evidence: dict,
) -> list[list[str]]:
    """Project source-event labels while preserving human naming provenance."""
    rows = effective.get("effective_transcript")
    if not isinstance(rows, list) or len(rows) > MAX_RESULT_LABELS:
        raise DocumentCapacityError("effective transcript is too large for results")
    entries = {entry.entry_id: entry for entry in doc.entries}
    by_event: dict[str, set[tuple[str, str]]] = {}
    incomplete_events: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        effective_id = row.get("entry_id")
        parent_id = row.get("parent_entry_id", effective_id)
        if not isinstance(parent_id, str):
            continue
        parent = entries.get(parent_id)
        if parent is None or parent.entry_type != "transcript":
            continue
        phone_event_id = phone_event_ids.get(parent.line_index)
        if phone_event_id is None:
            continue
        membership_key = _verified_membership_key(doc, parent)
        raw_speaker = row.get("speaker")
        speaker = (
            raw_speaker.strip()
            if isinstance(raw_speaker, str) and raw_speaker.strip()
            else None
        )
        evidence = speaker_evidence.get(effective_id, {})
        if not isinstance(evidence, dict):
            evidence = {}
        confirmed_name = evidence.get("confirmed_name")
        confirmed = (
            speaker is not None
            and evidence.get("human_confirmed") is True
            and confirmed_name == speaker
        ) or (
            speaker is not None
            and _confirmed_document_name(
                doc, row, speaker, entries, membership_key=membership_key
            )
        )
        if confirmed:
            assert speaker is not None
            _identifier(speaker, "confirmed speaker name")
            label = ("confirmed", speaker)
        else:
            local_id = _local_speaker_id(
                session_id, row, evidence, membership_key=membership_key
            )
            if local_id is None:
                incomplete_events.add(phone_event_id)
                continue
            label = ("recording_local", local_id)
        by_event.setdefault(phone_event_id, set()).add(label)
    # A phone event can contain multiple Mac split parts. The current wire has
    # one label per phone event, so disagreement withdraws the whole-line label.
    return [
        [event_id, *next(iter(event_labels))]
        for event_id, event_labels in sorted(by_event.items())
        if len(event_labels) == 1 and event_id not in incomplete_events
    ]
