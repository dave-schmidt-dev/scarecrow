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
from .session_layout import NATIVE_PIPELINE, SPEAKER_OPS

log = logging.getLogger(__name__)

# The names map is stored in every history snapshot that changes it; at about 25
# bytes a line this stays far below the document history budget.
ROSTER_NAME_MAX_ENTRIES = 4000


@dataclass(frozen=True, slots=True)
class SelectedSummaryReleaseProof:
    """Selection and exact speaker inputs proven before marker release."""

    recording_id: str
    revision: int
    source_sha256: str
    version_id: str
    manifest_digest: str
    selection_digest: str
    input_digest: str
    journal_present: bool
    journal_digest: str | None
    configured_default_identity: str | None

    def to_payload(self) -> dict[str, object]:
        """Return a versioned, checksummed checkpoint receipt."""
        value = {
            "version": 1,
            "recording_id": self.recording_id,
            "revision": self.revision,
            "source_sha256": self.source_sha256,
            "version_id": self.version_id,
            "manifest_digest": self.manifest_digest,
            "selection_digest": self.selection_digest,
            "input_digest": self.input_digest,
            "journal_present": self.journal_present,
            "journal_digest": self.journal_digest,
            "configured_default_identity": self.configured_default_identity,
        }
        return {**value, "proof_digest": compute_entry_digest(value)}

    @classmethod
    def from_payload(cls, value: object):
        """Validate a versioned checkpoint receipt before it can be reused."""
        if not isinstance(value, dict) or value.get("version") != 1:
            return None
        body = {key: item for key, item in value.items() if key != "proof_digest"}
        if value.get("proof_digest") != compute_entry_digest(body):
            return None
        strings = (
            "recording_id",
            "source_sha256",
            "version_id",
            "manifest_digest",
            "selection_digest",
            "input_digest",
        )
        if any(not isinstance(body.get(key), str) or not body[key] for key in strings):
            return None
        if (
            type(body.get("revision")) is not int
            or type(body.get("journal_present")) is not bool
        ):
            return None
        if body["journal_present"]:
            if not isinstance(body.get("journal_digest"), str):
                return None
        elif body.get("journal_digest") is not None:
            return None
        default = body.get("configured_default_identity")
        if default is not None and not isinstance(default, str):
            return None
        try:
            return cls(
                **{key: body[key] for key in strings},
                **{
                    "revision": body["revision"],
                    "journal_present": body["journal_present"],
                    "journal_digest": body.get("journal_digest"),
                    "configured_default_identity": default,
                },
            )
        except (KeyError, TypeError):
            return None


@dataclass(frozen=True, slots=True)
class SpeakerPublicationResult:
    """Report document publication separately from persistence of its gate."""

    published: bool
    gate_persisted: bool


def _handoff_inputs(session: Path) -> tuple[bool, str | None, str | None]:
    """Read the strict journal and session-start default identity together."""
    from .live_speaker_journal_reads import read_journal_strict
    from .live_speaker_labels import validate_op
    from .mic_speaker_defaults import read_session_mic_speaker_default_identity

    _ops, raw, present = read_journal_strict(SPEAKER_OPS.at(Path(session)), validate_op)
    return (
        present,
        compute_digest(raw) if present else None,
        read_session_mic_speaker_default_identity(Path(session)),
    )


def persist_selected_summary_release_proof(session: Path, proof) -> bool:
    """Store or clear the optional proof in the existing version-2 checkpoint."""
    from .native_runtime.summary_admission import atomic_json
    from .summarizer.versions import _read_regular

    path = NATIVE_PIPELINE.at(Path(session))
    try:
        raw = _read_regular(path)
        checkpoint = json.loads(raw)
    except FileNotFoundError:
        if proof is not None:
            raise ValueError("summary_release_checkpoint_missing") from None
        return False
    except (OSError, ValueError):
        if proof is not None:
            raise
        return False
    if not isinstance(checkpoint, dict) or checkpoint.get("version") != 2:
        if proof is not None:
            raise ValueError("summary_release_checkpoint_unsupported")
        return False
    if proof is None:
        if checkpoint.pop("selected_summary_release_proof", None) is None:
            return False
    else:
        if not isinstance(checkpoint.get("admission"), dict):
            raise ValueError("summary_release_admission_missing")
        checkpoint["selected_summary_release_proof"] = proof.to_payload()
    try:
        atomic_json(path, checkpoint)
    except (OSError, ValueError):
        if proof is not None:
            raise
        return False
    return True


