"""Atomic recording-wide speaker assignment and preview validation."""

from __future__ import annotations

from typing import TYPE_CHECKING

from scarecrow.mic_speaker_defaults import canonical_speaker_name
from scarecrow.recording_document import (
    DEFAULT_PAGE_BYTES,
    DocumentCapacityError,
    DocumentConflictError,
    DocumentReadOnlyError,
    DocumentValidationError,
    compute_entry_digest,
)
from scarecrow.recording_document_history import state_at
from scarecrow.recording_document_mutations import require_guards
from scarecrow.recording_document_projection import VOICE_KEY
from scarecrow.recording_document_split_metadata import HUMAN_SPEAKER_SPLITS_KEY
from scarecrow.recording_effective_snapshot import effective_snapshot_for_document
from scarecrow.recording_speaker_splits import (
    MixedClusterExclusionCache,
    cluster_is_mixed_excluded,
)
from scarecrow.recording_summary_selection import (
    metadata_correction,
    publish_metadata,
    reconcile,
    validate_mutation_id,
)

if TYPE_CHECKING:
    from scarecrow.recording_document_receipts import MutationReceipt

# Bridge compact preview / selection bounds
MAX_BULK_SELECTION_BYTES = DEFAULT_PAGE_BYTES // 2
MAX_BULK_PREVIEW_PAGE_SIZE = 50


def _entry_identity_counts(doc) -> tuple[dict[str, int], dict[int, int]]:
    entry_ids: dict[str, int] = {}
    line_indexes: dict[int, int] = {}
    for entry in doc.entries:
        entry_ids[entry.entry_id] = entry_ids.get(entry.entry_id, 0) + 1
        line_indexes[entry.line_index] = line_indexes.get(entry.line_index, 0) + 1
    return entry_ids, line_indexes


def _has_unique_entry_id(entry, entry_ids: dict[str, int]) -> bool:
    return entry_ids.get(entry.entry_id) == 1


def _has_exact_line_binding(
    entry, entry_ids: dict[str, int], line_indexes: dict[int, int]
) -> bool:
    """Require a canonical, unique transcript line anchor for legacy overrides."""
    return (
        type(entry.line_index) is int
        and entry.line_index >= 0
        and entry.entry_id == f"line_{entry.line_index}"
        and _has_unique_entry_id(entry, entry_ids)
        and line_indexes.get(entry.line_index) == 1
    )


