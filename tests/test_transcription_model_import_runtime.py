"""A saved Cohere choice reaches a real runtime import and survives publication."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from scarecrow.capture_executor import HeadlessCaptureExecutor
from scarecrow.components.settings_store import SettingsStore
from scarecrow.config import Config
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.session_layout import TRANSCRIPTION_MODEL
from scarecrow.transcription_models import (
    COHERE_KEY,
    COHERE_MODEL_ID,
    COHERE_REVISION,
    PARAKEET_KEY,
    load_session_transcription_model,
)
from tests.test_audio_import_runtime import _stage


def _run_import(
    tmp_path: Path,
    monkeypatch,
    *,
    save_cohere: bool,
    corrupt_snapshot: bytes | None = None,
):
    from scarecrow import audio_import_speech
    from scarecrow.native_runtime import (
        audio_import,
        audio_import_publication,
        audio_import_worker,
    )
    from scarecrow.native_runtime.audio_import_storage import (
        IMPORT_FREE_SPACE_FLOOR,
    )

    root = tmp_path / "recordings"
    root.mkdir()
    project = tmp_path / "project"
    store = SettingsStore(project_root=project, state_root=project / ".state")
    if save_cohere:
        assert store.save_transcription_model(COHERE_KEY, expected_revision=0) == 1

    seen: list[object] = []
    if corrupt_snapshot:
        from scarecrow import transcription_models

        real_write = transcription_models.write_session_transcription_model

        def write_then_damage(session_dir, snapshot):
            real_write(session_dir, snapshot)
            TRANSCRIPTION_MODEL.at(session_dir).write_bytes(corrupt_snapshot)

        monkeypatch.setattr(
            transcription_models, "write_session_transcription_model", write_then_damage
        )

    def fake_stt(_audio, **kwargs):
        seen.append(kwargs["model"])
        body = {"text": "The synthetic meeting starts now.", "tokens": []}
        if kwargs["model"] == COHERE_MODEL_ID:
            body.update(model=COHERE_MODEL_ID, model_revision=COHERE_REVISION)
        return body

    monkeypatch.setattr(audio_import_speech.client, "stt_pcm", fake_stt)
    space = IMPORT_FREE_SPACE_FLOOR * 2
    for module in (audio_import_worker, audio_import_publication):
        monkeypatch.setattr(module, "available_bytes", lambda _dir: space)
    monkeypatch.setattr(audio_import, "_available_bytes", lambda _dir: space)

    def run_admitted(worker, *, on_release):
        worker()
        on_release()
        return True

    owner = HeadlessCaptureExecutor(
        cfg=Config(DEFAULT_RECORDINGS_DIR=root), sys_audio=False
    )
    owner.begin_archive_model_job = run_admitted
    runtime = RuntimeCoordinator(
        recordings_root=root, capture=owner, component_settings_store=store
    )
    runtime.start_imported_postprocessing = lambda *_a, **_k: True
    try:
        metadata, _frames = _stage(root, str(uuid.uuid4()), speech_like=True)
        admitted = runtime.begin_import_audio(**metadata)
        job = runtime._audio_import_jobs[admitted["intent_id"]]
        if corrupt_snapshot:
            return seen, job, root
        status = runtime.import_audio_status(
            admitted["intent_id"], admitted["intent_digest"]
        )
        assert status["committed"] is True, job.get("error")
        return seen, root / job["candidate_recording_id"]
    finally:
        runtime.shutdown()


def test_saved_cohere_choice_is_used_and_kept_by_a_published_import(
    tmp_path: Path, monkeypatch
) -> None:
    seen, recording = _run_import(tmp_path, monkeypatch, save_cohere=True)
    assert seen and set(seen) == {COHERE_MODEL_ID}
    assert TRANSCRIPTION_MODEL.at(recording).is_file()
    snapshot = load_session_transcription_model(recording)
    assert (snapshot.key, snapshot.model, snapshot.revision) == (
        COHERE_KEY,
        COHERE_MODEL_ID,
        COHERE_REVISION,
    )


def test_default_import_stays_parakeet_and_records_it(
    tmp_path: Path, monkeypatch
) -> None:
    seen, recording = _run_import(tmp_path, monkeypatch, save_cohere=False)
    assert seen and COHERE_MODEL_ID not in seen
    assert load_session_transcription_model(recording).key == PARAKEET_KEY


@pytest.mark.parametrize(
    "damage", [b"{damaged", b"[" * 4000 + b"]" * 4000], ids=["malformed", "nested"]
)
def test_unreadable_session_snapshot_fails_the_import_without_transcribing(
    tmp_path: Path, monkeypatch, damage: bytes
) -> None:
    """A present but damaged snapshot is never read as Parakeet."""
    seen, job, root = _run_import(
        tmp_path, monkeypatch, save_cohere=True, corrupt_snapshot=damage
    )
    assert seen == []
    assert job["state"] == "failed"
    assert job["error"] == "transcription_snapshot_invalid"
    # The audio is kept for a repaired retry: the staged WAV is still on disk.
    assert list(root.rglob("audio_sys.wav")) or list(
        (root / ".audio_import_inbox").glob("*.wav")
    )


def test_a_parser_stack_overflow_fails_the_import_as_an_invalid_snapshot(
    tmp_path: Path, monkeypatch
) -> None:
    from unittest.mock import patch

    from scarecrow import transcription_models

    class Recursing:
        dumps = staticmethod(transcription_models.json.dumps)

        @staticmethod
        def loads(_raw):
            raise RecursionError("maximum recursion depth exceeded")

    real_load = transcription_models.load_session_transcription_model

    def load(*args, **kwargs):
        with patch.object(transcription_models, "json", Recursing):
            return real_load(*args, **kwargs)

    monkeypatch.setattr(
        "scarecrow.audio_import_transcription.load_session_transcription_model", load
    )
    seen, job, _root = _run_import(
        tmp_path, monkeypatch, save_cohere=True, corrupt_snapshot=b"{damaged"
    )
    assert seen == []
    assert job["error"] == "transcription_snapshot_invalid"