def load_selected_summary_release_proof(session: Path):
    """Load a valid optional release receipt; invalid or absent means no proof."""
    from .summarizer.versions import _read_regular

    try:
        checkpoint = json.loads(_read_regular(NATIVE_PIPELINE.at(Path(session))))
        if not isinstance(checkpoint, dict) or checkpoint.get("version") != 2:
            return None
        return SelectedSummaryReleaseProof.from_payload(
            checkpoint.get("selected_summary_release_proof")
        )
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return None


def prepare_selected_summary_release_proof(store, session, *, released: bool):
    """Capture and persist before release, or reload for a post-release retry."""
    if store is None or session is None:
        return None
    session_dir = Path(getattr(session, "session_dir", session))
    marker_present = active_marker_present(session)
    if released and marker_present:
        proof = capture_selected_summary_release_proof(
            store, session_dir.name, session_dir
        )
        persist_selected_summary_release_proof(session_dir, proof)
        return proof
    if not marker_present:
        return load_selected_summary_release_proof(session_dir)
    return None


def retry_live_speaker_publication(
    session: Path, store, proof
) -> SpeakerPublicationResult:
    """Publish local journal decisions; a receipt gates only summary currency."""
    if not isinstance(proof, SelectedSummaryReleaseProof):
        proof = None
    from .recording_voice_assignments import publish_live_speakers_after_release

    completed = publish_live_speakers_after_release(
        Path(session),
        store,
        selection_proof=proof,
        require_release_proof=True,
    )
    if not completed:
        gate_persisted = _persist_automatic_report_speaker_status(
            Path(session), store, False
        )
        if not gate_persisted:
            log.warning("could not persist incomplete speaker publication gate")
        return SpeakerPublicationResult(False, gate_persisted)
    gate_persisted = _persist_automatic_report_speaker_status(
        Path(session), store, True
    )
    if not gate_persisted:
        log.warning("could not persist completed speaker publication gate")
        return SpeakerPublicationResult(True, False)
    try:
        persist_selected_summary_release_proof(Path(session), None)
    except (OSError, TypeError, ValueError):
        log.warning("could not clear speaker publication release proof", exc_info=True)
    return SpeakerPublicationResult(True, True)


def _persist_automatic_report_speaker_status(
    session: Path, store, completed: bool
) -> bool:
    """Update an opted-in report's durable speaker-publication gate, if present."""
    try:
        from .native_runtime.automatic_reports import persist_auto_speaker_publication

        return persist_auto_speaker_publication(session, store, completed)
    except Exception:
        log.warning("could not persist automatic report speaker status", exc_info=True)
        return False


def active_marker_present(session) -> bool:
    """Treat broken marker links as present until ownership is resolved."""
    marker = getattr(session, "active_marker_path", None)
    if marker is None:
        session_dir = getattr(session, "session_dir", session)
        marker = Path(session_dir) / ".active"
    return bool(marker is not None and (marker.exists() or marker.is_symlink()))


def write_after_release_signature(session: Path, store) -> None:
    """Publish the independent prior-context signature after marker release."""
    from .prior_context.signature import write_after_release

    write_after_release(Path(session), store)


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
    """Compare frozen request evidence without reading unrelated output artifacts."""
    from .live_speaker_journal_reads import JournalUnavailable

    try:
        from .recording_document import _read_file_safe
        from .summarizer.generation import summary_events
        from .summarizer.requests import safe_id
        from .summarizer.stored_snapshot import admission_events, expand_snapshot
        from .summarizer.versions import _read_regular, _root

        if projection.get("archive_export_unavailable") is not None:
            return False
        path = _root(session) / safe_id(selected["version_id"])
        if path.is_symlink() or not path.is_dir():
            return False
        manifest_raw = _read_regular(path / "manifest.json")
        if compute_digest(manifest_raw) != selected.get("manifest_digest"):
            return False
        manifest = json.loads(manifest_raw)
        artifacts = manifest.get("artifacts")
        if (
            manifest.get("schema_version") != 1
            or manifest.get("version_id") != selected["version_id"]
            or manifest.get("recording_id") != Path(session).name
            or not isinstance(artifacts, dict)
            or artifacts.get("input.json") != selected["artifacts"].get("input.json")
        ):
            return False
        raw = _read_regular(path / "input.json")
        if compute_digest(raw) != selected["artifacts"].get("input.json"):
            return False
        transcript = _read_file_safe(session / "transcript.jsonl")
        if compute_digest(transcript) != projection.get("source_digest"):
            return False
        now = summary_events(transcript, projection, session)
        frozen_input = json.loads(raw)
        if _prompt_view(admission_events(frozen_input)) != _prompt_view(now):
            return False
        if resolved_transcript is not None:
            frozen_snapshot = expand_snapshot(frozen_input["snapshot"])

            def public_rows(events):
                return [
                    (
                        e["entry_id"],
                        e.get("parent_entry_id"),
                        e["text"],
                        e.get("speaker"),
                        e.get("speaker_auto"),
                        e["elapsed"],
                    )
                    for e in events
                ]

            if public_rows(frozen_snapshot["effective_transcript"]) != public_rows(
                resolved_transcript
            ):
                return False
        return _read_regular(path / "manifest.json") == manifest_raw
    except JournalUnavailable:
        raise
    except Exception:
        log.warning("selected summary comparison unavailable", exc_info=True)
        return False