def validate_bulk_speaker_items(
    doc,
    items: list[dict],
    effective_projection_digest: str,
    *,
    session_dir,
) -> list[dict]:
    """Validate explicit whole-line candidate entries against effective projection.

    Refuses split entries, mixed excluded lines, deleted or modified lines,
    ambiguous identities, or digest / content mismatches. Legacy rows may use
    only their unique canonical transcript-line anchor, never cluster fields.
    """
    if (
        not isinstance(effective_projection_digest, str)
        or len(effective_projection_digest) != 64
    ):
        raise DocumentValidationError("invalid frozen projection digest")
    if not isinstance(items, list) or not items:
        raise DocumentValidationError("bulk assignment requires non-empty items list")

    by_id = {e.entry_id: e for e in doc.entries}
    entry_ids, line_indexes = _entry_identity_counts(doc)
    split_meta = doc.feature_metadata.get(HUMAN_SPEAKER_SPLITS_KEY, {})
    split_val = split_meta.get("value", {}) if isinstance(split_meta, dict) else {}
    splits = split_val.get("splits", {}) if isinstance(split_val, dict) else {}

    validated = []
    seen = set()
    exclusion_cache = MixedClusterExclusionCache()

    for item in items:
        if not isinstance(item, dict):
            raise DocumentValidationError("invalid bulk assignment item")
        entry_id = item.get("entry_id")
        expected_digest = item.get("expected_digest")
        if set(item) - {"entry_id", "expected_digest"}:
            raise DocumentValidationError("unsupported bulk assignment item field")
        if not isinstance(entry_id, str) or not entry_id:
            raise DocumentValidationError("entry_id must be a non-empty string")
        if entry_id in seen:
            raise DocumentValidationError(f"duplicate entry_id: {entry_id}")
        seen.add(entry_id)

        entry = by_id.get(entry_id)
        if entry is None or entry.entry_type != "transcript":
            raise DocumentValidationError(
                f"entry {entry_id} is not an existing transcript row"
            )
        if not _has_unique_entry_id(entry, entry_ids):
            raise DocumentConflictError(f"entry {entry_id} is not a unique source line")
        if entry.is_deleted:
            raise DocumentConflictError(f"entry {entry_id} is deleted")
        if entry.is_modified or entry.text != entry.original_text:
            raise DocumentConflictError(f"entry {entry_id} has text modifications")
        if entry.source not in {"mic", "sys"}:
            raise DocumentConflictError(f"entry {entry_id} has unsupported source")
        if not entry.source_digest or len(entry.source_digest) != 64:
            raise DocumentValidationError(f"entry {entry_id} has invalid source digest")
        if not isinstance(expected_digest, str) or len(expected_digest) != 64:
            raise DocumentValidationError(
                f"entry {entry_id} has invalid expected source digest"
            )
        if expected_digest != entry.source_digest:
            raise DocumentConflictError(f"entry {entry_id} source digest mismatch")

        # Exclude split lines
        if entry_id in splits or "~" in entry_id:
            raise DocumentConflictError(f"entry {entry_id} has speaker split")

        # Legacy rows use only the exact, per-entry override path.
        if entry.membership_proven:
            if not entry.run_id or entry.segment_id is None or not entry.cluster_label:
                raise DocumentConflictError(
                    f"entry {entry_id} has incomplete speaker identity"
                )
        elif not _has_exact_line_binding(entry, entry_ids, line_indexes):
            raise DocumentConflictError(
                f"entry {entry_id} lacks proven membership or stable line identity"
            )

        # Exclude mixed clusters only when membership is proven.
        if (
            entry.membership_proven
            and entry.run_id
            and entry.cluster_label
            and cluster_is_mixed_excluded(
                session_dir,
                entry.run_id,
                entry.segment_id,
                entry.source,
                entry.cluster_label,
                cache=exclusion_cache,
            )
        ):
            raise DocumentConflictError(
                f"entry {entry_id} belongs to a mixed-excluded cluster"
            )

        validated.append(
            {
                "entry_id": entry.entry_id,
                "source_digest": entry.source_digest,
                "run_id": entry.run_id if entry.membership_proven else "unknown",
                "segment_id": (
                    str(entry.segment_id) if entry.membership_proven else "unknown"
                ),
                "source": entry.source,
                "cluster_label": (
                    entry.cluster_label if entry.membership_proven else "unknown"
                ),
            }
        )

    return validated


