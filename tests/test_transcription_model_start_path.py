"""Start never waits on a settings save, and a queued job keeps its session.

Review round 4: finding 1 (Start while a save holds the rename), finding 2 (a
queued batch carries its own model and callbacks) and finding 4 (a nested
preference file cannot break Start).
"""

from __future__ import annotations

import os
import threading
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from scarecrow import atomic_io
from scarecrow import transcriber as transcriber_module
from scarecrow.audio_import_chunking import SAMPLE_RATE
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.transcriber import TranscriberBindings
from scarecrow.transcription_models import (
    COHERE_KEY,
    COHERE_MODEL_ID,
    COHERE_REVISION,
    PARAKEET_KEY,
)
from tests._transcription_model_helpers import ready_caps
from tests.test_transcription_model_concurrency import _runtime, _select, _store
from tests.test_transcription_model_not_installed import (
    _runtime_with_capture,
)
from tests.test_transcription_model_not_installed import _select as _select_key

client = transcriber_module.client
_real_replace = os.replace


def _run_with_timeout(call, seconds: float = 3.0):
    out: list[object] = []
    thread = threading.Thread(target=lambda: out.append(call()), daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), "the call waited for the settings save"
    return out[0]


def test_start_reads_never_wait_for_a_save_that_holds_the_rename(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    runtime: RuntimeCoordinator = _runtime(tmp_path, store, "a")
    entered, release = threading.Event(), threading.Event()

    def held_replace(src, dst, *args, **kwargs):
        if str(dst).endswith("transcription-model.json"):
            entered.set()
            assert release.wait(10)
        return _real_replace(src, dst, *args, **kwargs)

    try:
        assert runtime.transcription_model_snapshot().key == PARAKEET_KEY
        with patch.object(atomic_io.os, "replace", held_replace):
            saver = threading.Thread(
                target=lambda: runtime.dispatch(_select(1, deadline=20))
            )
            saver.start()  # parks inside the rename
            assert entered.wait(5)
            assert _run_with_timeout(runtime.transcription_model_snapshot).key == (
                PARAKEET_KEY
            )
            _run_with_timeout(runtime.component_selection_snapshot)
            # The fallback (unreadable file) path takes no lock either.
            with patch.object(
                store, "transcription_model_snapshot", side_effect=OSError
            ):
                assert _run_with_timeout(runtime.transcription_model_snapshot).key == (
                    PARAKEET_KEY
                )
            release.set()
        saver.join(10)
        assert runtime.transcription_model_snapshot().key == COHERE_KEY
    finally:
        release.set()
        runtime.shutdown()


@pytest.mark.parametrize("depth", [100_000, 30_000])
def test_a_deeply_nested_preference_file_keeps_the_last_good_choice(
    tmp_path: Path, depth: int
) -> None:
    store = _store(tmp_path)
    assert store.save_transcription_model(COHERE_KEY, expected_revision=0) == 1
    runtime = _runtime(tmp_path, store, "a")
    try:
        assert runtime.transcription_model_snapshot().key == COHERE_KEY
        store.transcription_model_path.write_bytes(b"[" * depth + b"]" * depth)
        with pytest.raises(ValueError):
            store.transcription_model_snapshot(lock=False)
        assert runtime.transcription_model_snapshot().key == COHERE_KEY
    finally:
        runtime.shutdown()


def _cohere_reply(_audio, **kwargs):
    assert kwargs["model"] == COHERE_MODEL_ID
    return {
        "text": "cohere words",
        "model": COHERE_MODEL_ID,
        "model_revision": COHERE_REVISION,
    }


def test_a_queued_job_that_starts_after_stop_and_start_keeps_its_own_session(
    tmp_path: Path,
) -> None:
    runtime, capture = _runtime_with_capture(
        tmp_path, lambda **_kw: ready_caps(asset_state="installed")
    )
    try:
        assert _select_key(runtime, 1, COHERE_KEY, 0)["status"] == "saved"
        old_delivered: list[str] = []
        new_delivered: list[str] = []
        capture.start({})
        queued_on = capture._transcriber  # what the batch coordinator was built with
        queued_on.bind(
            TranscriberBindings(on_batch_result=lambda t, _e: old_delivered.append(t))
        )
        assert queued_on.model_snapshot.key == COHERE_KEY

        # Stop, the owner picks Parakeet, then Start: the next session's model.
        capture.stop()
        assert _select_key(runtime, 2, PARAKEET_KEY, 1)["status"] == "saved"
        capture.start({})
        capture._transcriber.bind(
            TranscriberBindings(on_batch_result=lambda t, _e: new_delivered.append(t))
        )
        assert capture._transcriber is not queued_on
        assert capture._transcriber.model_snapshot.key == PARAKEET_KEY

        # Only now does the queued job begin executing.
        requested: list[str] = []

        def daemon(audio, **kwargs):
            requested.append(kwargs["model"])
            return _cohere_reply(audio, **kwargs)

        with patch.object(client, "stt_pcm", side_effect=daemon):
            text = queued_on.transcribe_batch(
                np.zeros(SAMPLE_RATE, dtype=np.float32), 5
            )
        assert text == "cohere words"
        assert requested == [COHERE_MODEL_ID]
        assert old_delivered == ["cohere words"]
        assert new_delivered == []
        assert capture._transcriber.consecutive_failures == 0
    finally:
        runtime.shutdown()


# -- review round 5 -----------------------------------------------------------


def test_a_normal_save_reply_shows_the_fresh_selection_when_two_saves_cross(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    other = _store(tmp_path)
    runtime = _runtime(tmp_path, store, "a")
    real_save = store.save_transcription_model

    def save_then_lose_to_another_runtime(*args, **kwargs):
        revision = real_save(*args, **kwargs)  # this runtime commits Cohere at 1
        assert other.save_transcription_model(PARAKEET_KEY, expected_revision=1) == 2
        return revision

    try:
        with patch.object(
            store, "save_transcription_model", save_then_lose_to_another_runtime
        ):
            response = runtime.dispatch(_select(1))
        body = response.payload["transcription_model"]
        assert (body["selected"], body["revision"]) == (PARAKEET_KEY, 2)
        assert runtime.transcription_model_snapshot().key == PARAKEET_KEY
    finally:
        runtime.shutdown()


def test_a_short_valid_reply_never_clears_a_recorded_asset_failure() -> None:
    from scarecrow.transcription_models import (
        last_cohere_failure,
        note_cohere_failure,
        resolve_transcription_model,
        validate_stt_response,
    )

    snapshot = resolve_transcription_model(COHERE_KEY)
    reply = {"text": "", "model": COHERE_MODEL_ID, "model_revision": COHERE_REVISION}
    note_cohere_failure(client.WorkerError("cohere_assets_invalid: checksum"))
    validate_stt_response(reply, snapshot, audio_seconds=0.05)
    assert last_cohere_failure() == "cohere_assets_invalid"
    # Identity is still checked for a short buffer.
    with pytest.raises(client.WorkerError):
        validate_stt_response({**reply, "model": "other"}, snapshot, audio_seconds=0.05)
    validate_stt_response(reply, snapshot, audio_seconds=0.5)
    assert last_cohere_failure() is None


def test_a_short_buffer_through_the_transcriber_keeps_the_failure() -> None:
    from scarecrow.transcription_models import (
        last_cohere_failure,
        note_cohere_failure,
        resolve_transcription_model,
    )

    engine = transcriber_module.Transcriber(
        model_snapshot=resolve_transcription_model(COHERE_KEY)
    )
    engine._ready = True
    note_cohere_failure(client.WorkerError("cohere_assets_missing: none"))
    reply = {"text": "", "model": COHERE_MODEL_ID, "model_revision": COHERE_REVISION}
    with patch.object(client, "stt_pcm", return_value=reply):
        engine.transcribe_batch(np.zeros(800, dtype=np.float32), 1)
        assert last_cohere_failure() == "cohere_assets_missing"
        engine.transcribe_batch(np.zeros(SAMPLE_RATE, dtype=np.float32), 1)
    assert last_cohere_failure() is None


def test_import_post_processing_has_no_active_model(tmp_path: Path) -> None:
    caps = lambda **_kw: ready_caps(asset_state="installed")  # noqa: E731
    runtime, capture = _runtime_with_capture(tmp_path, caps)
    try:
        assert _select_key(runtime, 1, COHERE_KEY, 0)["status"] == "saved"
        assert runtime.dispatch({"command": "start"}).ok
        assert runtime.active_transcription_snapshot().key == COHERE_KEY
        assert runtime.dispatch({"command": "stop"}).ok
        # A Parakeet file import now post-processes: another session, PROCESSING.
        from scarecrow.runtime_protocol import RuntimeState

        capture.session = capture._session = type(capture.session)(
            tmp_path / "recordings" / "imported"
        )
        runtime._state = RuntimeState.PROCESSING
        assert runtime.active_transcription_snapshot() is None
    finally:
        runtime.shutdown()
