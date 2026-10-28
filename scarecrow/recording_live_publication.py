"""Removed lines and roster names for the post-stop live speaker publication.

``publish_live_speakers`` runs once after the recording marker is released and
writes these pieces into the recording document in the same mutation as the
human voice overrides, so every consumer of the effective projection (Recording
detail, corrected text export, HTML/PDF reports, speaker review, summaries and
reprocess) sees them without reading the live journal itself:

* a line the owner removed becomes a document deletion (``is_deleted``), the
  document's own visibility mechanism, restorable through document history;
* in roster mode the automatic member names ride in one compact metadata
  record, below every human decision and above diarization names;
* a selected summary built from that same journal stays current across the
  publication (see :func:`keep_selected_summary_current`).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from .recording_document import compute_digest, compute_entry_digest
from .recording_document_projection import (
    METADATA_KEYS,
    ROSTER_NAMES_KEY,
    SUMMARY_KEY,
    VOICE_KEY,
    project_recording_document,
)
from .recording_summary_selection import metadata_correction

log = logging.getLogger(__name__)

# The names map is stored in every history snapshot that changes it; at about 25
# bytes a line this stays far below the document history budget.
ROSTER_NAME_MAX_ENTRIES = 4000


@dataclass(frozen=True, slots=True)
class SelectedSummaryReleaseProof:
    """Selection identity proven current immediately before marker release."""

    recording_id: str
    revision: int
    source_sha256: str
    version_id: str
    manifest_digest: str
    selection_digest: str
    input_digest: str


def hide_removed_lines(
    corrections: dict[str, dict], entries: Iterable, removed: Collection[str]
) -> int:
    """Mark journal-removed transcript entries deleted in ``corrections``.

    Returns how many entries changed; a line already deleted is left alone, so
    a re-run adds nothing. A line the owner already edited keeps that text.
    """
    changed = 0
    for entry in entries:
        if entry.entry_id not in removed or entry.is_deleted:
            continue
        prior = corrections.get(entry.entry_id) or {}
        corrections[entry.entry_id] = {
            "line_index": entry.line_index,
            "source_digest": entry.source_digest,
            "text": prior.get("text", entry.text),
            "is_deleted": True,
            "entry_type": entry.entry_type,
            "source": entry.source,
            "elapsed": entry.elapsed,
            "timestamp": entry.timestamp,
            "speaker": entry.speaker,
            "annotation_id": entry.annotation_id,
            "tag": entry.tag,
        }
        changed += 1
    return changed


def set_roster_names(
    corrections: dict[str, dict], doc, names: Mapping[str, str]
) -> bool:
    """Store ``{entry_id: member name}`` as the automatic roster record.

    Returns False when nothing changed (no names, too many, or identical to the
    record already published), True after replacing the record.
    """
    if not names:
        return False
    if len(names) > ROSTER_NAME_MAX_ENTRIES:
        log.warning(
            "roster names skipped for %s: %d lines exceed %d",
            doc.session_id,
            len(names),
            ROSTER_NAME_MAX_ENTRIES,
        )
        return False
    members = list(dict.fromkeys(names.values()))
    value = {
        "recording_id": doc.session_id,
        "source_sha256": doc.source_sha256,
        "members": members,
        "entries": {entry_id: members.index(n) for entry_id, n in names.items()},
    }
    if corrections.get(ROSTER_NAMES_KEY, {}).get("value") == value:
        return False
    corrections[ROSTER_NAMES_KEY] = metadata_correction(value)
    return True


def _published_view(doc, corrections: Mapping[str, dict]):
    """The document as it will load once ``corrections`` are committed."""
    deleted = {
        key
        for key, corr in corrections.items()
        if key not in METADATA_KEYS and corr.get("is_deleted")
    }
    voice = corrections.get(VOICE_KEY, {}).get("value", {})
    return replace(
        doc,
        entries=[
            replace(e, is_deleted=True) if e.entry_id in deleted else e
            for e in doc.entries
        ],
        entry_voice_overrides=voice.get("entries", {}),
        roster_names=corrections.get(ROSTER_NAMES_KEY, {}).get("value", {}),
    )


def _prompt_view(events: Iterable[dict]) -> list[dict]:
    """Events as a summary prompt sees them, without internal bookkeeping keys."""
    return [{k: v for k, v in e.items() if not k.startswith("_")} for e in events]


def _summary_saw(
    selected: Mapping,
    session: Path,
    projection: dict,
    *,
    resolved_transcript: list[dict] | None = None,
) -> bool:
    """Compare frozen prompt events and, when given, resolved archive rows."""
    try:
        from .summarizer.generation import summary_events
        from .summarizer.requests import safe_id
        from .summarizer.stored_snapshot import admission_events, expand_snapshot
        from .summarizer.versions import _read_regular

        path = session / "summary_versions" / safe_id(selected["version_id"])
        raw = _read_regular(path / "input.json")
        if compute_digest(raw) != selected["artifacts"].get("input.json"):
            return False
        transcript = (session / "transcript.jsonl").read_bytes()
        now = summary_events(transcript, projection, session)
        frozen_input = json.loads(raw)
        if _prompt_view(admission_events(frozen_input)) != _prompt_view(now):
            return False
        if resolved_transcript is not None:
            frozen_snapshot = expand_snapshot(frozen_input["snapshot"])

            def public_rows(events):
                return [
                    (e["entry_id"], e["text"], e.get("speaker"), e["elapsed"])
                    for e in events
                ]

            if public_rows(frozen_snapshot["effective_transcript"]) != public_rows(
                resolved_transcript
            ):
                return False
        return True
    except Exception:
        log.warning("selected summary comparison unavailable", exc_info=True)
        return False


def capture_selected_summary_release_proof(store, recording_id: str, session_dir: Path):
    """Capture current selected-summary identity while the recording is active.

    The proof is intentionally in-memory and limited to the owner-controlled
    marker-release handoff. Publication still rechecks revision, source,
    selection identity and frozen prompt events before using it.
    """
    session = Path(session_dir)
    marker = session / ".active"
    try:
        if marker.is_symlink() or not marker.is_file():
            return None
        address = store.validate_address(recording_id)
        if address != session.resolve():
            return None
        with store.session_lock(recording_id):
            if marker.is_symlink() or not marker.is_file():
                return None
            doc = store.load_document(recording_id)
            projection = project_recording_document(doc)
            selected = doc.summary_selection
            current_digest = selected.get(
                "current_input_digest", selected.get("input_digest")
            )
            if (
                not selected
                or current_digest != projection["input_digest"]
                or not _summary_saw(selected, session, projection)
            ):
                return None
            return SelectedSummaryReleaseProof(
                recording_id=recording_id,
                revision=doc.revision,
                source_sha256=doc.source_sha256,
                version_id=selected["version_id"],
                manifest_digest=selected["manifest_digest"],
                selection_digest=compute_entry_digest(selected),
                input_digest=projection["input_digest"],
            )
    except Exception as exc:
        log.warning("pre-release summary currency proof unavailable: %s", exc)
        return None


def _release_proof_matches(proof, doc, selected: Mapping) -> bool:
    """Require the exact selected identity and document guards from release."""
    return (
        isinstance(proof, SelectedSummaryReleaseProof)
        and proof.recording_id == doc.session_id
        and proof.revision == doc.revision
        and proof.source_sha256 == doc.source_sha256
        and proof.version_id == selected.get("version_id")
        and proof.manifest_digest == selected.get("manifest_digest")
        and proof.selection_digest == compute_entry_digest(selected)
        and proof.input_digest
        == selected.get("current_input_digest", selected.get("input_digest"))
    )


def keep_selected_summary_current(
    corrections: dict[str, dict],
    doc,
    session: Path,
    *,
    release_proof: SelectedSummaryReleaseProof | None = None,
) -> bool:
    """Carry the selected summary's currency across this publication.

    The publication changes the projection digest (roster names, removed lines,
    human names), so a summary selected before it would read "out of date".
    When that summary was current just before and its frozen events equal the
    events built from the post-publication projection and the same journal, it
    already saw exactly this content: record the new digest beside the immutable
    manifest digest (``current_input_digest``) in the same mutation. Any later
    owner edit changes the digest again and marks it out of date; a summary that
    saw different content, or was already stale, is left alone. Returns True
    when the selection record was updated.
    """
    selected = corrections.get(SUMMARY_KEY, {}).get("value")
    if not selected:
        return False
    before = project_recording_document(doc)["input_digest"]
    current_digest = selected.get("current_input_digest", selected.get("input_digest"))
    proof_matches = _release_proof_matches(release_proof, doc, selected)
    if current_digest != before and not proof_matches:
        return False
    after = project_recording_document(_published_view(doc, corrections))
    if after["input_digest"] == current_digest:
        return False
    if not _summary_saw(selected, session, after):
        return False
    corrections[SUMMARY_KEY] = metadata_correction(
        {**selected, "current_input_digest": after["input_digest"]}
    )
    return True
