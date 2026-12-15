"""Races around the transcription model selection (review round 1).

Findings 1 (admission reads the file), 2 (a timed-out select never commits)
and 3 (a late reply belongs to the session that asked).
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from scarecrow import transcriber as transcriber_module
from scarecrow.audio_import_chunking import SAMPLE_RATE
from scarecrow.components.settings_store import SettingsStore
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.transcriber import Transcriber, TranscriberBindings
from scarecrow.transcription_models import (
    COHERE_KEY,
    COHERE_MODEL_ID,
    COHERE_REVISION,
    PARAKEET_KEY,
    resolve_transcription_model,
)
from tests._transcription_model_helpers import component_cmd, ready_caps

client = transcriber_module.client


def _store(tmp_path: Path) -> SettingsStore:
    project = tmp_path / "project"
    return SettingsStore(project_root=project, state_root=project / ".state")


def _runtime(tmp_path: Path, store: SettingsStore, name: str) -> RuntimeCoordinator:
    runtime = RuntimeCoordinator(
        recordings_root=tmp_path / f"recordings-{name}", component_settings_store=store
    )
    runtime._transcription_capabilities_probe = lambda **_kw: ready_caps()
    return runtime


def _select(gen: int, key: str = COHERE_KEY, expected: int = 0, **extra):
    return component_cmd(
        gen,
        transcription_action="select",
        transcription_model=key,
        expected_transcription_revision=expected,
        **extra,
    )


# -- finding 1 ---------------------------------------------------------------


def test_a_selection_saved_by_another_runtime_applies_to_the_next_start(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    first, second = _runtime(tmp_path, store, "a"), _runtime(tmp_path, store, "b")
    try:
        assert first.transcription_model_snapshot().key == PARAKEET_KEY
        saved = second.dispatch(_select(1))
        assert saved.payload["transcription_model"]["status"] == "saved"
        # No Settings request on the first runtime: Start/import admission alone.
        assert first.transcription_model_snapshot().key == COHERE_KEY
    finally:
        first.shutdown()
        second.shutdown()


def test_admission_read_creates_no_state_and_never_waits_for_the_lock(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    runtime = _runtime(tmp_path, store, "a")
    try:
        assert runtime.transcription_model_snapshot().key == PARAKEET_KEY
        assert not store.root.exists()  # the read never created the state dir

        seen: list[str] = []
        with _store(tmp_path)._locked():  # another process holds the settings flock
            reader = threading.Thread(
                target=lambda: seen.append(runtime.transcription_model_snapshot().key)
            )
            reader.start()
            reader.join(3)
            assert not reader.is_alive(), "admission waited for the settings lock"
        assert seen == [PARAKEET_KEY]
    finally:
        runtime.shutdown()


def test_unreadable_preference_falls_back_to_the_last_good_value_and_logs(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    store = _store(tmp_path)
    assert store.save_transcription_model(COHERE_KEY, expected_revision=0) == 1
    runtime = _runtime(tmp_path, store, "a")
    try:
        assert runtime.transcription_model_snapshot().key == COHERE_KEY
        with (
            patch.object(store, "transcription_model_snapshot", side_effect=OSError),
            caplog.at_level(logging.WARNING),
        ):
            assert runtime.transcription_model_snapshot().key == COHERE_KEY
        assert any("last good" in m for m in caplog.messages)
    finally:
        runtime.shutdown()


# -- finding 2 ---------------------------------------------------------------


def _wait_idle(runtime: RuntimeCoordinator) -> None:
    deadline = time.monotonic() + 5
    while runtime._component_settings_busy and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not runtime._component_settings_busy


def test_a_select_that_misses_its_deadline_never_commits(tmp_path: Path) -> None:
    store = _store(tmp_path)
    runtime = _runtime(tmp_path, store, "a")
    try:
        holder = _store(tmp_path)
        with holder._locked():  # the save has to wait behind this lock
            response = runtime.dispatch(_select(1, deadline=0.3))
            assert not response.ok  # the bridge answered "timeout"
        _wait_idle(runtime)  # the worker now gets the lock and must refuse
        assert store.transcription_model_snapshot() == (0, PARAKEET_KEY)
        assert runtime.transcription_model_snapshot().key == PARAKEET_KEY
    finally:
        runtime.shutdown()


def test_a_select_that_commits_just_as_the_deadline_passes_reports_it(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    runtime = _runtime(tmp_path, store, "a")
    real_save = store.save_transcription_model

    def save_then_overrun(*args, **kwargs):
        revision = real_save(*args, **kwargs)
        time.sleep(0.6)  # the commit won; the answer now crosses the deadline
        return revision

    try:
        with patch.object(store, "save_transcription_model", save_then_overrun):
            response = runtime.dispatch(_select(1, deadline=0.3))
            _wait_idle(runtime)
        assert response.ok
        body = response.payload["transcription_model"]
        assert (body["status"], body["selected"], body["revision"]) == (
            "saved",
            COHERE_KEY,
            1,
        )
        assert store.transcription_model_snapshot() == (1, COHERE_KEY)
    finally:
        runtime.shutdown()


# -- finding 3 ---------------------------------------------------------------


def _reply_for(key: str) -> dict[str, object]:
    if key == COHERE_KEY:
        return {
            "text": "cohere words",
            "model": COHERE_MODEL_ID,
            "model_revision": COHERE_REVISION,
        }
    return {"text": "parakeet words"}


@pytest.mark.parametrize(
    ("first_key", "second_key"),
    [(COHERE_KEY, PARAKEET_KEY), (PARAKEET_KEY, COHERE_KEY)],
)
def test_a_late_reply_is_judged_and_delivered_by_the_session_that_asked(
    first_key: str, second_key: str
) -> None:
    first = resolve_transcription_model(first_key)
    second = resolve_transcription_model(second_key)
    delivered: dict[str, list[str]] = {"first": [], "second": []}
    errors: list[str] = []
    losses: list[str] = []
    engine = Transcriber(
        TranscriberBindings(on_batch_result=lambda t, _e: delivered["first"].append(t)),
        model_snapshot=first,
    )
    engine._ready = True
    engine._model_manager = MagicMock()
    entered, release = threading.Event(), threading.Event()

    def slow_daemon(_audio, **_kwargs):
        entered.set()
        assert release.wait(5)
        return _reply_for(first_key)

    result: list[object] = []
    with patch.object(client, "stt_pcm", side_effect=slow_daemon):
        worker = threading.Thread(
            target=lambda: result.append(
                engine.transcribe_batch(np.zeros(SAMPLE_RATE, dtype=np.float32), 5)
            )
        )
        worker.start()
        assert entered.wait(5)
        # Stop, then Start of a session with the other model, on the same object.
        engine.bind(
            TranscriberBindings(
                on_batch_result=lambda t, _e: delivered["second"].append(t),
                on_error=lambda _s, m: errors.append(m),
                on_loss=lambda _s, b, _n: losses.append(b),
            )
        )
        engine.set_model_snapshot(second)
        release.set()
        worker.join(5)

    expected = "cohere words" if first_key == COHERE_KEY else "parakeet words"
    assert result == [expected]
    assert delivered == {"first": [expected], "second": []}
    assert errors == [] and losses == []
    assert engine.consecutive_failures == 0
    # The reply proved the first model warm, never the second one.
    assert not engine._warmed
