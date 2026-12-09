"""Bounded immutable-source adapters with anchored human text precedence."""

from dataclasses import replace

from scarecrow.recording_document import parse_sidecar_data
from scarecrow.recording_document_io import read_sidecar_or_recovery
from scarecrow.recording_human_drafts import read_draft

from .models import SourceEntry
from .validation import EnrichmentConflictError, is_exportable, validate_source_text


def from_row(row):
    """Convert the existing archive/live entry identity without inventing IDs."""
    source = SourceEntry(
        row["entry_id"],
        row["source_digest"],
        row["original_text"],
        row["text"],
        timestamp=row.get("timestamp") or None,
        deleted=row.get("is_deleted", False),
    )
    validate_source_text(source)
    return source


def effective_sources(directory, originals):
    """Apply bounded correction/draft sidecars without reparsing the transcript.

    The caller holds the document store lock; every changed entry is checked
    against its immutable per-entry anchor before it can affect matching.
    """
    raw = read_sidecar_or_recovery(directory)
    revision, corrections = 0, {}
    if raw is not None:
        revision, _, corrections, _, _ = parse_sidecar_data(raw)
    result = dict(originals)
    for key, source in originals.items():
        correction = corrections.get(key)
        if correction is not None:
            if correction["source_digest"] != source.source_digest:
                raise EnrichmentConflictError("human correction source changed")
            result[key] = replace(
                source,
                effective_text=correction["text"],
                deleted=correction["is_deleted"],
            )
    draft = read_draft(directory)
    if (
        draft
        and draft.get("kind") == "transcript"
        and draft.get("state") in {"saved", "sealing"}
    ):
        for edit in draft["payload"]["edits"]:
            key = edit.get("entry_id")
            if key in result:
                if edit.get("expected_digest") != result[key].source_digest:
                    raise EnrichmentConflictError("human draft source changed")
                result[key] = replace(
                    result[key],
                    effective_text=edit["text"],
                    deleted=edit.get("is_deleted", False),
                )
    skipped = 0
    for key, source in tuple(result.items()):
        if not is_exportable(source):
            del result[key]
            skipped += 1
        else:
            validate_source_text(source)
    return revision, result, skipped
