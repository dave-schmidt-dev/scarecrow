"""Synthetic-only enrollment scoring and guarded publication tests."""

from __future__ import annotations

import json
import threading

import numpy as np
import pytest

from scarecrow.managed_voice_enrollment import ManagedVoiceEnrollment
from scarecrow.speaker_identities import SpeakerIdentityStore
from scarecrow.speaker_library import EMBEDDING_MODEL_ID, SampleMeta, SpeakerLibrary
from scarecrow.speaker_library.primitives import (
    MAX_SAMPLES_PER_PERSON,
    MIN_REFERENCE_SECONDS,
)
from scarecrow.voice_reference_lifecycle import (
    ReferenceLifecycle,
    StaleLifecyclePreview,
)
from tests._managed_voice_evidence_fixture import seed_voice_evidence_recording

_CHECKPOINT = "a" * 40
_CONFIG = "b" * 64


def _unit(index: int) -> np.ndarray:
    result = np.zeros(256, dtype=np.float32)
    result[index] = 1.0
    return result


class _ToneEmbedder:
    """Deterministic test-only encoder for two synthetic tone classes."""

    def __init__(self):
        self.pin = {
            "model_id": EMBEDDING_MODEL_ID,
            "checkpoint_revision": _CHECKPOINT,
            "config_digest": _CONFIG,
            "dimension": 256,
        }
        self.closed = False

    def embed(self, pcm, sample_rate):
        crossings = np.count_nonzero((pcm[:-1] <= 0) & (pcm[1:] > 0))
        frequency = crossings * sample_rate / max(1, len(pcm))
        return _unit(0 if frequency < 600 else 1)

    def close(self):
        self.closed = True


class _Factory:
    def __init__(self):
        self.instances = []

    def __call__(self):
        instance = _ToneEmbedder()
        self.instances.append(instance)
        return instance


def _library_and_people(
    root,
    *,
    target_count: int = 1,
    legacy_target_excess: int = 0,
    voice_target_reference: bool = False,
):
    path = root / "known_speakers.json"
    library = SpeakerLibrary.load(path)
    for index in range(target_count):
        assert library.admit(
            "target-member",
            _unit(0),
            SampleMeta(
                session=f"historical-target-{index}",
                date="2026-01-01",
                duration_s=10.0,
                similarity_at_admission=None,
                embedding_model=EMBEDDING_MODEL_ID,
            ),
        ).ok
    for index in range(legacy_target_excess):
        library._speakers["target-member"].append(
            {
                "sample_id": f"legacy-over-cap-{index}",
                "embedding": _unit(0).tolist(),
                "meta": {
                    "session": f"historical-over-cap-{index}",
                    "date": "2025-01-01",
                    "duration_s": 8.0,
                    "similarity_at_admission": None,
                    "embedding_model": EMBEDDING_MODEL_ID,
                },
            }
        )
    assert library.admit(
        "other-member",
        _unit(1),
        SampleMeta(
            session="historical-other",
            date="2026-01-01",
            duration_s=10.0,
            similarity_at_admission=None,
            embedding_model=EMBEDDING_MODEL_ID,
        ),
    ).ok
    library.save()
    if voice_target_reference:
        from scarecrow.diarizer.excerpt_embeddings import (
            ExcerptEmbedding,
            ExcerptProvenance,
        )
        from scarecrow.voice_reference_store import VoiceReferenceStore

        provenance = ExcerptProvenance(
            artifact_sha256="c" * 64,
            source_digest="d" * 64,
            source_start_frame=0,
            frame_count=160000,
            sample_rate=16000,
            channels=1,
            overlap_policy="no_overlap",
            model_id="synthetic-model",
            model_revision="synthetic-revision",
            config_digest="e" * 64,
            extraction_kind="excerpt",
            preprocessing_rev="synthetic-preprocessing",
            scoring_rev="synthetic-scoring",
            pcm_spec="scarecrow.canonical_pcm.v1",
        )
        VoiceReferenceStore(root / "voice_references.json").remember(
            "target-voice-reference",
            "Target",
            remember_on=True,
            confirmed=True,
            embedding=ExcerptEmbedding((1.0, 0.0), provenance),
        )
    identities = SpeakerIdentityStore(root)
    target_members = [{"source": "known_speakers", "member_id": "target-member"}]
    if voice_target_reference:
        target_members.append(
            {"source": "voice_references", "member_id": "target-voice-reference"}
        )
    target_id = identities.create_person("Target", members=target_members)
    other_id = identities.create_person(
        "Other", members=[{"source": "known_speakers", "member_id": "other-member"}]
    )
    return target_id, other_id


