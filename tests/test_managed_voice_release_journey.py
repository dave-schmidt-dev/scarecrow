"""Synthetic real-runtime enrollment and reference lifecycle journey."""

from __future__ import annotations

import base64
import copy
import threading
from pathlib import Path
from typing import ClassVar

import numpy as np

from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.native_runtime.managed_voice import _enrollment_owner
from scarecrow.native_runtime.primitives import NullCaptureOwner
from scarecrow.runtime_protocol import CommandName, RuntimeCommand
from scarecrow.speaker_identities import get_identity_store
from scarecrow.speaker_library import (
    EMBEDDING_DIM,
    EMBEDDING_MODEL_ID,
    SampleMeta,
    SpeakerLibrary,
)
from scarecrow.voice_clip_transport import PageManifest, PCMPage, PCMPageAssembler
from scarecrow.voice_excerpt_audio import PCMMetadata
from tests._managed_voice_evidence_fixture import seed_voice_evidence_recording


class _DeterministicToneEmbedder:
    """Map the synthetic fixture's two tone bands to stable test vectors."""

    pin: ClassVar[dict] = {
        "model_id": EMBEDDING_MODEL_ID,
        "checkpoint_revision": "a" * 40,
        "config_digest": "b" * 64,
        "dimension": EMBEDDING_DIM,
    }

    def embed(self, audio: np.ndarray, sample_rate: int) -> np.ndarray:
        values = np.asarray(audio, dtype=np.float64)
        frequencies = np.fft.rfftfreq(values.size, d=1.0 / sample_rate)
        peak_hz = frequencies[np.argmax(np.abs(np.fft.rfft(values)))]
        result = np.zeros(EMBEDDING_DIM, dtype=np.float64)
        result[0 if peak_hz < 650 else 1] = 1.0
        return result

    def close(self) -> None:
        return None


class _IdleCaptureOwner(NullCaptureOwner):
    """Give the runtime's enrollment gate explicit, deterministic idle state."""

    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.RLock()
        self._recording = False
        self._post_processing_pending = False
        self._pipeline_thread = None


def _basis(index: int) -> np.ndarray:
    result = np.zeros(EMBEDDING_DIM, dtype=np.float64)
    result[index] = 1.0
    return result


def _send(runtime, command: CommandName, payload: dict) -> dict:
    response = (
        runtime.dispatch_operation(RuntimeCommand(command, payload=payload))
        .wait(30)
        .response
    )
    assert response.ok, response.error
    return response.payload


def _managed(runtime, action: str, **fields) -> dict:
    return _send(
        runtime,
        CommandName.RECORDING_VOICE_REFERENCE,
        {"action": action, **fields},
    )


def _bind(runtime, store, recording_id: str, entry_id: str, person_id: str) -> None:
    document = store.load_document(recording_id)
    result = _managed(
        runtime,
        "managed_bind_passage",
        recording_id=recording_id,
        entry_id=entry_id,
        person_id=person_id,
        expected_revision=document.revision,
        confirmed=True,
    )
    assert result["person_id"] == person_id


def _change(runtime, person_id: str, operation: str, reference_id=None) -> dict:
    preview = _managed(
        runtime,
        "managed_change_preview",
        person_id=person_id,
        operation=operation,
        reference_id=reference_id,
    )
    result = _managed(
        runtime,
        "managed_change_apply",
        person_id=person_id,
        operation=operation,
        reference_id=reference_id,
        preview_digest=preview["preview_digest"],
        confirmed=True,
    )
    assert result["applied"] is True
    return preview


def _restart_runtime(runtime, recordings_root: Path):
    runtime.shutdown()
    assert runtime.accepting is False
    restarted = RuntimeCoordinator(
        recordings_root=recordings_root,
        capture=_IdleCaptureOwner(),
    )
    assert restarted.accepting is True
    return restarted


def _open_reference(runtime, person_id: str, reference_id: str, request_id: str):
    handle = runtime.dispatch_operation(
        RuntimeCommand(
            CommandName.VOICE_CLIP_OPEN,
            request_id,
            {"person_id": person_id, "reference_id": reference_id},
        )
    )
    return handle.wait(30).response