def preview_bulk_speaker_assignment(
    store,
    recording_id: str,
    *,
    expected_revision: int | None = None,
    expected_source_sha256: str | None = None,
    expected_projection_digest: str | None = None,
    speaker: str | None = None,
    page_cursor: int = 0,
    page_size: int = 50,
) -> dict:
    """Build a frozen preview bound to identity, revision and effective projection."""
    if type(page_cursor) is not int or page_cursor < 0:
        raise DocumentValidationError("preview cursor must be a non-negative integer")
    if type(page_size) is not int or not 1 <= page_size <= MAX_BULK_PREVIEW_PAGE_SIZE:
        raise DocumentValidationError("preview page size must be between 1 and 50")
    speaker_key = None
    if speaker is not None:
        speaker_key = canonical_speaker_name(speaker)
        if speaker_key is None:
            raise DocumentValidationError("invalid speaker filter")

    session_dir = store.validate_address(recording_id)
    with store.session_lock(recording_id):
        doc = store.load_document(recording_id)
        if expected_revision is not None and doc.revision != expected_revision:
            raise DocumentConflictError("recording revision changed")
        if (
            expected_source_sha256 is not None
            and doc.source_sha256 != expected_source_sha256
        ):
            raise DocumentConflictError("recording source sha256 changed")

        effective = effective_snapshot_for_document(doc, session_dir)
        if (
            expected_projection_digest is not None
            and effective.projection_digest != expected_projection_digest
        ):
            raise DocumentConflictError(
                "effective projection digest changed; reload required"
            )

        effective_value = effective.to_dict()
        if effective_value.get("archive_export_unavailable"):
            raise DocumentConflictError(
                "speaker evidence is unavailable; reload required"
            )
        effective_transcript = effective_value.get("effective_transcript")
        if not isinstance(effective_transcript, list):
            raise DocumentConflictError("effective speaker projection is unavailable")
        by_parent: dict[str, list[dict]] = {}
        for row in effective_transcript:
            entry_id = row.get("entry_id")
            parent_id = row.get("parent_entry_id", entry_id)
            if isinstance(entry_id, str) and isinstance(parent_id, str):
                by_parent.setdefault(parent_id, []).append(row)

        # Collect unmodified whole-line entries with verified effective identity.
        split_meta = doc.feature_metadata.get(HUMAN_SPEAKER_SPLITS_KEY, {})
        split_val = split_meta.get("value", {}) if isinstance(split_meta, dict) else {}
        splits = split_val.get("splits", {}) if isinstance(split_val, dict) else {}

        assignable_count = 0
        paged_items = []
        ineligible_identity_count = 0
        entry_ids, line_indexes = _entry_identity_counts(doc)
        exclusion_cache = MixedClusterExclusionCache()
        for e in doc.entries:
            rows = by_parent.get(e.entry_id, [])
            has_proven_scope = (
                e.membership_proven
                and _has_unique_entry_id(e, entry_ids)
                and e.run_id
                and e.segment_id is not None
                and e.cluster_label
            )
            has_exact_legacy_binding = _has_exact_line_binding(
                e, entry_ids, line_indexes
            )
            has_unchanged_source = (
                e.source in {"mic", "sys"}
                and isinstance(e.source_digest, str)
                and len(e.source_digest) == 64
                and not e.is_modified
                and e.text == e.original_text
            )
            if (
                e.entry_type == "transcript"
                and not e.is_deleted
                and not (
                    (has_proven_scope or has_exact_legacy_binding)
                    and has_unchanged_source
                )
            ):
                ineligible_identity_count += 1
            if (
                e.entry_type == "transcript"
                and not e.is_deleted
                and not e.is_modified
                and e.text == e.original_text
                and e.entry_id not in splits
                and "~" not in e.entry_id
                and len(rows) == 1
                and rows[0].get("entry_id") == e.entry_id
                and has_unchanged_source
                and (has_proven_scope or has_exact_legacy_binding)
            ):
                effective_speaker = rows[0].get("speaker")
                if (
                    not isinstance(effective_speaker, str)
                    or not effective_speaker.strip()
                ):
                    effective_speaker = e.speaker
                match_values = [effective_speaker]
                if e.membership_proven:
                    match_values.append(e.cluster_label)
                if speaker_key is not None and not any(
                    canonical_speaker_name(value) == speaker_key
                    for value in match_values
                    if isinstance(value, str)
                ):
                    continue
                # Verify not mixed excluded
                if (
                    e.membership_proven
                    and e.run_id
                    and e.cluster_label
                    and cluster_is_mixed_excluded(
                        session_dir,
                        e.run_id,
                        e.segment_id,
                        e.source,
                        e.cluster_label,
                        cache=exclusion_cache,
                    )
                ):
                    continue
                if page_cursor <= assignable_count < page_cursor + page_size:
                    paged_items.append(
                        {
                            "entry_id": e.entry_id,
                            "line_index": e.line_index,
                            "source_digest": e.source_digest,
                            "text": e.text,
                            "source": e.source,
                            "speaker": effective_speaker,
                            "elapsed": e.elapsed,
                            "timestamp": e.timestamp,
                            "cluster_label": (
                                e.cluster_label if e.membership_proven else None
                            ),
                        }
                    )
                assignable_count += 1

        if page_cursor > assignable_count:
            raise DocumentValidationError("preview cursor is beyond result set")
        end = min(assignable_count, page_cursor + page_size)
        next_cursor = end if end < assignable_count else None

        result = {
            "recording_id": recording_id,
            "revision": doc.revision,
            "source_sha256": doc.source_sha256,
            "projection_digest": effective.projection_digest,
            "total_count": assignable_count,
            "ineligible_identity_count": ineligible_identity_count,
            "cursor": page_cursor,
            "next_cursor": next_cursor,
            "entries": paged_items,
        }

        import json

        if len(json.dumps(result).encode()) > DEFAULT_PAGE_BYTES:
            raise DocumentCapacityError("bulk preview exceeds frame capacity")

        return result


