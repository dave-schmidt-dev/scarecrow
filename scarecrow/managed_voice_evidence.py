"""Resolve user-confirmed recording passages for local voice references."""

from __future__ import annotations

import contextlib
import json
import uuid
from dataclasses import dataclass

from .managed_voice_evidence_audio import (
    EvidenceSourceError,
    resolve_audio_evidence,
)
from .managed_voice_evidence_catalog import ManagedVoiceEvidenceCatalogMixin
from .managed_voice_evidence_people import ManagedVoiceEvidencePeopleMixin
from .recording_document import (
    DocumentConflictError,
    DocumentReadOnlyError,
    DocumentValidationError,
    compute_entry_digest,
)
from .recording_document_metadata import HUMAN_SPEAKER_SPLITS_KEY
from .recording_document_projection import project_recording_document
from .recording_document_store import RecordingDocumentStore
from .recording_voice_assignments import assign_voice
from .voice_excerpt_audio import CanonicalPCM

_MAX_ID_BYTES = 128
_LOCATOR_FIELDS = frozenset(
    {
        "source_kind",
        "recording_id",
        "entry_id",
        "source_digest",
        "document_revision",
        "projection_digest",
        "turn_audio_map_digest",
        "evidence_digest",
        "source",
        "channel",
        "segment_id",
        "audio_asset_id",
        "start_frame",
        "end_frame",
        "sample_rate",
        "channels",
        "source_audio_sha256",
        "stored_asset_sha256",
        "source_audio_identity",
        "stored_asset_identity",
        "pcm_sha256",
        "library_person_id",
        "remember",
        "human_confirmed",
        "speaker_label",
        "speaker_corrected_from",
        "overlap_status",
        "precision",
    }
)


class ManagedVoiceEvidenceError(ValueError):
    """A recording passage is stale, ambiguous, or not user-confirmed."""


@dataclass(frozen=True)
class ResolvedVoiceEvidence:
    """Exact bounded PCM plus the private binding needed to resolve it again."""

    canonical_pcm: CanonicalPCM
    recording_id: str
    entry_id: str
    document_revision: int
    source_digest: str
    projection_digest: str
    turn_audio_map_digest: str
    evidence_digest: str
    library_person_id: str
    human_confirmed: bool
    remember: bool
    speaker_label: str
    speaker_corrected_from: str | None
    overlap_status: str
    duration_s: float
    source: str
    channel: str
    segment_id: str
    audio_asset_id: str
    source_start_frame: int
    frame_count: int
    sample_rate: int
    channels: int
    source_audio_sha256: str
    _binding: dict

    @property
    def locator(self) -> dict:
        """Return a detached path-free locator for lifecycle persistence."""
        return json.loads(json.dumps(self._binding, sort_keys=True))


def _sha(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdef" for character in value)
    )


def _bounded_text(value: object, name: str, maximum: int = _MAX_ID_BYTES) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ManagedVoiceEvidenceError(f"{name} must be a non-empty string")
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError as exc:
        raise ManagedVoiceEvidenceError(f"{name} is not valid UTF-8") from exc
    if size > maximum:
        raise ManagedVoiceEvidenceError(f"{name} exceeds its size limit")
    return value


def _human_correction(document, entry) -> dict | None:
    """Return only an explicit, exact whole-entry human speaker decision."""
    decision = document.entry_voice_overrides.get(entry.entry_id)
    if not isinstance(decision, dict):
        return None
    if (
        decision.get("provenance") != "human"
        or decision.get("confirm_whole_entry") is not True
        or decision.get("entry_id") != entry.entry_id
        or decision.get("source_sha256") != document.source_sha256
        or decision.get("source") != entry.source
        or decision.get("run_id") != entry.run_id
        or decision.get("segment_id") != entry.segment_id
        or decision.get("cluster_label") != entry.cluster_label
        or not isinstance(decision.get("name"), str)
        or not decision["name"].strip()
    ):
        return None
    return decision


def _has_split(document, entry_id: str) -> bool:
    value = document.feature_metadata.get(HUMAN_SPEAKER_SPLITS_KEY, {})
    value = value.get("value", {}) if isinstance(value, dict) else {}
    splits = value.get("splits", {}) if isinstance(value, dict) else {}
    return isinstance(splits, dict) and entry_id in splits


