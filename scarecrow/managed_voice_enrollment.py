"""Preview and guard local voice-reference enrollment from corrected speech."""

from __future__ import annotations

import copy
import hashlib
import re
import threading
from collections.abc import Callable
from dataclasses import asdict, dataclass, is_dataclass
from datetime import date
from time import monotonic

import numpy as np

from scarecrow.live_speaker_embedder import ProcessEmbedder
from scarecrow.managed_voice_enrollment_scoring import (
    EnrollmentError,
    EnrollmentModelPin,
    corrected_origins,
    digest,
    evidence_fingerprint,
    field,
    model_pin,
    pcm_array,
    result_counts,
    validate_evidence,
    validate_library,
    vector,
)
from scarecrow.speaker_library import SampleMeta, SpeakerLibrary
from scarecrow.speaker_library.primitives import (
    EMBEDDING_MODEL_ID,
    MAX_SAMPLES_PER_PERSON,
    MIN_REFERENCE_SECONDS,
    _make_sample_id,
)

MAX_HOLDOUTS = 16
MAX_PREVIEWS = 8
PREVIEW_TTL_SECONDS = 15 * 60
MAX_LIBRARY_BYTES = 16 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class _Prepared:
    person_id: str
    enrollment: dict
    holdouts: tuple[dict, ...]
    member_id: str
    guard: object
    model_pin: EnrollmentModelPin
    vector: np.ndarray
    evidence_fingerprints: tuple[dict, ...]
    locators: tuple[dict, ...]
    related_person_ids: tuple[str, ...]
    recording_ids: tuple[str, ...]
    result: dict
    preview_digest: str
    generation: int
    created_at: float


def _binding(value: object) -> dict:
    if not isinstance(value, dict) or set(value) != {"recording_id", "entry_id"}:
        raise EnrollmentError("invalid_evidence_selection")
    recording_id, entry_id = value["recording_id"], value["entry_id"]
    if not all(isinstance(item, str) and item for item in (recording_id, entry_id)):
        raise EnrollmentError("invalid_evidence_selection")
    try:
        bounded = all(
            len(item.encode("utf-8")) <= 256 for item in (recording_id, entry_id)
        )
    except UnicodeEncodeError as exc:
        raise EnrollmentError("invalid_evidence_selection") from exc
    if not bounded:
        raise EnrollmentError("invalid_evidence_selection")
    return {"recording_id": recording_id, "entry_id": entry_id}


def _library_revision(library: SpeakerLibrary) -> str:
    path = getattr(library, "_path", None)
    if path is None:
        raise EnrollmentError("library_unavailable")
    try:
        with path.open("rb") as stream:
            raw = stream.read(MAX_LIBRARY_BYTES + 1)
    except OSError as exc:
        raise EnrollmentError("library_unavailable") from exc
    if len(raw) > MAX_LIBRARY_BYTES:
        raise EnrollmentError("library_unavailable")
    return hashlib.sha256(raw).hexdigest()


def _guard_dict(guard: object) -> dict:
    if hasattr(guard, "as_dict"):
        value = guard.as_dict()
    elif is_dataclass(guard):
        value = asdict(guard)
    elif isinstance(guard, dict):
        value = guard
    else:
        raise EnrollmentError("invalid_lifecycle_guard")
    if not isinstance(value, dict):
        raise EnrollmentError("invalid_lifecycle_guard")
    return value