def bulk_assign_speakers(
    store,
    recording_id: str,
    *,
    name: str,
    entry_ids: list[dict],
    expected_revision: int,
    expected_source_sha256: str,
    expected_projection_digest: str,
    mutation_id: str,
) -> MutationReceipt:
    """Commit whole-line speaker assignment across explicitly selected entries."""
    validate_mutation_id(mutation_id)
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 80:
        raise DocumentValidationError("invalid or empty speaker name")
    clean_name = name.strip()
    if canonical_speaker_name(clean_name) is None:
        raise DocumentValidationError("invalid or empty speaker name")

    if not isinstance(entry_ids, list) or not entry_ids:
        raise DocumentValidationError("entry_ids must be a non-empty list")

    import json

    if len(json.dumps(entry_ids).encode()) > MAX_BULK_SELECTION_BYTES:
        raise DocumentCapacityError("compact selection exceeds bridge budget")

    items_to_validate: list[dict] = []
    for item in entry_ids:
        if (
            not isinstance(item, dict)
            or set(item) != {"entry_id", "expected_digest"}
            or not isinstance(item.get("entry_id"), str)
            or not item["entry_id"]
            or not isinstance(item.get("expected_digest"), str)
            or len(item["expected_digest"]) != 64
        ):
            raise DocumentValidationError(
                "bulk selection requires entry IDs and source digests"
            )
        items_to_validate.append(item)

    session_dir = store.validate_address(recording_id)

    from scarecrow.live_speaker_labels import journal_transaction

    with journal_transaction(session_dir), store.session_lock(recording_id):
        doc = store.load_document(recording_id)

        # Build request digest intent
        selected_items = []
        for item in items_to_validate:
            normalized = {"entry_id": item["entry_id"]}
            if "expected_digest" in item:
                normalized["expected_digest"] = item["expected_digest"]
            selected_items.append(normalized)
        selected_items.sort(key=lambda item: item["entry_id"])
        sorted_entry_ids = [item["entry_id"] for item in selected_items]
        intent = {
            "action": "bulk_assign_speakers",
            "recording_id": recording_id,
            "name": clean_name,
            "entry_ids": sorted_entry_ids,
            "selected_items": selected_items,
            "expected_revision": expected_revision,
            "expected_source_sha256": expected_source_sha256,
            "expected_projection_digest": expected_projection_digest,
        }
        request_digest = compute_entry_digest(intent)

        receipt = reconcile(doc, mutation_id, request_digest)
        if receipt:
            return receipt

        require_guards(doc, expected_revision, expected_source_sha256)
        if doc.is_read_only or doc.has_conflict or not doc.correction_state_available:
            raise DocumentReadOnlyError(
                "bulk speaker assignment requires editable document"
            )

        # Check effective projection digest
        effective = effective_snapshot_for_document(doc, session_dir)
        if effective.projection_digest != expected_projection_digest:
            raise DocumentConflictError(
                "effective projection digest changed; reload required"
            )

        validated_items = validate_bulk_speaker_items(
            doc,
            items_to_validate,
            expected_projection_digest,
            session_dir=session_dir,
        )

        corrections = state_at(
            doc.history_checkpoint, doc.base_revision, doc.history, doc.revision
        )
        voice_val = corrections.get(VOICE_KEY, {}).get(
            "value", {"assignments": {}, "entries": {}}
        )
        assignments = dict(voice_val.get("assignments", {}))
        entries = dict(voice_val.get("entries", {}))

        for item in validated_items:
            eid = item["entry_id"]
            decision = {
                "action": "assign_voice",
                "recording_id": recording_id,
                "run_id": item["run_id"],
                "segment_id": item["segment_id"],
                "source": item["source"],
                "cluster_label": item["cluster_label"],
                "name": clean_name,
                "remember": False,
                "entry_id": eid,
                "confirm_whole_entry": True,
                "library_person_id": None,
                "source_sha256": expected_source_sha256,
                "provenance": "human",
            }
            entries[eid] = decision

        corrections[VOICE_KEY] = metadata_correction(
            {"assignments": assignments, "entries": entries}
        )

        published = publish_metadata(
            store,
            session_dir,
            doc,
            corrections,
            mutation_id,
            request_digest,
            "bulk_assign_speakers",
        )
        return published