def _bound_passage(
    root, recording_id, person_id, tone_hz, *, frame_count: int = 160000
):
    store, evidence, _person, recording_id, entry_id = seed_voice_evidence_recording(
        root,
        recording_id=recording_id,
        person_id=person_id,
        tone_hz=tone_hz,
        frame_count=frame_count,
    )
    document = store.load_document(recording_id)
    evidence.bind_passage(
        recording_id,
        entry_id,
        person_id,
        expected_revision=document.revision,
        confirmed=True,
    )
    return store, evidence, {"recording_id": recording_id, "entry_id": entry_id}


def _case(
    root,
    *,
    target_count: int = 1,
    legacy_target_excess: int = 0,
    voice_target_reference: bool = False,
    enrollment_frame_count: int = 160000,
    holdout_frame_count: int = 160000,
):
    target_id, other_id = _library_and_people(
        root,
        target_count=target_count,
        legacy_target_excess=legacy_target_excess,
        voice_target_reference=voice_target_reference,
    )
    store, evidence, enrollment = _bound_passage(
        root, "enrollment-source", target_id, 440.0, frame_count=enrollment_frame_count
    )
    _positive_store, _positive_evidence, positive = _bound_passage(
        root, "positive-holdout", target_id, 455.0, frame_count=holdout_frame_count
    )
    _negative_store, _negative_evidence, negative = _bound_passage(
        root, "negative-holdout", other_id, 880.0, frame_count=holdout_frame_count
    )
    factory = _Factory()
    lifecycle = ReferenceLifecycle(root, evidence=evidence)
    service = ManagedVoiceEnrollment(
        store,
        evidence=evidence,
        lifecycle=lifecycle,
        embedder_factory=factory,
        active_recording=lambda _recording_id: False,
    )
    return (
        target_id,
        store,
        evidence,
        lifecycle,
        service,
        factory,
        enrollment,
        positive,
        negative,
    )


def test_preview_scores_independent_holdouts_and_apply_adds_exact_reference(tmp_path):
    (
        target_id,
        _store,
        _evidence,
        lifecycle,
        service,
        factory,
        enrollment,
        positive,
        negative,
    ) = _case(tmp_path)
    preview = service.preview(target_id, enrollment, [positive, negative])

    assert preview["can_apply"] is True, preview
    assert preview["model_compatibility"] == "legacy_checkpoint_unverified"
    assert preview["model_pin"]["checkpoint_revision"] == _CHECKPOINT
    assert preview["before"]["correct"] == 2
    assert preview["after"]["correct"] == 2
    assert preview["after"]["false_accepts"] == 0
    assert factory.instances and all(instance.closed for instance in factory.instances)
    wire = json.dumps(preview)
    assert not {"canonical_pcm", "embedding", "audio", "path", "vector"} & set(preview)
    assert str(tmp_path) not in wire

    applied = service.apply(
        target_id,
        enrollment,
        [positive, negative],
        preview["preview_digest"],
        True,
    )
    assert applied["applied"] is True
    refs = lifecycle.references(target_id)
    exact = [row for row in refs["references"] if row["source_kind"] == "exact"]
    assert len(exact) == 1
    assert exact[0]["playable"] is True


def test_apply_rejects_swapped_holdouts_under_a_valid_preview_digest(tmp_path):
    (
        target_id,
        _store,
        _evidence,
        _lifecycle,
        service,
        _factory,
        enrollment,
        positive,
        negative,
    ) = _case(tmp_path)
    preview = service.preview(target_id, enrollment, [positive, negative])
    assert preview["can_apply"] is True, preview

    changed = service.apply(
        target_id,
        enrollment,
        [negative, positive],
        preview["preview_digest"],
        True,
    )
    assert changed["applied"] is False


def test_preview_fails_closed_when_recording_activity_is_unknown_or_active(tmp_path):
    (
        target_id,
        store,
        evidence,
        lifecycle,
        _service,
        factory,
        enrollment,
        positive,
        negative,
    ) = _case(tmp_path)
    for predicate in (None, lambda _recording_id: True, lambda _recording_id: 1):
        service = ManagedVoiceEnrollment(
            store,
            evidence=evidence,
            lifecycle=lifecycle,
            embedder_factory=factory,
            active_recording=predicate,
        )
        result = service.preview(target_id, enrollment, [positive, negative])
        assert result["can_apply"] is False
        assert (
            result["reason"] == "recording_activity_unavailable"
            or result["reason"] == "recording_active_or_unknown"
        )
    assert factory.instances == []


