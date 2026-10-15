"""Guarded archive participant metadata using the existing mutation history."""

from __future__ import annotations

from .live_speaker_changes import reconciled_ops
from .live_speaker_metadata_ops import fold_metadata, roster_identity
from .participant_metadata import linked_metadata, validate_metadata
from .recording_document import (
    DocumentReadOnlyError,
    DocumentValidationError,
    compute_digest,
    compute_entry_digest,
)
from .recording_document_history import state_at
from .recording_document_metadata import PARTICIPANTS_KEY
from .recording_document_mutations import require_guards
from .recording_summary_selection import (
    metadata_correction,
    publish_metadata,
    reconcile,
    validate_mutation_id,
)


def source_participants(doc, session):
    """Resolve the note and explicit current roster without guessing associations."""
    from .live_speaker_labels import read_ops

    notes = [
        entry
        for entry in doc.entries
        if entry.entry_type == "note"
        and entry.tag == "SPEAKERS"
        and not entry.is_deleted
    ]
    digest = compute_digest(notes[-1].text if notes else "")
    active = reconciled_ops(read_ops(session)[0])
    members, revision = roster_identity(active)
    return members, revision, digest, active


def load_participants(doc, session, corrections):
    """Invalidated metadata remains on disk, but does not acquire guessed links."""
    members, revision, digest, active = source_participants(doc, session)
    value = corrections.get(PARTICIPANTS_KEY, {}).get("value") or fold_metadata(
        active, members, digest
    )
    if not value:
        return {}
    return {**value, "participants": linked_metadata(value, members, digest, revision)}


def update_participants(
    store,
    recording_id,
    metadata,
    *,
    expected_revision,
    expected_source_sha256,
    mutation_id,
):
    """Publish one organization transaction, preserving roster IDs and Undo."""
    validate_mutation_id(mutation_id)
    try:
        value = validate_metadata(metadata)
    except ValueError as exc:
        raise DocumentValidationError(str(exc)) from exc
    intent = compute_entry_digest(
        {
            "action": "participant_metadata",
            "metadata": value,
            "source_sha256": expected_source_sha256,
            "expected_revision": expected_revision,
        }
    )
    session = store.validate_address(recording_id)
    with store._lock_session(session):
        doc = store.load_document(recording_id)
        receipt = reconcile(doc, mutation_id, intent)
        if receipt:
            return receipt
        require_guards(doc, expected_revision, expected_source_sha256)
        if doc.is_read_only or doc.has_conflict or not doc.correction_state_available:
            raise DocumentReadOnlyError(
                "participant metadata requires a finished supported document"
            )
        members, revision, digest, _ = source_participants(doc, session)
        rows = linked_metadata(value, members, digest, revision)
        if (
            value["note_sha256"] != digest
            or value["roster_revision"] != revision
            or len(rows) != len(value["participants"])
        ):
            raise DocumentValidationError(
                "participant association changed; preserve draft and reload"
            )
        previous = {
            row["participant_id"]: row
            for row in doc.participant_metadata.get("participants", [])
        }
        by_member = {
            row["member_id"]: row["participant_id"] for row in previous.values()
        }
        for row in rows:
            prior = previous.get(row["participant_id"])
            if by_member.get(row["member_id"], row["participant_id"]) != row[
                "participant_id"
            ] or row["revision"] != (prior["revision"] + 1 if prior else 0):
                raise DocumentValidationError("stale participant UUID or revision")
        corrections = state_at(
            doc.history_checkpoint, doc.base_revision, doc.history, doc.revision
        )
        corrections[PARTICIPANTS_KEY] = metadata_correction(value)
        return publish_metadata(
            store,
            session,
            doc,
            corrections,
            mutation_id,
            intent,
            "participant_metadata",
        )