def _read_open_clip(runtime, person_id: str, reference_id: str, request_id: str):
    opened = _open_reference(runtime, person_id, reference_id, request_id)
    assert opened.ok, opened.error
    descriptor = dict(opened.payload["manifest"])
    descriptor["pcm"] = PCMMetadata(**descriptor["pcm"])
    manifest = PageManifest(**descriptor)
    assembler = PCMPageAssembler(manifest)
    offset = 0
    cursor = opened.payload["cursor"]
    while offset < manifest.pcm.total_bytes:
        response = (
            runtime.dispatch_operation(
                RuntimeCommand(
                    CommandName.VOICE_CLIP_PAGE,
                    f"{request_id}-page-{offset}",
                    {
                        "clip_request_id": request_id,
                        "offset": offset,
                        "cursor": cursor,
                    },
                )
            )
            .wait(30)
            .response
        )
        assert response.ok, response.error
        value = dict(response.payload)
        value.pop("complete")
        value.pop("clip_request_id")
        value["data"] = base64.b64decode(value["data"], validate=True)
        page = PCMPage(**value)
        assembler.accept(page)
        offset += len(page.data)
        cursor = page.next_cursor
    clip = assembler.finish()
    cancelled = (
        runtime.dispatch_operation(
            RuntimeCommand(
                CommandName.VOICE_CLIP_CANCEL,
                f"{request_id}-cancel",
                {"clip_request_id": request_id},
            )
        )
        .wait(30)
        .response
    )
    assert cancelled.ok, cancelled.error
    assert cancelled.payload["cancelled"] is True
    return manifest, clip