def test_enrollment_refuses_missing_label_partition_before_inference(tmp_path):
    (
        target_id,
        store,
        evidence,
        lifecycle,
        _service,
        factory,
        enrollment,
        positive,
        _negative,
    ) = _case(tmp_path)
    _second_store, _second_evidence, second_positive = _bound_passage(
        tmp_path, "positive-holdout-2", target_id, 460.0
    )
    service = ManagedVoiceEnrollment(
        store,
        evidence=evidence,
        lifecycle=lifecycle,
        embedder_factory=factory,
        active_recording=lambda _recording_id: False,
    )
    result = service.preview(target_id, enrollment, [positive, second_positive])
    assert result["can_apply"] is False
    assert result["reason"] == "need_same_and_different_person_holdouts"
    assert factory.instances == []


def test_enrollment_requires_ten_seconds_but_shorter_holdouts_remain_usable(tmp_path):
    (
        target_id,
        store,
        evidence,
        lifecycle,
        _service,
        factory,
        enrollment,
        positive,
        negative,
    ) = _case(
        tmp_path,
        enrollment_frame_count=int(9.999 * 16000),
        holdout_frame_count=8 * 16000,
    )
    service = ManagedVoiceEnrollment(
        store,
        evidence=evidence,
        lifecycle=lifecycle,
        embedder_factory=factory,
        active_recording=lambda _recording_id: False,
    )

    refused = service.preview(target_id, enrollment, [positive, negative])

    assert refused["can_apply"] is False
    assert refused["reason"] == "duration_below_10s", refused
    assert factory.instances == [], "reject too-short enrollment before inference"

    exact_minimum = int(MIN_REFERENCE_SECONDS * 16000)
    minimum_root = tmp_path / "minimum"
    minimum_root.mkdir()
    (
        minimum_person,
        minimum_store,
        minimum_evidence,
        minimum_lifecycle,
        _minimum_service,
        minimum_factory,
        minimum_enrollment,
        minimum_positive,
        minimum_negative,
    ) = _case(
        minimum_root,
        enrollment_frame_count=exact_minimum,
        holdout_frame_count=8 * 16000,
    )
    minimum_service = ManagedVoiceEnrollment(
        minimum_store,
        evidence=minimum_evidence,
        lifecycle=minimum_lifecycle,
        embedder_factory=minimum_factory,
        active_recording=lambda _recording_id: False,
    )
    accepted = minimum_service.preview(
        minimum_person, minimum_enrollment, [minimum_positive, minimum_negative]
    )
    assert accepted["can_apply"] is True, accepted


@pytest.mark.parametrize("legacy_target_excess", [0, 3])
def test_enrollment_refuses_full_member_capacity_without_inference(
    tmp_path, legacy_target_excess
):
    (
        target_id,
        store,
        evidence,
        lifecycle,
        _service,
        factory,
        enrollment,
        positive,
        negative,
    ) = _case(
        tmp_path,
        target_count=MAX_SAMPLES_PER_PERSON,
        legacy_target_excess=legacy_target_excess,
    )
    existing = SpeakerLibrary.load(tmp_path / "known_speakers.json")
    assert len(existing._speakers["target-member"]) == (
        MAX_SAMPLES_PER_PERSON + legacy_target_excess
    )
    service = ManagedVoiceEnrollment(
        store,
        evidence=evidence,
        lifecycle=lifecycle,
        embedder_factory=factory,
        active_recording=lambda _recording_id: False,
    )
    result = service.preview(target_id, enrollment, [positive, negative])
    assert result["can_apply"] is False
    assert result["reason"] == "capacity_full", result
    assert factory.instances == []


def test_enrollment_refuses_aggregate_capacity_across_person_members(tmp_path):
    (
        target_id,
        store,
        evidence,
        lifecycle,
        _service,
        factory,
        enrollment,
        positive,
        negative,
    ) = _case(
        tmp_path,
        target_count=MAX_SAMPLES_PER_PERSON - 1,
        voice_target_reference=True,
    )
    assert (
        lifecycle.enrollment_target(target_id)["person_sample_count"]
        == MAX_SAMPLES_PER_PERSON
    )
    service = ManagedVoiceEnrollment(
        store,
        evidence=evidence,
        lifecycle=lifecycle,
        embedder_factory=factory,
        active_recording=lambda _recording_id: False,
    )

    result = service.preview(target_id, enrollment, [positive, negative])

    assert result["can_apply"] is False
    assert result["reason"] == "capacity_full", result
    assert factory.instances == []


