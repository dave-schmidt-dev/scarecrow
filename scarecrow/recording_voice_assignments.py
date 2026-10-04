"""Scoped human voice decisions, evidence loading and guarded store operations."""

from __future__ import annotations

import json
from pathlib import Path

from .recording_document import (
    DocumentReadOnlyError,
    DocumentValidationError,
    _read_file_safe,
    compute_entry_digest,
)
from .recording_document_history import state_at
from .recording_document_mutations import require_guards
from .recording_document_projection import (
    VOICE_KEY,
    project_recording_document,
    scope_key,
)
from .recording_summary_selection import (
    metadata_correction,
    publish_metadata,
    reconcile,
    validate_mutation_id,
)


def load_base_evidence(session: Path) -> dict:
    """Read legacy maps as unknown-run/channel evidence, never mint identity."""
    segmented = session / "speakers_segments.json"
    flat = session / "speakers.json"
    path = segmented if segmented.exists() else flat
    if not path.exists():
        return {}
    try:
        data = json.loads(_read_file_safe(path))
        segments = (
            data.get("segments", {})
            if path == segmented
            else {"1": data.get("mappings", {})}
        )
        result = {}
        for segment, labels in segments.items():
            for cluster, name in labels.items():
                if isinstance(name, str) and name.strip():
                    result[scope_key(None, segment, "unknown", cluster)] = {
                        "name": name.strip(),
                        "provenance": "legacy_unknown",
                        "run_id": None,
                        "segment_id": str(segment),
                        "source": "unknown",
                        "cluster_label": cluster,
                        "remember": False,
                    }
        return result
    except (OSError, ValueError, TypeError, AttributeError):
        return {}


def consumer_projection(session: Path) -> dict | None:
    """Load the sole canonical projection when a durable transcript exists."""
    if not (session / "transcript.jsonl").exists():
        return None
    from .recording_document_store import RecordingDocumentStore

    return project_recording_document(
        RecordingDocumentStore(session.parent).load_document(session.name)
    )


def segment_mapping(
    session: Path, segment: int, source: str | None = None, run_id: str | None = None
) -> dict[str, str]:
    """Return legacy evidence plus only exact, explicit run/channel overrides."""
    projection = consumer_projection(session)
    mapping = (
        projection["effective_mapping"] if projection else load_base_evidence(session)
    )
    from .recording_document_projection import scoped_names

    return scoped_names(mapping, segment, source, run_id)


def read_voices(store, recording_id: str) -> dict:
    """Return recording_voices_v1 using the same effective mapping as snapshots."""
    doc = store.load_document(recording_id)
    projection = project_recording_document(doc)
    return {
        "schema": "recording_voices_v1",
        "recording_id": recording_id,
        "revision": doc.revision,
        "source_sha256": doc.source_sha256,
        "effective_mapping": projection["effective_mapping"],
        "mapping_digest": projection["mapping_digest"],
        "projection_digest": projection["projection_digest"],
        "entry_overrides": doc.entry_voice_overrides,
        "history_metadata": doc.history_metadata(),
    }


def assign_voice(
    store,
    recording_id: str,
    *,
    run_id: str,
    segment_id: str,
    source: str,
    cluster_label: str,
    name: str,
    expected_revision: int,
    expected_source_sha256: str,
    mutation_id: str,
    remember: bool = True,
    entry_id: str | None = None,
    confirm_whole_entry: bool = False,
    library_person_id: str | None = None,
):
    """Persist a human label only; no enrollment, embedding or inference occurs.

    Cluster decisions require proven members in the immutable transcript. An
    ambiguous entry can be named only with explicit whole-entry confirmation.
    Persistent library IDs are opaque optional values supplied by the owner.
    """
    validate_mutation_id(mutation_id)
    for value in (run_id, segment_id, source, cluster_label, name):
        if not isinstance(value, str) or not value.strip() or len(value.encode()) > 256:
            raise DocumentValidationError(
                "voice scopes and name must be bounded strings"
            )
    if (
        source not in {"mic", "sys"}
        or type(remember) is not bool
        or type(confirm_whole_entry) is not bool
    ):
        raise DocumentValidationError("invalid source or confirmation")
    if library_person_id is not None and (
        not isinstance(library_person_id, str)
        or not library_person_id
        or len(library_person_id) > 256
    ):
        raise DocumentValidationError("invalid opaque library person id")
    intent = {
        "action": "assign_voice",
        "recording_id": recording_id,
        "run_id": run_id,
        "segment_id": segment_id,
        "source": source,
        "cluster_label": cluster_label,
        "name": name.strip(),
        "remember": remember,
        "entry_id": entry_id,
        "confirm_whole_entry": confirm_whole_entry,
        "library_person_id": library_person_id,
        "source_sha256": expected_source_sha256,
    }
    request_digest = compute_entry_digest(intent)
    session = store.validate_address(recording_id)
    with store._lock_session(session):
        doc = store.load_document(recording_id)
        receipt = reconcile(doc, mutation_id, request_digest)
        if receipt:
            return receipt
        require_guards(doc, expected_revision, expected_source_sha256)
        if doc.is_read_only or doc.has_conflict:
            raise DocumentReadOnlyError("voice assignment requires editable document")
        candidates = [
            e
            for e in doc.entries
            if e.entry_type == "transcript"
            and e.run_id == run_id
            and e.segment_id == segment_id
            and e.source == source
        ]
        if entry_id is not None:
            candidates = [e for e in candidates if e.entry_id == entry_id]
            if len(candidates) != 1 or not confirm_whole_entry:
                raise DocumentValidationError(
                    "whole-entry override requires explicit confirmation "
                    "and exact scope"
                )
        elif not any(
            e.membership_proven and e.cluster_label == cluster_label for e in candidates
        ):
            raise DocumentValidationError(
                "no proven member in requested run/segment/source"
            )
        corrections = state_at(
            doc.history_checkpoint, doc.base_revision, doc.history, doc.revision
        )
        value = corrections.get(VOICE_KEY, {}).get(
            "value", {"assignments": {}, "entries": {}}
        )
        # Copy every layer so retained history values cannot be modified in place.
        assignments = dict(value["assignments"])
        entries = dict(value["entries"])
        decision = {**intent, "provenance": "human", "name": name.strip()}
        if entry_id is not None:
            entries[entry_id] = decision
        else:
            assignments[scope_key(run_id, segment_id, source, cluster_label)] = decision
        corrections[VOICE_KEY] = metadata_correction(
            {"assignments": assignments, "entries": entries}
        )
        return publish_metadata(
            store,
            session,
            doc,
            corrections,
            mutation_id,
            request_digest,
            "assign_voice",
        )


def admission_allowed(
    *,
    confirmed: bool,
    remember: bool = True,
    confirmation_remember: bool | None = None,
    guessed: bool = False,
) -> bool:
    """Remember OFF applies equally to existing names; guesses never enroll."""
    return confirmed and not guessed and remember and confirmation_remember is not False


def corrected_origins(projection: dict) -> list[dict]:
    """Return exact corrected scopes for conservative suggestion quarantine."""
    return [
        v
        for v in [
            *projection["effective_mapping"].values(),
            *projection.get("entry_voice_overrides", {}).values(),
        ]
        if v.get("provenance") == "human"
    ]