class ManagedVoiceEvidence(
    ManagedVoiceEvidenceCatalogMixin, ManagedVoiceEvidencePeopleMixin
):
    """Read corrected, exact recording evidence and bind it to saved people."""

    def __init__(self, document_store: RecordingDocumentStore, lifecycle=None):
        if not isinstance(document_store, RecordingDocumentStore):
            raise TypeError("document_store must be a RecordingDocumentStore")
        self.document_store = document_store
        self.lifecycle = lifecycle

    def bind_passage(
        self,
        recording_id: str,
        entry_id: str,
        person_id: str,
        expected_revision: int,
        confirmed: bool,
    ) -> dict:
        """Bind a corrected whole turn to one existing saved person."""
        recording_id = _bounded_text(recording_id, "recording_id")
        entry_id = _bounded_text(entry_id, "entry_id")
        person_id = _bounded_text(person_id, "person_id", 256)
        if type(expected_revision) is not int or expected_revision < 0:
            raise ManagedVoiceEvidenceError("expected_revision must be non-negative")
        if confirmed is not True:
            raise ManagedVoiceEvidenceError("binding requires explicit confirmation")
        self._require_saved_person(person_id)
        try:
            document = self.document_store.load_document(recording_id)
            if document.revision != expected_revision:
                raise DocumentConflictError("recording changed; reload the passage")
            entry = self._entry(document, entry_id)
            decision = _human_correction(document, entry)
            if decision is None or _has_split(document, entry_id):
                raise ManagedVoiceEvidenceError(
                    "only a corrected whole-turn passage can be bound"
                )
            prior_person = decision.get("library_person_id")
            if prior_person is not None:
                raise ManagedVoiceEvidenceError(
                    "passage is already bound to a saved person"
                )
            # Prove exact coverage and no overlap before binding the identity.
            self._resolve(recording_id, entry_id, require_person=False)
            run_id = decision.get("run_id")
            if not isinstance(run_id, str) or not run_id:
                raise ManagedVoiceEvidenceError(
                    "corrected passage has no stable run ID"
                )
            receipt = assign_voice(
                self.document_store,
                recording_id,
                run_id=run_id,
                segment_id=str(decision["segment_id"]),
                source=str(decision["source"]),
                cluster_label=str(decision["cluster_label"]),
                name=decision["name"],
                expected_revision=expected_revision,
                expected_source_sha256=document.source_sha256,
                mutation_id=uuid.uuid4().hex,
                remember=True,
                entry_id=entry_id,
                confirm_whole_entry=True,
                library_person_id=person_id,
            )
            current = self.document_store.load_document(recording_id)
            bound = _human_correction(current, self._entry(current, entry_id))
            if (
                current.revision != receipt.revision
                or bound is None
                or bound.get("library_person_id") != person_id
                or bound.get("remember") is not True
            ):
                raise DocumentConflictError(
                    "saved passage binding could not be verified"
                )
            return {
                "schema": "managed_passage_bind_v1",
                "recording_id": recording_id,
                "entry_id": entry_id,
                "person_id": person_id,
                "revision": current.revision,
                "source_digest": current.source_sha256,
                "projection_digest": project_recording_document(current)[
                    "projection_digest"
                ],
                "bound": True,
            }
        except (OSError, DocumentValidationError, DocumentReadOnlyError) as exc:
            if isinstance(exc, ManagedVoiceEvidenceError):
                raise
            raise ManagedVoiceEvidenceError("passage binding is unavailable") from exc

    def resolve(self, recording_id: str, entry_id: str) -> ResolvedVoiceEvidence:
        """Resolve a currently corrected passage bound to a saved person."""
        return self._resolve(recording_id, entry_id, require_person=True)

    def resolve_locator(self, locator: dict, *, check=None) -> ResolvedVoiceEvidence:
        """Re-resolve an exact persisted locator without accepting paths from it."""
        binding = self._validate_locator(locator)
        resolved = self._resolve(
            binding["recording_id"],
            binding["entry_id"],
            require_person=True,
            check=check,
        )
        if resolved.locator != binding:
            raise DocumentConflictError("persisted source binding is stale")
        return resolved

    @contextlib.contextmanager
    def lock_locators(self, bindings):
        """Hold sorted recording locks while enrollment commits authenticated PCM."""
        values = list(bindings)
        if not values or len(values) > 32:
            raise ManagedVoiceEvidenceError("evidence lock set is empty or too large")
        parsed = [self._validate_locator(value) for value in values]
        keys = [(item["recording_id"], item["entry_id"]) for item in parsed]
        if len(set(keys)) != len(keys):
            raise ManagedVoiceEvidenceError("duplicate evidence locator")
        recording_ids = sorted({recording_id for recording_id, _ in keys})
        with contextlib.ExitStack() as stack:
            for recording_id in recording_ids:
                stack.enter_context(self.document_store.session_lock(recording_id))
            resolved = {}
            for binding, key in sorted(
                zip(parsed, keys, strict=True), key=lambda item: item[1]
            ):
                current = self._resolve(
                    binding["recording_id"],
                    binding["entry_id"],
                    require_person=True,
                    verify_full_audio=False,
                )
                if current.locator != binding:
                    raise DocumentConflictError("evidence changed before enrollment")
                resolved[key] = current
            yield resolved

    def _resolve(
        self,
        recording_id: str,
        entry_id: str,
        *,
        require_person: bool,
        verify_full_audio: bool = True,
        check=None,
    ) -> ResolvedVoiceEvidence:
        checkpoint = check or (lambda: None)
        checkpoint()
        recording_id = _bounded_text(recording_id, "recording_id")
        entry_id = _bounded_text(entry_id, "entry_id")
        document = self.document_store.load_document(recording_id)
        entry = self._entry(document, entry_id)
        decision = _human_correction(document, entry)
        if decision is None or _has_split(document, entry_id):
            raise ManagedVoiceEvidenceError(
                "passage lacks a human whole-turn correction"
            )
        person_id = decision.get("library_person_id")
        if require_person and (
            not isinstance(person_id, str)
            or not person_id
            or decision.get("remember") is not True
        ):
            raise ManagedVoiceEvidenceError(
                "corrected passage is not bound to a saved person"
            )
        if person_id is not None:
            self._require_saved_person(person_id)
        if not entry.text.strip():
            raise ManagedVoiceEvidenceError("corrected passage has no source text")
        projection = project_recording_document(document)
        try:
            audio = resolve_audio_evidence(
                self.document_store,
                recording_id,
                entry,
                document,
                check=checkpoint,
                verify_full_audio=verify_full_audio,
            )
        except EvidenceSourceError as exc:
            raise ManagedVoiceEvidenceError(str(exc)) from exc
        if audio.overlap_status != "no_overlap":
            raise ManagedVoiceEvidenceError("speaker overlap is not ruled out")
        checkpoint()
        latest = self.document_store.load_document(recording_id)
        latest_projection = project_recording_document(latest)
        if (
            latest.revision != document.revision
            or latest.source_sha256 != document.source_sha256
            or latest_projection["projection_digest"] != projection["projection_digest"]
        ):
            raise DocumentConflictError(
                "recording changed while resolving source audio"
            )
        if not _sha(audio.source_audio_sha256) or not _sha(
            audio.canonical_pcm.metadata.sha256
        ):
            raise ManagedVoiceEvidenceError("source audio digest is unavailable")
        speaker_label = decision["name"].strip()[:80]
        original_label = (
            entry.cluster_label.strip()
            if isinstance(entry.cluster_label, str) and entry.cluster_label.strip()
            else entry.speaker.strip()
            if isinstance(entry.speaker, str) and entry.speaker.strip()
            else None
        )
        corrected_from = (
            original_label
            if original_label and original_label.casefold() != speaker_label.casefold()
            else None
        )
        fields = {
            "source_kind": "exact",
            "recording_id": recording_id,
            "entry_id": entry_id,
            "source_digest": entry.source_digest,
            "document_revision": document.revision,
            "projection_digest": projection["projection_digest"],
            "turn_audio_map_digest": audio.turn_audio_map_digest,
            "source": audio.source,
            "channel": audio.source,
            "segment_id": audio.segment_id,
            "audio_asset_id": audio.audio_asset_id,
            "start_frame": audio.start_frame,
            "end_frame": audio.end_frame,
            "sample_rate": audio.sample_rate,
            "channels": audio.channels,
            "source_audio_sha256": audio.source_audio_sha256,
            "stored_asset_sha256": audio.stored_asset_sha256,
            "source_audio_identity": list(audio.source_audio_identity),
            "stored_asset_identity": list(audio.stored_asset_identity),
            "pcm_sha256": audio.canonical_pcm.metadata.sha256,
            "library_person_id": person_id,
            "remember": decision.get("remember") is True,
            "human_confirmed": True,
            "speaker_label": speaker_label,
            "speaker_corrected_from": corrected_from,
            "overlap_status": audio.overlap_status,
            "precision": audio.precision,
        }
        fields["evidence_digest"] = compute_entry_digest(fields)
        return ResolvedVoiceEvidence(
            canonical_pcm=audio.canonical_pcm,
            recording_id=recording_id,
            entry_id=entry_id,
            document_revision=document.revision,
            source_digest=entry.source_digest,
            projection_digest=projection["projection_digest"],
            turn_audio_map_digest=audio.turn_audio_map_digest,
            evidence_digest=fields["evidence_digest"],
            library_person_id=person_id or "",
            human_confirmed=True,
            remember=decision.get("remember") is True,
            speaker_label=speaker_label,
            speaker_corrected_from=corrected_from,
            overlap_status=audio.overlap_status,
            duration_s=audio.frame_count / audio.sample_rate,
            source=audio.source,
            channel=audio.source,
            segment_id=audio.segment_id,
            audio_asset_id=audio.audio_asset_id,
            source_start_frame=audio.start_frame,
            frame_count=audio.frame_count,
            sample_rate=audio.sample_rate,
            channels=audio.channels,
            source_audio_sha256=audio.source_audio_sha256,
            _binding=fields,
        )

    def _entry(self, document, entry_id: str):
        if (
            document.has_conflict
            or document.is_read_only
            or not document.correction_state_available
        ):
            raise ManagedVoiceEvidenceError("recording corrections are unavailable")
        entry = next(
            (row for row in document.entries if row.entry_id == entry_id), None
        )
        if (
            entry is None
            or entry.entry_type != "transcript"
            or entry.is_deleted
            or entry.entry_id != f"line_{entry.line_index}"
        ):
            raise ManagedVoiceEvidenceError("unknown or deleted transcript passage")
        return entry

    def _validate_locator(self, locator: object) -> dict:
        if not isinstance(locator, dict) or set(locator) != _LOCATOR_FIELDS:
            raise ManagedVoiceEvidenceError("invalid persisted source locator")
        result = json.loads(json.dumps(locator, sort_keys=True))
        for key in (
            "recording_id",
            "entry_id",
            "source",
            "channel",
            "segment_id",
            "audio_asset_id",
            "library_person_id",
            "speaker_label",
            "precision",
        ):
            _bounded_text(result[key], key, 256)
        for key in (
            "source_digest",
            "projection_digest",
            "turn_audio_map_digest",
            "evidence_digest",
            "source_audio_sha256",
            "stored_asset_sha256",
            "pcm_sha256",
        ):
            if not _sha(result[key]):
                raise ManagedVoiceEvidenceError(f"invalid {key}")
        for key in (
            "document_revision",
            "start_frame",
            "end_frame",
            "sample_rate",
            "channels",
        ):
            if type(result[key]) is not int or result[key] < 0:
                raise ManagedVoiceEvidenceError(f"invalid {key}")
        for key in ("source_audio_identity", "stored_asset_identity"):
            value = result[key]
            if (
                not isinstance(value, list)
                or len(value) != 5
                or any(type(item) is not int or item < 0 for item in value)
            ):
                raise ManagedVoiceEvidenceError(f"invalid {key}")
        if (
            result["source_kind"] != "exact"
            or result["source"] not in {"mic", "sys"}
            or result["channel"] != result["source"]
            or result["human_confirmed"] is not True
            or result["remember"] is not True
            or result["overlap_status"] != "no_overlap"
            or result["start_frame"] >= result["end_frame"]
            or result["sample_rate"] <= 0
            or result["channels"] not in (1, 2)
            or result["precision"] not in {"exact", "stt_chunk"}
        ):
            raise ManagedVoiceEvidenceError("source locator is not eligible")
        base = {key: value for key, value in result.items() if key != "evidence_digest"}
        if compute_entry_digest(base) != result["evidence_digest"]:
            raise ManagedVoiceEvidenceError("source locator digest mismatch")
        return result

    def _require_saved_person(self, person_id: str) -> None:
        if self.lifecycle is not None:
            checker = getattr(self.lifecycle, "has_person", None)
            if callable(checker):
                if checker(person_id):
                    return
                raise ManagedVoiceEvidenceError("saved person is unavailable")
        from scarecrow.speaker_identities import get_identity_store

        identities = get_identity_store(self.document_store.recordings_root)
        if identities is None or identities.get_person(person_id) is None:
            raise ManagedVoiceEvidenceError("saved person is unavailable")