def test_enroll_exact_evidence_play_remove_undo_delete_and_forget(tmp_path):
    baseline = SpeakerLibrary.load(tmp_path / "known_speakers.json")
    for member_id, vector in (
        ("target-member", _basis(2)),
        ("other-member", _basis(1)),
    ):
        admitted = baseline.admit(
            member_id,
            vector,
            SampleMeta(
                f"historical-{member_id}",
                "2026-11-27",
                10.0,
                None,
                EMBEDDING_MODEL_ID,
            ),
        )
        assert admitted.ok
    baseline.save()
    # An older sample can identify its recording without proving an exact clip.
    original = tmp_path / "historical-target-member"
    original.mkdir()
    (original / "transcript.jsonl").write_text(
        '{"type":"note","tag":"NAME","text":"Original discussion"}\n'
    )
    other_samples_before = copy.deepcopy(baseline._speakers["other-member"])

    identities = get_identity_store(tmp_path)
    target_person = identities.create_person(
        "Speaker A", members=[{"member_id": "target-member"}]
    )
    other_person = identities.create_person(
        "Speaker B", members=[{"member_id": "other-member"}]
    )

    from scarecrow.voice_reference_lifecycle import ReferenceLifecycle

    (old_row,) = ReferenceLifecycle(tmp_path).references(target_person)["references"]
    assert old_row["source_recording_id"] == original.name
    assert old_row["recording_title"] == "Original discussion"
    assert old_row["source_kind"] == "legacy" and old_row["playable"] is False

    seeded = [
        seed_voice_evidence_recording(
            tmp_path,
            recording_id=recording_id,
            person_id=person_id,
            tone_hz=tone_hz,
            seed=seed,
            speaker_name=speaker_name,
            passage_text=passage_text,
            frame_count=160000,
            title=f"Recording {recording_id}",
        )
        for recording_id, person_id, tone_hz, seed, speaker_name, passage_text in (
            (
                "enrollment-a",
                target_person,
                440.0,
                1,
                "Speaker A",
                "synthetic enrollment passage",
            ),
            (
                "positive-b",
                target_person,
                440.0,
                2,
                "Speaker A",
                "synthetic positive holdout passage",
            ),
            (
                "negative-c",
                other_person,
                880.0,
                3,
                "Speaker B",
                "synthetic negative holdout passage",
            ),
        )
    ]
    store = seeded[0][0]
    evidence = seeded[0][1]

    runtime = RuntimeCoordinator(
        recordings_root=tmp_path,
        capture=_IdleCaptureOwner(),
    )
    enrollment_owner = _enrollment_owner(runtime)
    enrollment_owner._embedder_factory = _DeterministicToneEmbedder
    transcript_bytes = {
        recording_id: (tmp_path / recording_id / "transcript.jsonl").read_bytes()
        for _, _, _, recording_id, _ in seeded
    }

    try:
        for _seeded_store, _evidence, person_id, recording_id, entry_id in seeded:
            _bind(runtime, store, recording_id, entry_id, person_id)

        discovered = _managed(
            runtime, "managed_person_evidence", person_id=target_person
        )
        assert discovered["schema"] == "managed_person_evidence_v1"
        assert {row["recording_id"] for row in discovered["same_speaker"]} == {
            "enrollment-a",
            "positive-b",
        }
        assert [row["recording_id"] for row in discovered["different_speaker"]] == [
            "negative-c"
        ]
        assert discovered["different_speaker"][0]["person_id"] == other_person
        assert discovered["different_speaker"][0]["person_name"] == "Speaker B"
        assert discovered["missing"] == []

        enrollment, positive, negative = [(item[3], item[4]) for item in seeded]

        def selection(item):
            return {"recording_id": item[0], "entry_id": item[1]}

        preview = _managed(
            runtime,
            "managed_enrollment_preview",
            person_id=target_person,
            enrollment=selection(enrollment),
            holdouts=[selection(positive), selection(negative)],
        )
        assert preview["can_apply"] is True
        assert preview["before"]["correct"] == 1, preview
        assert preview["before"]["wrong"] == 0, preview
        assert preview["before"]["rejected"] == 1, preview
        assert preview["after"]["correct"] == 2, preview
        assert preview["after"]["wrong"] == 0, preview
        assert preview["after"]["rejected"] == 0, preview

        applied = _managed(
            runtime,
            "managed_enrollment_apply",
            person_id=target_person,
            enrollment=selection(enrollment),
            holdouts=[selection(positive), selection(negative)],
            preview_digest=preview["preview_digest"],
            confirmed=True,
        )
        assert applied["applied"] is True
        reference_id = applied["reference_id"]

        references = _managed(runtime, "managed_references", person_id=target_person)[
            "references"
        ]
        exact_reference = next(
            item for item in references if item["reference_id"] == reference_id
        )
        assert exact_reference["source_kind"] == "exact"
        assert exact_reference["playable"] is True
        assert exact_reference["recording_title"] == "Recording enrollment-a"
        resolved = evidence.resolve(*enrollment)
        manifest, clip = _read_open_clip(
            runtime, target_person, reference_id, "exact-reference"
        )
        assert manifest.source_digest == resolved.source_audio_sha256
        assert clip == resolved.canonical_pcm

        _change(runtime, target_person, "remove_reference", reference_id)
        assert (
            _open_reference(
                runtime, target_person, reference_id, "removed-reference"
            ).ok
            is False
        )
        runtime = _restart_runtime(runtime, tmp_path)
        references_after_restart = _managed(
            runtime, "managed_references", person_id=target_person
        )["references"]
        assert all(
            item["reference_id"] != reference_id for item in references_after_restart
        )
        assert (
            _open_reference(
                runtime, target_person, reference_id, "removed-after-restart"
            ).ok
            is False
        )
        _change(runtime, target_person, "undo")
        restored = _managed(runtime, "managed_references", person_id=target_person)[
            "references"
        ]
        assert any(item["reference_id"] == reference_id for item in restored)
        assert _open_reference(
            runtime, target_person, reference_id, "restored-reference"
        ).ok

        _change(runtime, target_person, "delete_person")
        deleted = _managed(runtime, "managed_deleted_people")["deleted_people"]
        assert any(item["person_id"] == target_person for item in deleted)
        runtime = _restart_runtime(runtime, tmp_path)
        deleted_after_restart = _managed(runtime, "managed_deleted_people")[
            "deleted_people"
        ]
        assert any(item["person_id"] == target_person for item in deleted_after_restart)
        _change(runtime, target_person, "undo")
        assert identities.get_person(target_person) is not None
        _change(runtime, target_person, "forget")
        assert identities.get_person(target_person) is None
        assert _managed(runtime, "managed_deleted_people")["deleted_people"] == []

        current_library = SpeakerLibrary.load(tmp_path / "known_speakers.json")
        assert current_library._speakers.get("target-member", []) == []
        assert current_library._speakers["other-member"] == other_samples_before
        assert identities.get_person(other_person) is not None
        assert {
            recording_id: (tmp_path / recording_id / "transcript.jsonl").read_bytes()
            for recording_id in transcript_bytes
        } == transcript_bytes
    finally:
        runtime.shutdown()


def test_reference_titles_only_read_contained_recordings(tmp_path):
    from scarecrow.voice_reference_lifecycle import ReferenceLifecycle

    root = tmp_path / "library"
    root.mkdir()
    outside = tmp_path / "2026-05-01_12-00-00_outside-title"
    outside.mkdir()
    name = "2026-05-01_13-00-00_link"
    (root / name).symlink_to(outside, target_is_directory=True)
    lifecycle = ReferenceLifecycle(root)
    assert lifecycle._recording_source(name) == {}
    assert lifecycle._recording_source(str(outside)) == {}
