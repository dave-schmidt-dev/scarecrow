"""Managed, reversible edits to local speaker-reference libraries."""

from __future__ import annotations

import copy
import math
from dataclasses import asdict
from pathlib import Path

import numpy as np

from scarecrow.speaker_identity_model import validate_bounded_text
from scarecrow.speaker_library import (
    EMBEDDING_DIM,
    EMBEDDING_MODEL_ID,
    MAX_SAMPLES_PER_PERSON,
    SampleMeta,
    _make_sample_id,
)
from scarecrow.speaker_library.matching import validate_admission
from scarecrow.speaker_library.persistence import read_library_data
from scarecrow.speaker_library.primitives import _count_person_samples
from scarecrow.voice_reference_lifecycle_model import (
    _SHA256,
    EnrollmentGuard,
    ReferenceLifecycleError,
    StaleLifecyclePreview,
    _digest,
    _identity_data,
    _index_key,
    _library_bytes,
    _locator,
    _managed_reference_id,
    _person,
    _validate_model_pin,
    _voice_data,
    make_enrollment_guard,
)
from scarecrow.voice_reference_lifecycle_ops import LifecycleOpsMixin
from scarecrow.voice_reference_lifecycle_storage import (
    apply_targeted_transaction,
    canonical_source_locks,
    read_state,
    serialize_state,
    store_guard,
)