def capture_selected_summary_release_proof(store, recording_id: str, session_dir: Path):
    """Capture current selected-summary identity while the recording is active.

    The caller persists this receipt in the existing native pipeline
    checkpoint before releasing the marker. Publication rechecks every field.
    """
    from .live_speaker_journal_reads import JournalUnavailable
    from .recording_effective_snapshot import _resolve_archive_transcript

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
            _resolve_archive_transcript(doc, session, projection)
            selected = doc.summary_selection
            current_digest = selected.get(
                "current_input_digest", selected.get("input_digest")
            )
            inputs_before = _handoff_inputs(session)
            if (
                not selected
                or projection.get("archive_export_unavailable") is not None
                or current_digest != projection["input_digest"]
                or not _summary_saw(selected, session, projection)
            ):
                return None
            if _handoff_inputs(session) != inputs_before:
                return None
            return SelectedSummaryReleaseProof(
                recording_id=recording_id,
                revision=doc.revision,
                source_sha256=doc.source_sha256,
                version_id=selected["version_id"],
                manifest_digest=selected["manifest_digest"],
                selection_digest=compute_entry_digest(selected),
                input_digest=projection["input_digest"],
                journal_present=inputs_before[0],
                journal_digest=inputs_before[1],
                configured_default_identity=inputs_before[2],
            )
    except JournalUnavailable:
        return None
    except Exception as exc:
        log.warning("pre-release summary currency proof unavailable: %s", exc)
        return None


def _release_proof_matches(proof, doc, selected: Mapping, session: Path) -> bool:
    """Require the exact selected identity and document guards from release."""
    from .live_speaker_journal_reads import JournalUnavailable

    try:
        handoff_inputs = _handoff_inputs(session)
    except JournalUnavailable:
        raise
    except Exception:
        return False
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
        and (
            proof.journal_present,
            proof.journal_digest,
            proof.configured_default_identity,
        )
        == handoff_inputs
    )


def keep_selected_summary_current(
    corrections: dict[str, dict],
    doc,
    session: Path,
    *,
    release_proof: SelectedSummaryReleaseProof | None = None,
    require_release_proof: bool = False,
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
    when the selection record was updated. Raises ``JournalUnavailable`` when
    the authoritative journal becomes unreadable during this comparison so the
    caller can refuse publication and retain the release receipt for retry.
    """
    from .live_speaker_journal_reads import JournalUnavailable
    from .recording_effective_snapshot import _resolve_archive_transcript

    selected = corrections.get(SUMMARY_KEY, {}).get("value")
    if not selected:
        return False
    try:
        before = project_recording_document(doc)["input_digest"]
        current_digest = selected.get(
            "current_input_digest", selected.get("input_digest")
        )
        proof_matches = _release_proof_matches(release_proof, doc, selected, session)
        if (require_release_proof or current_digest != before) and not proof_matches:
            return False
        published = _published_view(doc, corrections)
        after = project_recording_document(published)
        _resolve_archive_transcript(published, session, after)
        if after.get("archive_export_unavailable") is not None:
            raise JournalUnavailable("speaker_journal_invalid")
        if after["input_digest"] == current_digest:
            return False
        if not _summary_saw(selected, session, after):
            return False
    except JournalUnavailable:
        raise
    except Exception:
        log.warning("selected summary currency comparison unavailable", exc_info=True)
        return False
    corrections[SUMMARY_KEY] = metadata_correction(
        {**selected, "current_input_digest": after["input_digest"]}
    )
    return True