class ManagedVoiceEnrollment:
    """Prepare and apply enrollment from explicitly selected local passages.

    Expensive model work runs outside source and library locks. Production
    construction requires the runtime to provide an active-recording predicate.
    """

    def __init__(
        self,
        document_store,
        *,
        evidence=None,
        lifecycle=None,
        embedder_factory: Callable[[], object] | None = None,
        active_recording: Callable[[str], bool] | None = None,
    ) -> None:
        if evidence is None:
            from scarecrow.managed_voice_evidence import ManagedVoiceEvidence

            evidence = ManagedVoiceEvidence(document_store)
        if lifecycle is None:
            from scarecrow.voice_reference_lifecycle import ReferenceLifecycle

            lifecycle = ReferenceLifecycle(document_store.recordings_root)
        self._document_store = document_store
        self._evidence = evidence
        self._lifecycle = lifecycle
        self._embedder_factory = embedder_factory or ProcessEmbedder
        self._active_recording = active_recording
        self._lock = threading.RLock()
        self._previews: dict[str, _Prepared] = {}
        self._generation = 0

    def preview(self, person_id: str, enrollment: dict, holdouts: list[dict]) -> dict:
        """Return a revision- and evidence-bound before/after validation preview."""
        with self._lock:
            generation = self._generation
        prepared = None
        cached = False
        try:
            prepared = self._prepare(person_id, enrollment, holdouts, generation)
            self._require_inactive(prepared.recording_ids)
            with self._lock:
                self._purge_expired_locked()
                if generation != self._generation:
                    self._wipe(prepared.vector)
                    return self._refusal("stale_preview")
                previous = self._previews.pop(prepared.preview_digest, None)
                if previous is not None:
                    self._wipe(previous.vector)
                if prepared.result.get("can_apply") is True:
                    self._previews[prepared.preview_digest] = prepared
                    cached = True
                else:
                    self._wipe(prepared.vector)
                while len(self._previews) > MAX_PREVIEWS:
                    evicted = self._previews.pop(next(iter(self._previews)))
                    self._wipe(evicted.vector)
            return copy.deepcopy(prepared.result)
        except EnrollmentError as exc:
            if prepared is not None:
                if cached:
                    self._discard_preview(prepared.preview_digest)
                else:
                    self._wipe(prepared.vector)
            return self._refusal(str(exc))
        except Exception as exc:
            if prepared is not None:
                if cached:
                    self._discard_preview(prepared.preview_digest)
                else:
                    self._wipe(prepared.vector)
            return self._refusal(self._safe_reason(exc))

    def apply(
        self,
        person_id: str,
        enrollment: dict,
        holdouts: list[dict],
        preview_digest: str,
        confirmed: bool,
    ) -> dict:
        """Revalidate the preview and append one sample under lifecycle guards."""
        if type(confirmed) is not bool or not confirmed:
            if confirmed is False and isinstance(preview_digest, str):
                self._discard_preview(preview_digest)
            return {"schema": "reference_change_result_v1", "applied": False}
        if not isinstance(preview_digest, str) or not re.fullmatch(
            r"[0-9a-f]{64}", preview_digest
        ):
            return {"schema": "reference_change_result_v1", "applied": False}
        if not isinstance(holdouts, list) or not 2 <= len(holdouts) <= MAX_HOLDOUTS:
            return {"schema": "reference_change_result_v1", "applied": False}
        try:
            requested_enrollment = _binding(enrollment)
            requested_holdouts = tuple(_binding(item) for item in holdouts)
        except (EnrollmentError, TypeError, ValueError):
            return {"schema": "reference_change_result_v1", "applied": False}
        with self._lock:
            self._purge_expired_locked()
            prepared = self._previews.get(preview_digest)
            current_generation = self._generation
        if prepared is None:
            # Applying an expired/evicted preview must never trigger long model
            # inference on the action path or manufacture a fresh receipt.
            return {"schema": "reference_change_result_v1", "applied": False}
        if prepared.generation != current_generation:
            self._discard_preview(preview_digest)
            return {"schema": "reference_change_result_v1", "applied": False}
        if (
            prepared.preview_digest != preview_digest
            or prepared.person_id != person_id
            or prepared.enrollment != requested_enrollment
            or prepared.holdouts != requested_holdouts
            or prepared.result.get("can_apply") is not True
        ):
            return {"schema": "reference_change_result_v1", "applied": False}
        ids = [
            (item["recording_id"], item["entry_id"])
            for item in (prepared.enrollment, *prepared.holdouts)
        ]
        try:
            self._require_inactive(recording for recording, _entry in ids)
            with self._evidence.lock_locators(prepared.locators) as current:
                current_evidence = tuple(current[key] for key in ids)
                if (
                    tuple(map(evidence_fingerprint, current_evidence))
                    != prepared.evidence_fingerprints
                ):
                    self._discard_preview(preview_digest)
                    return {"schema": "reference_change_result_v1", "applied": False}
                self._require_generation(prepared.generation)
                self._require_inactive(recording for recording, _entry in ids)
                meta = self._sample_meta(
                    prepared.enrollment, current_evidence[0], prepared.model_pin
                )
                result = self._lifecycle.add_reference(
                    person_id,
                    prepared.member_id,
                    np.asarray(prepared.vector, dtype=np.float64),
                    meta,
                    current_evidence[0].locator,
                    preview_digest=preview_digest,
                    expected_guard=prepared.guard,
                )
            if result.get("applied") is True:
                # The library is part of every preview's scoring baseline.
                # A successful append invalidates every in-flight receipt and
                # wipes candidate vectors for proposals built on the old one.
                self.invalidate()
            else:
                self._discard_preview(preview_digest)
            return result
        except Exception:
            self._discard_preview(preview_digest)
            return {"schema": "reference_change_result_v1", "applied": False}

    def invalidate(
        self,
        *,
        person_id: str | None = None,
        recording_ids: list[str] | tuple[str, ...] | set[str] | None = None,
    ) -> None:
        """Erase pending candidate vectors touched by person or passage changes.

        Calling without filters clears every pending preview. Invoke after a
        successful lifecycle or recording-document mutation.
        """
        recording_set = set(recording_ids or ())
        clear_all = person_id is None and recording_ids is None
        if not clear_all and person_id is None and not recording_set:
            return
        with self._lock:
            self._generation += 1
            for key, prepared in tuple(self._previews.items()):
                matches = (
                    clear_all
                    or (
                        person_id is not None
                        and person_id in prepared.related_person_ids
                    )
                    or bool(recording_set.intersection(prepared.recording_ids))
                )
                if not matches and (person_id is not None or recording_set):
                    continue
                self._previews.pop(key, None)
                self._wipe(prepared.vector)

    def _discard_preview(self, preview_digest: str) -> None:
        with self._lock:
            prepared = self._previews.pop(preview_digest, None)
            if prepared is not None:
                self._wipe(prepared.vector)

    def _purge_expired_locked(self) -> None:
        cutoff = monotonic() - PREVIEW_TTL_SECONDS
        for key, prepared in tuple(self._previews.items()):
            if prepared.created_at < cutoff:
                self._previews.pop(key, None)
                self._wipe(prepared.vector)

    def _require_generation(self, expected: int) -> None:
        with self._lock:
            if self._generation != expected:
                raise EnrollmentError("stale_preview")

    @staticmethod
    def _wipe(vector_data: np.ndarray) -> None:
        """Zero an in-memory candidate as soon as its preview is discarded."""
        if isinstance(vector_data, np.ndarray):
            vector_data.fill(0.0)

    def _prepare(
        self, person_id: str, enrollment: dict, holdouts: list[dict], generation: int
    ) -> _Prepared:
        if not isinstance(person_id, str) or not person_id:
            raise EnrollmentError("invalid_person")
        try:
            if len(person_id.encode("utf-8")) > 256:
                raise EnrollmentError("invalid_person")
        except UnicodeEncodeError as exc:
            raise EnrollmentError("invalid_person") from exc
        enrollment = _binding(enrollment)
        if not isinstance(holdouts, list) or not 2 <= len(holdouts) <= MAX_HOLDOUTS:
            raise EnrollmentError("insufficient_holdouts")
        holdouts = [_binding(item) for item in holdouts]
        bindings = (enrollment, *holdouts)
        keys = [(item["recording_id"], item["entry_id"]) for item in bindings]
        if len(set(keys)) != len(keys) or len(
            {item["recording_id"] for item in bindings}
        ) != len(bindings):
            raise EnrollmentError("holdouts_must_use_disjoint_recordings")
        self._require_inactive(item["recording_id"] for item in bindings)
        evidence = tuple(self._evidence.resolve(*key) for key in keys)
        if any(item is None for item in evidence):
            raise EnrollmentError("source_evidence_unavailable")
        enrollment_error = validate_evidence(
            evidence[0], person_id, minimum_duration_seconds=MIN_REFERENCE_SECONDS
        )
        if enrollment_error:
            raise EnrollmentError(enrollment_error)
        labels = tuple(field(item, "library_person_id") for item in evidence[1:])
        if any(not isinstance(label, str) or not label for label in labels):
            raise EnrollmentError("holdout_person_binding_missing")
        for item, label in zip(evidence[1:], labels, strict=True):
            reason = validate_evidence(item, label)
            if reason:
                raise EnrollmentError(reason)
        if not any(label == person_id for label in labels) or not any(
            label != person_id for label in labels
        ):
            raise EnrollmentError("need_same_and_different_person_holdouts")
        audio_digests = [field(item, "source_audio_sha256") for item in evidence]
        if len(set(audio_digests)) != len(audio_digests):
            raise EnrollmentError("source_recordings_not_independent")

        target = self._lifecycle.enrollment_target(person_id)
        member_id = field(target, "member_id")
        if not isinstance(member_id, str) or not member_id:
            raise EnrollmentError("target_member_unavailable")
        library = SpeakerLibrary.load(
            self._document_store.recordings_root / "known_speakers.json",
            current_model=EMBEDDING_MODEL_ID,
        )
        speakers, historical_sessions = validate_library(library)
        target_samples = speakers.get(member_id)
        if not isinstance(target_samples, list):
            raise EnrollmentError("target_member_missing")
        # The lifecycle count covers every source member linked to this person.
        sample_count = field(target, "person_sample_count")
        if type(sample_count) is not int or sample_count < len(target_samples):
            raise EnrollmentError("target_member_unavailable")
        if sample_count >= MAX_SAMPLES_PER_PERSON:
            raise EnrollmentError("capacity_full")
        if any(item["recording_id"] in historical_sessions for item in bindings[1:]):
            raise EnrollmentError("holdout_overlaps_historical_training")
        if enrollment["recording_id"] in historical_sessions:
            raise EnrollmentError("enrollment_source_already_in_library")
        if _library_revision(library) != field(target, "library_revision"):
            raise EnrollmentError("library_changed_before_preview")
        existing_fingerprints = set(
            field(target, "existing_reference_fingerprints", [])
        )
        if any(
            field(item, "evidence_digest") in existing_fingerprints for item in evidence
        ):
            raise EnrollmentError("duplicate_evidence")
        target_ids = sorted(sample["sample_id"] for sample in target_samples)
        if target_ids != sorted(field(target, "target_sample_ids", [])):
            raise EnrollmentError("target_member_changed_before_preview")
        member_to_person = self._member_identity_map()
        if member_to_person.get(member_id) != person_id:
            raise EnrollmentError("target_member_identity_mismatch")

        embedder = self._embedder_factory()
        vectors = []
        try:
            for item in evidence:
                self._require_generation(generation)
                self._require_inactive(value["recording_id"] for value in bindings)
                vectors.append(vector(embedder, item))
            self._require_generation(generation)
            model = model_pin(embedder)
        except Exception:
            for embedded in vectors:
                embedded.fill(0.0)
            raise
        finally:
            close = getattr(embedder, "close", None)
            if callable(close):
                close()
        self._require_inactive(item["recording_id"] for item in bindings)
        vectors = tuple(vectors)
        before_library = copy.deepcopy(library)
        after_library = copy.deepcopy(library)
        sample_id = _make_sample_id(member_id, enrollment["recording_id"], vectors[0])
        if any(sample["sample_id"] == sample_id for sample in target_samples):
            raise EnrollmentError("duplicate_sample")
        meta = self._sample_meta(enrollment, evidence[0], model)
        after_library._speakers[member_id].append(
            {
                "sample_id": sample_id,
                "embedding": vectors[0],
                "meta": asdict(meta),
            }
        )
        # Existing samples from reviewed holdouts must not leak into scoring.
        # The selected enrollment excerpt is intentionally added to the
        # after-library, so excluding that source would hide the new sample.
        origins = corrected_origins(evidence[1:])
        before = result_counts(
            before_library,
            vectors[1:],
            labels,
            member_to_person,
            person_id,
            origins,
        )
        after = result_counts(
            after_library,
            vectors[1:],
            labels,
            member_to_person,
            person_id,
            origins,
        )
        conflicts = []
        if after["correct"] < before["correct"] or after["wrong"] > before["wrong"]:
            conflicts.append("validation_regression")
        if after["false_accepts"] > 0:
            conflicts.append("negative_holdout_matches_target")
        positive_count = sum(label == person_id for label in labels)
        if after["positive_correct"] != positive_count:
            conflicts.append("insufficient_positive_validation")
        fingerprints = tuple(evidence_fingerprint(item) for item in evidence)
        locators = tuple(item.locator for item in evidence)
        guard = self._lifecycle.make_enrollment_guard(
            person_id=person_id,
            target=target,
            evidence=fingerprints,
            positive_partition=tuple(label == person_id for label in labels),
            model_pin=model.as_dict(),
        )
        core = {
            "person_id": person_id,
            "member_id": member_id,
            "target": target,
            "guard": _guard_dict(guard),
            "evidence": fingerprints,
            "model_pin": model.as_dict(),
            "vector_digests": tuple(
                hashlib.sha256(value.astype("<f8", copy=False).tobytes()).hexdigest()
                for value in vectors
            ),
            "before": before,
            "after": after,
            "candidate_sample_id": sample_id,
        }
        preview_digest = digest(core)
        result = {
            "schema": "managed_enrollment_preview_v1",
            "preview_digest": preview_digest,
            "can_apply": not conflicts,
            "reason": conflicts[0] if conflicts else None,
            "conflicts": conflicts,
            "before": before,
            "after": after,
            "model_compatibility": "legacy_checkpoint_unverified",
            "model_pin": model.as_dict(),
        }
        prepared_vector = vectors[0].copy()
        for embedded in vectors:
            embedded.fill(0.0)
        return _Prepared(
            person_id,
            enrollment,
            tuple(holdouts),
            member_id,
            guard,
            model,
            prepared_vector,
            fingerprints,
            locators,
            tuple(sorted({person_id, *labels})),
            tuple(item["recording_id"] for item in bindings),
            result,
            preview_digest,
            generation,
            monotonic(),
        )

    def _member_identity_map(self) -> dict[str, str]:
        from scarecrow.speaker_identities import get_identity_store

        store = get_identity_store(self._document_store.recordings_root)
        catalog = store.catalog() if store is not None else {"people": []}
        result = {}
        for person in catalog.get("people", []):
            person_id = person.get("person_id")
            if not isinstance(person_id, str):
                continue
            for member in person.get("members", []):
                member_id = member.get("member_id")
                if (
                    member.get("source") == "known_speakers"
                    and member.get("continuity_status") == "valid"
                    and person.get("suggestions_enabled") is True
                    and isinstance(member_id, str)
                ):
                    if member_id in result:
                        raise EnrollmentError("ambiguous_member_identity")
                    result[member_id] = person_id
        return result

    @staticmethod
    def _sample_meta(
        binding: dict, evidence: object, pin: EnrollmentModelPin
    ) -> SampleMeta:
        _mono, duration_s = pcm_array(evidence)
        return SampleMeta(
            session=binding["recording_id"],
            date=date.today().isoformat(),
            duration_s=duration_s,
            similarity_at_admission=None,
            embedding_model=pin.model_id,
        )

    def _require_inactive(self, recording_ids) -> None:
        if self._active_recording is None:
            raise EnrollmentError("recording_activity_unavailable")
        for recording_id in set(recording_ids):
            try:
                active = self._active_recording(recording_id)
            except Exception as exc:
                raise EnrollmentError("recording_activity_unavailable") from exc
            if type(active) is not bool or active:
                raise EnrollmentError("recording_active_or_unknown")

    @staticmethod
    def _safe_reason(exc: Exception) -> str:
        message = str(exc).lower()
        for marker, reason in (
            ("stale", "stale_preview"),
            ("capacity", "capacity_full"),
            ("duplicate", "duplicate_or_admission_conflict"),
            ("model", "unsupported_model_pin"),
            ("overlap", "overlap_unverified"),
            ("source", "source_evidence_unavailable"),
        ):
            if marker in message:
                return reason
        return "enrollment_unavailable"

    @staticmethod
    def _refusal(reason: str) -> dict:
        empty = {"correct": 0, "wrong": 0, "rejected": 0}
        return {
            "schema": "managed_enrollment_preview_v1",
            "preview_digest": None,
            "can_apply": False,
            "reason": reason,
            "conflicts": [reason],
            "before": dict(empty),
            "after": dict(empty),
        }