class ReferenceLifecycle(LifecycleOpsMixin):
    """Own private exact locators, bounded undo, and guarded source changes."""

    def __init__(self, root: Path | str, evidence=None) -> None:
        self.root = Path(root).expanduser().resolve()
        self._evidence = evidence

    def _evidence_service(self):
        if self._evidence is None:
            from scarecrow.managed_voice_evidence import ManagedVoiceEvidence
            from scarecrow.recording_document_store import RecordingDocumentStore

            self._evidence = ManagedVoiceEvidence(
                RecordingDocumentStore(self.root), lifecycle=self
            )
        return self._evidence

    def has_person(self, person_id: str) -> bool:
        """Whether a live person ID exists in the current identity namespace."""
        try:
            person_id = validate_bounded_text(person_id, "person_id")
        except ValueError:
            return False
        with store_guard(self.root):
            data = _identity_data(self.root)
            return bool(data and person_id in data["people"])

    def references(self, person_id: str) -> dict:
        """Return bounded vector-free reference rows for an active person."""
        person_id = validate_bounded_text(person_id, "person_id")
        with store_guard(self.root):
            person, known, voice, state, _identity = self._read_snapshot(person_id)
            rows = self._reference_rows(person, known, voice, state)
            undo_available = self._undo_is_current(
                person_id, known, voice, state, _identity
            )
        source_cache: dict[str, dict[str, str]] = {}
        for row in rows:
            recording_id = row.pop("_recording_id", None)
            if isinstance(recording_id, str):
                if recording_id not in source_cache:
                    source_cache[recording_id] = self._recording_source(recording_id)
                row.update(source_cache[recording_id])
            row["playable"] = False
            locator = row.pop("_locator", None)
            if row["source_kind"] == "exact" and locator is not None:
                try:
                    resolved = self._evidence_service().resolve_locator(locator)
                    row["playable"] = bool(resolved)
                except Exception:
                    row["playable"] = False
                if not self._reference_still_owned(person_id, row["reference_id"]):
                    row["playable"] = False
            for key in tuple(row):
                if key.startswith("_"):
                    row.pop(key, None)
        exact_seconds = sum(
            row.get("duration_seconds", 0.0)
            for row in rows
            if row["source_kind"] == "exact"
        )
        return {
            "schema": "managed_references_v1",
            "references": rows,
            "exact_seconds": float(exact_seconds),
            "legacy_count": sum(row["source_kind"] == "legacy" for row in rows),
            "undo_available": undo_available,
        }

    def _reference_still_owned(self, person_id: str, reference_id: str) -> bool:
        with store_guard(self.root):
            try:
                person, known, voice, state, _identity = self._read_snapshot(person_id)
            except ReferenceLifecycleError:
                return False
            return any(
                row["reference_id"] == reference_id
                for row in self._reference_rows(person, known, voice, state)
            )

    def locator_binding(self, person_id: str, reference_id: str) -> dict | None:
        """Return a path-free binding without opening documents or audio.

        Callers must resolve the binding through ManagedVoiceEvidence before
        using it as audio or enrollment evidence.
        """
        person_id = validate_bounded_text(person_id, "person_id")
        reference_id = validate_bounded_text(reference_id, "reference_id")
        with store_guard(self.root):
            try:
                person, known, voice, state, _identity = self._read_snapshot(person_id)
            except ReferenceLifecycleError:
                return None
            row = next(
                (
                    item
                    for item in self._reference_rows(person, known, voice, state)
                    if item["reference_id"] == reference_id
                    and item["source_kind"] == "exact"
                ),
                None,
            )
            binding = row.get("_locator") if row else None
            return copy.deepcopy(binding) if binding is not None else None

    def reference_owns_locator(
        self, person_id: str, reference_id: str, locator: dict
    ) -> bool:
        """Confirm current identity ownership without reading recording audio."""
        try:
            person_id = validate_bounded_text(person_id, "person_id")
            reference_id = validate_bounded_text(reference_id, "reference_id")
            binding = _locator(locator)
        except (ReferenceLifecycleError, ValueError):
            return False
        if binding["library_person_id"] != person_id:
            return False
        with store_guard(self.root):
            try:
                person, known, voice, state, _identity = self._read_snapshot(person_id)
            except ReferenceLifecycleError:
                return False
            return any(
                row["reference_id"] == reference_id
                and row["source_kind"] == "exact"
                and row.get("_locator") == binding
                for row in self._reference_rows(person, known, voice, state)
            )

    def locator(self, person_id: str, reference_id: str) -> dict | None:
        """Return a fresh trusted exact binding, never a filesystem path."""
        person_id = validate_bounded_text(person_id, "person_id")
        reference_id = validate_bounded_text(reference_id, "reference_id")
        binding = self.locator_binding(person_id, reference_id)
        if binding is None:
            return None
        try:
            resolved = self._evidence_service().resolve_locator(binding)
        except Exception:
            return None
        if not resolved or not self.reference_owns_locator(
            person_id, reference_id, binding
        ):
            return None
        return copy.deepcopy(binding)

    def deleted_people(self) -> list[dict]:
        """List recoverable deleted profiles without exposing private undo data."""
        with store_guard(self.root):
            identity = _identity_data(self.root)
            known = read_library_data(self.root / "known_speakers.json")
            if known is None:
                known = {
                    "version": 1,
                    "embedding_model": EMBEDDING_MODEL_ID,
                    "thresholds": {"T_high": 0.7, "T_low": 0.55},
                    "speakers": {},
                }
            voice = _voice_data(self.root)
            state = read_state(self.root)
            self._validate_state(state)
            rows = []
            for person_id, record in sorted(state["deleted_people"].items()):
                rows.append(
                    {
                        "person_id": person_id,
                        "display_name": record["display_name"],
                        "undo_available": self._undo_is_current(
                            person_id, known, voice, state, identity
                        ),
                    }
                )
            return rows

    def preview(
        self,
        person_id: str,
        operation: str,
        reference_id: str | None = None,
    ) -> dict:
        """Preview targeted impact and bind it to currently touched evidence."""
        person_id = validate_bounded_text(person_id, "person_id")
        self._validate_operation(operation, reference_id)
        with store_guard(self.root):
            plan = self._build_plan(person_id, operation, reference_id)
            digest = self._preview_digest(person_id, operation, reference_id, plan)
            affected_people = 1 if plan.get("person") is not None else 0
            if (
                plan.get("kind") == "undo"
                and plan.get("undo", {}).get("kind") == "delete_person"
            ):
                affected_people = 1
            return {
                "schema": "reference_change_preview_v1",
                "preview_digest": digest,
                "affected_references": len(plan["references"]),
                "affected_people": affected_people,
                "operation": operation,
            }

    def apply(
        self,
        person_id: str,
        operation: str,
        preview_digest: str,
        confirmed: bool,
        reference_id: str | None = None,
    ) -> dict:
        """Apply a confirmed preview as a recoverable targeted transaction."""
        person_id = validate_bounded_text(person_id, "person_id")
        self._validate_operation(operation, reference_id)
        if type(confirmed) is not bool or not confirmed:
            raise ReferenceLifecycleError("explicit confirmation is required")
        if not isinstance(preview_digest, str) or not _SHA256.fullmatch(preview_digest):
            raise ReferenceLifecycleError("preview digest is invalid")
        with store_guard(self.root, create=True):  # noqa: SIM117
            with canonical_source_locks(self.root):
                plan = self._build_plan(person_id, operation, reference_id)
                current_digest = self._preview_digest(
                    person_id, operation, reference_id, plan
                )
                if current_digest != preview_digest:
                    raise StaleLifecyclePreview(
                        "the saved evidence changed; preview again"
                    )
                changes, next_state = self._apply_plan(person_id, operation, plan)
                encoded_state = serialize_state(next_state)
                changes["voice_reference_lifecycle.json"] = encoded_state
                apply_targeted_transaction(self.root, changes)
        return {"schema": "reference_change_result_v1", "applied": True}

    def enrollment_target(self, person_id: str) -> dict:
        """Resolve one valid V1 member and return its revision-bound write guard."""
        person_id = validate_bounded_text(person_id, "person_id")
        with store_guard(self.root):
            return copy.deepcopy(
                self._enrollment_target_with_person_state_unlocked(person_id)
            )

    def _person_sample_state_unlocked(self, person_id: str) -> tuple[int, dict]:
        """Return aggregate count and linked voice rows for a saved person."""
        identity = _identity_data(self.root)
        if identity is None or person_id not in identity["people"]:
            raise ReferenceLifecycleError("person is no longer available")
        person = _person(person_id, identity["people"][person_id])
        known = read_library_data(self.root / "known_speakers.json")
        known_speakers = known["speakers"] if isinstance(known, dict) else {}
        voice = _voice_data(self.root)
        member_refs = [(member.source, member.member_id) for member in person.members]
        count = _count_person_samples(member_refs, known_speakers, voice["references"])
        linked_voice_references = {
            member_id: voice["references"].get(member_id)
            for source, member_id in member_refs
            if source == "voice_references"
        }
        return count, linked_voice_references

    def _enrollment_target_with_person_state_unlocked(self, person_id: str) -> dict:
        """Bind a preview guard to current samples across all linked members."""
        target = self._enrollment_target_unlocked(person_id)
        sample_count, voice_references = self._person_sample_state_unlocked(person_id)
        target["person_sample_count"] = sample_count
        target["locator_index_revision"] = _digest(
            {
                "lifecycle_references": target["locator_index_revision"],
                "person_voice_references": voice_references,
            }
        )
        return target

    @staticmethod
    def make_enrollment_guard(
        person_id: str,
        target: dict,
        evidence: list[dict] | tuple[dict, ...],
        positive_partition: object,
        model_pin: dict[str, str],
    ) -> EnrollmentGuard:
        """Create the serializable enrollment guard from its reviewed inputs."""
        return make_enrollment_guard(
            person_id, target, evidence, positive_partition, model_pin
        )

    def add_reference(
        self,
        person_id: str,
        member_id: str,
        embedding: np.ndarray,
        meta: SampleMeta | dict,
        locator: dict,
        *,
        preview_digest: str,
        expected_guard: EnrollmentGuard | dict,
    ) -> dict:
        """Append a fresh exact sample without eviction or schema promotion."""
        person_id = validate_bounded_text(person_id, "person_id")
        member_id = validate_bounded_text(member_id, "member_id")
        binding = _locator(locator)
        if binding["library_person_id"] != person_id:
            raise ReferenceLifecycleError(
                "exact evidence is assigned to another person"
            )
        guard = self._guard_dict(expected_guard)
        if not isinstance(preview_digest, str) or not _SHA256.fullmatch(preview_digest):
            raise ReferenceLifecycleError("enrollment preview digest is invalid")
        vector = np.asarray(embedding, dtype=np.float64)
        if vector.shape != (EMBEDDING_DIM,) or not np.isfinite(vector).all():
            raise ReferenceLifecycleError("enrollment embedding has invalid dimensions")
        norm = float(np.linalg.norm(vector))
        if not math.isfinite(norm) or norm <= 0:
            raise ReferenceLifecycleError("enrollment embedding has invalid norm")
        if isinstance(meta, dict):
            try:
                meta = SampleMeta(**meta)
            except (TypeError, ValueError) as exc:
                raise ReferenceLifecycleError("enrollment metadata is invalid") from exc
        if (
            not isinstance(meta, SampleMeta)
            or meta.embedding_model != EMBEDDING_MODEL_ID
        ):
            raise ReferenceLifecycleError(
                "enrollment model does not match the V1 store"
            )
        if meta.session != binding["recording_id"]:
            raise ReferenceLifecycleError(
                "enrollment source does not match its metadata"
            )
        duration = (binding["end_frame"] - binding["start_frame"]) / binding[
            "sample_rate"
        ]
        if not math.isclose(
            meta.duration_s, duration, rel_tol=0.0, abs_tol=1 / binding["sample_rate"]
        ):
            raise ReferenceLifecycleError(
                "enrollment duration does not match its exact span"
            )
        sample = {
            "sample_id": _make_sample_id(member_id, meta.session, vector),
            "embedding": vector.tolist(),
            "meta": asdict(meta),
        }
        reason = validate_admission(vector, meta, EMBEDDING_MODEL_ID)
        if reason is not None:
            raise ReferenceLifecycleError(f"enrollment was refused: {reason}")
        with store_guard(self.root, create=True):  # noqa: SIM117
            with canonical_source_locks(self.root):
                target = self._enrollment_target_with_person_state_unlocked(person_id)
                if target["member_id"] != member_id or guard != self._guard_dict(
                    self._guard_from_target(guard, target)
                ):
                    raise StaleLifecyclePreview(
                        "enrollment target changed; preview again"
                    )
                if guard != self._guard_dict(guard):
                    raise StaleLifecyclePreview("enrollment preview guard is malformed")
                pin = guard["model_pin"]
                if not isinstance(pin, dict):
                    raise ReferenceLifecycleError("enrollment model pin is incomplete")
                pin = _validate_model_pin(pin)
                known_path = self.root / "known_speakers.json"
                known = read_library_data(known_path)
                if known is None or known["version"] != 1:
                    raise ReferenceLifecycleError(
                        "exact enrollment requires a V1 library"
                    )
                samples = known["speakers"].get(member_id)
                if not isinstance(samples, list):
                    raise StaleLifecyclePreview("selected speaker member disappeared")
                if sample["sample_id"] in {row["sample_id"] for row in samples}:
                    raise ReferenceLifecycleError("this sample is already enrolled")
                if target["person_sample_count"] >= MAX_SAMPLES_PER_PERSON:
                    raise ReferenceLifecycleError("speaker reference capacity is full")
                state = read_state(self.root)
                self._validate_state(state)
                evidence_fingerprint = _digest(sample)
                if binding["evidence_digest"] in set(
                    target["existing_reference_fingerprints"]
                ):
                    raise ReferenceLifecycleError(
                        "this source evidence is already enrolled"
                    )
                provenance_key = _index_key(
                    "known_speakers", member_id, sample["sample_id"]
                )
                if provenance_key in state["references"]:
                    raise ReferenceLifecycleError("this evidence is already enrolled")
                exact_id = _managed_reference_id(
                    person_id, "known_speakers", member_id, sample["sample_id"]
                )
                index_row = {
                    "source": "known_speakers",
                    "member_id": member_id,
                    "sample_id": sample["sample_id"],
                    "source_kind": "exact",
                    "locator": binding,
                    "evidence_fingerprint": evidence_fingerprint,
                    "model_pin": copy.deepcopy(pin),
                }
                if provenance_key in state["references"]:
                    raise ReferenceLifecycleError("reference identity already exists")
                samples.append(sample)
                state["references"][provenance_key] = index_row
                state["revision"] += 1
                state["undo"].pop(person_id, None)
                state["deleted_people"].pop(person_id, None)
                changes = {
                    "known_speakers.json": _library_bytes(known),
                    "voice_reference_lifecycle.json": serialize_state(state),
                }
                apply_targeted_transaction(self.root, changes)
        return {
            "schema": "reference_change_result_v1",
            "applied": True,
            "reference_id": exact_id,
            "revision": state["revision"],
        }

    def _guard_dict(self, value: EnrollmentGuard | dict) -> dict:
        if isinstance(value, EnrollmentGuard):
            data = value.as_dict()
        elif isinstance(value, dict):
            data = copy.deepcopy(value)
        else:
            raise ReferenceLifecycleError("enrollment guard is invalid")
        required = {
            "person_id",
            "identity_revision",
            "membership_fingerprint",
            "member_id",
            "target_sample_ids",
            "library_revision",
            "locator_index_revision",
            "evidence_fingerprints",
            "holdout_partition_digest",
            "model_pin",
            "existing_reference_fingerprints",
        }
        if set(data) != required:
            raise ReferenceLifecycleError("enrollment guard fields are invalid")
        if not isinstance(data["model_pin"], dict) or not isinstance(
            data["target_sample_ids"], (tuple, list)
        ):
            raise ReferenceLifecycleError("enrollment guard shape is invalid")
        return data