def test_apply_requires_explicit_confirmation_and_cached_preview(tmp_path):
    (
        target_id,
        _store,
        _evidence,
        _lifecycle,
        service,
        _factory,
        enrollment,
        positive,
        negative,
    ) = _case(tmp_path)
    assert (
        service.apply(target_id, enrollment, [positive, negative], "a" * 64, True)[
            "applied"
        ]
        is False
    )
    preview = service.preview(target_id, enrollment, [positive, negative])
    assert preview["can_apply"] is True, preview
    assert (
        service.apply(
            target_id, enrollment, [positive, negative], preview["preview_digest"], 1
        )["applied"]
        is False
    )
    assert (
        service.apply(
            target_id,
            enrollment,
            [positive, negative],
            preview["preview_digest"],
            False,
        )["applied"]
        is False
    )


def test_generation_change_cancels_inflight_preview_and_erases_vector(tmp_path):
    (
        target_id,
        store,
        evidence,
        lifecycle,
        _service,
        _factory,
        enrollment,
        positive,
        negative,
    ) = _case(tmp_path)
    entered = threading.Event()
    release = threading.Event()
    built = []

    class _BlockingEmbedder(_ToneEmbedder):
        def embed(self, pcm, sample_rate):
            entered.set()
            assert release.wait(5)
            return super().embed(pcm, sample_rate)

    def factory():
        instance = _BlockingEmbedder()
        built.append(instance)
        return instance

    service = ManagedVoiceEnrollment(
        store,
        evidence=evidence,
        lifecycle=lifecycle,
        embedder_factory=factory,
        active_recording=lambda _recording_id: False,
    )
    results = []
    thread = threading.Thread(
        target=lambda: results.append(
            service.preview(target_id, enrollment, [positive, negative])
        )
    )
    thread.start()
    assert entered.wait(5)
    service.invalidate(person_id=target_id)
    release.set()
    thread.join(10)

    assert not thread.is_alive()
    assert results[0]["can_apply"] is False
    assert results[0]["reason"] == "stale_preview"
    assert service._previews == {}
    assert built and all(instance.closed for instance in built)


def test_forgetting_a_holdout_person_erases_pending_enrollment_vector(tmp_path):
    (
        target_id,
        _store,
        evidence,
        _lifecycle,
        service,
        _factory,
        enrollment,
        positive,
        negative,
    ) = _case(tmp_path)
    preview = service.preview(target_id, enrollment, [positive, negative])
    assert preview["can_apply"] is True
    prepared = service._previews[preview["preview_digest"]]
    candidate_vector = prepared.vector
    assert np.linalg.norm(candidate_vector) > 0
    negative_person_id = evidence.resolve(
        negative["recording_id"], negative["entry_id"]
    ).library_person_id

    service.invalidate(person_id=negative_person_id)

    assert preview["preview_digest"] not in service._previews
    assert np.count_nonzero(candidate_vector) == 0
    result = service.apply(
        target_id,
        enrollment,
        [positive, negative],
        preview["preview_digest"],
        True,
    )
    assert result["applied"] is False


def test_successful_apply_invalidates_other_previews_against_old_library(tmp_path):
    (
        target_id,
        _store,
        evidence,
        lifecycle,
        service,
        _factory,
        enrollment,
        positive,
        negative,
    ) = _case(tmp_path)
    _other_store, _other_evidence, second_enrollment = _bound_passage(
        tmp_path, "enrollment-source-2", target_id, 445.0
    )
    first = service.preview(target_id, enrollment, [positive, negative])
    second = service.preview(target_id, second_enrollment, [positive, negative])
    assert first["can_apply"] is True
    assert second["can_apply"] is True
    second_prepared = service._previews[second["preview_digest"]]
    stale_candidate = second_prepared.vector.copy()
    stale_guard = second_prepared.guard
    stale_member_id = second_prepared.member_id
    stale_pin = second_prepared.model_pin

    applied = service.apply(
        target_id,
        enrollment,
        [positive, negative],
        first["preview_digest"],
        True,
    )

    assert applied["applied"] is True
    assert service._previews == {}
    assert np.count_nonzero(second_prepared.vector) == 0
    assert (
        service.apply(
            target_id,
            second_enrollment,
            [positive, negative],
            second["preview_digest"],
            True,
        )["applied"]
        is False
    )
    assert np.linalg.norm(stale_candidate) > 0

    current = evidence.resolve(
        second_enrollment["recording_id"], second_enrollment["entry_id"]
    )
    meta = service._sample_meta(second_enrollment, current, stale_pin)
    with evidence.lock_locators([current.locator]) as locked:
        current = locked[
            (second_enrollment["recording_id"], second_enrollment["entry_id"])
        ]
        with pytest.raises(StaleLifecyclePreview):
            lifecycle.add_reference(
                target_id,
                stale_member_id,
                stale_candidate,
                meta,
                current.locator,
                preview_digest=second["preview_digest"],
                expected_guard=stale_guard,
            )
