"""Tests for transcription model selection, refusals, and start snapshots."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from scarecrow import transcriber as transcriber_module
from scarecrow.audio_import_chunking import SAMPLE_RATE
from scarecrow.components.settings_store import SettingsStore
from scarecrow.config import Config
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.session_layout import TRANSCRIPTION_MODEL, create_state_dir
from scarecrow.transcriber import Transcriber
from scarecrow.transcription_models import (
    COHERE_INSTALL_COMMAND,
    COHERE_KEY,
    COHERE_MODEL_ID,
    COHERE_REVISION,
    PARAKEET_KEY,
    TranscriptionModelSnapshot,
    load_session_transcription_model,
    resolve_transcription_model,
    resolve_transcription_model_key,
)
from tests._transcription_model_helpers import component_cmd, ready_caps

client = transcriber_module.client


def test_default_and_unknown_persisted_values_resolve_to_parakeet(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cfg = Config()
    assert resolve_transcription_model_key(None) == PARAKEET_KEY
    default_snap = resolve_transcription_model(None, cfg)
    assert default_snap == TranscriptionModelSnapshot(
        key=PARAKEET_KEY,
        model=cfg.PARAKEET_MODEL,
        revision=None,
    )

    for bad_value in ("cohere-future-v9", "", 42, ["cohere-nano-q4"]):
        caplog.clear()
        with caplog.at_level(logging.WARNING):
            resolved = resolve_transcription_model(bad_value, cfg)
        assert resolved.key == PARAKEET_KEY
        assert resolved.model == cfg.PARAKEET_MODEL
        assert resolved.revision is None
        assert any("Unknown transcription model key" in m for m in caplog.messages)

    project = tmp_path / "project"
    state = project / ".state" / "components"
    state.mkdir(parents=True)
    store = SettingsStore(project_root=project, state_root=state)
    assert store.transcription_model_snapshot() == (0, PARAKEET_KEY)

    store.transcription_model_path.write_text(
        json.dumps({"schema": 1, "revision": 4, "key": "mystery-model"}),
        encoding="utf-8",
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        rev, key = store.transcription_model_snapshot()
    assert (rev, key) == (4, PARAKEET_KEY)
    assert any("Unknown transcription model key" in m for m in caplog.messages)


def test_refused_switch_keeps_previous_selection_with_each_recovery_action(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    store = SettingsStore(project_root=project, state_root=project / ".state")
    runtime = RuntimeCoordinator(
        recordings_root=tmp_path / "recordings",
        component_settings_store=store,
    )
    try:
        cases = [
            (None, "update_worker", "update_required", None),
            (
                ready_caps(runtime_ready=False, asset_state="installed"),
                "update_worker",
                "update_required",
                None,
            ),
            (
                ready_caps(asset_state="missing"),
                "install_model",
                "not_installed",
                COHERE_INSTALL_COMMAND,
            ),
            (
                ready_caps(asset_state="partial"),
                "install_model",
                "partial",
                COHERE_INSTALL_COMMAND,
            ),
            (
                ready_caps(asset_state="invalid"),
                "install_model",
                "invalid",
                COHERE_INSTALL_COMMAND,
            ),
        ]
        gen = 1
        for caps, expected_recovery, expected_availability, command in cases:
            runtime._transcription_capabilities_probe = lambda _c=caps, **_kw: _c
            resp = runtime.dispatch(
                component_cmd(
                    gen,
                    transcription_action="select",
                    transcription_model=COHERE_KEY,
                    expected_transcription_revision=0,
                )
            )
            gen += 1
            assert resp.ok
            body = resp.payload["transcription_model"]
            assert body["status"] == "refused"
            assert body["recovery_action"] == expected_recovery
            assert body["selected"] == PARAKEET_KEY
            assert body["revision"] == 0
            assert body["cohere"]["availability"] == expected_availability
            assert body["cohere"]["install_command"] == command
            assert store.transcription_model_snapshot() == (0, PARAKEET_KEY)

        # Ready daemon accepts Cohere; a later degraded daemon refuses re-select
        # from Parakeet without altering the saved selection.
        runtime._transcription_capabilities_probe = lambda **_kw: ready_caps()
        accepted = runtime.dispatch(
            component_cmd(
                gen,
                transcription_action="select",
                transcription_model=COHERE_KEY,
                expected_transcription_revision=0,
            )
        )
        gen += 1
        assert accepted.ok
        assert accepted.payload["transcription_model"]["status"] == "saved"
        assert accepted.payload["transcription_model"]["selected"] == COHERE_KEY
        assert store.transcription_model_snapshot() == (1, COHERE_KEY)
    finally:
        runtime.shutdown()


def test_start_snapshot_frozen_during_live_session_and_updated_next_session(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    recordings = tmp_path / "recordings"
    recordings.mkdir()
    store = SettingsStore(project_root=project, state_root=project / ".state")

    class FakeSession:
        def __init__(self, path: Path) -> None:
            self.session_dir = path
            path.mkdir(parents=True, exist_ok=True)
            create_state_dir(path)

    class FakeCapture:
        def __init__(self) -> None:
            self.session: FakeSession | None = None
            self._session: FakeSession | None = None
            self._runtime: RuntimeCoordinator | None = None
            self._transcriber = Transcriber(cfg=Config())
            self._transcriber._model_manager = MagicMock()
            self._transcriber._ready = True
            self._counter = 0

        def _default_cfg(self) -> Config:
            return Config()

        def _ensure_transcriber(self) -> Transcriber:
            return self._transcriber

        def start(self, _payload: dict) -> str:
            from scarecrow.transcription_models import bind_capture_transcription_model

            self._counter += 1
            sess = FakeSession(recordings / f"session_{self._counter}")
            self.session = sess
            self._session = sess
            bind_capture_transcription_model(self, sess)
            return str(sess.session_dir)

        def stop(self) -> str:
            return "stopped"

    capture = FakeCapture()
    runtime = RuntimeCoordinator(
        capture=capture,
        recordings_root=recordings,
        component_settings_store=store,
    )
    capture._runtime = runtime
    runtime._transcription_capabilities_probe = lambda **_kw: ready_caps()

    seen_models: list[str] = []

    def fake_stt(_audio: np.ndarray, **kwargs: object) -> dict[str, object]:
        model = str(kwargs["model"])
        seen_models.append(model)
        if model == COHERE_MODEL_ID:
            return {
                "text": "cohere live batch",
                "model": COHERE_MODEL_ID,
                "model_revision": COHERE_REVISION,
            }
        return {"text": "parakeet live batch"}

    try:
        assert runtime.dispatch({"command": "start"}).ok
        first_dir = capture.session.session_dir
        assert TRANSCRIPTION_MODEL.at(first_dir).is_file()
        assert load_session_transcription_model(first_dir).key == PARAKEET_KEY

        # Switch saved preference to Cohere mid-recording.
        switched = runtime.dispatch(
            component_cmd(
                1,
                transcription_action="select",
                transcription_model=COHERE_KEY,
                expected_transcription_revision=0,
            )
        )
        assert switched.ok
        assert switched.payload["transcription_model"]["selected"] == COHERE_KEY

        with patch.object(client, "stt_pcm", side_effect=fake_stt):
            out1 = capture._transcriber.transcribe_batch(
                np.zeros(SAMPLE_RATE, dtype=np.float32), 5
            )
        assert out1 == "parakeet live batch"
        assert seen_models == [Config.PARAKEET_MODEL]

        assert runtime.dispatch({"command": "stop"}).ok

        # Next session picks up the newly saved Cohere selection.
        assert runtime.dispatch({"command": "start"}).ok
        second_dir = capture.session.session_dir
        second_snap = load_session_transcription_model(second_dir)
        assert second_snap == TranscriptionModelSnapshot(
            key=COHERE_KEY,
            model=COHERE_MODEL_ID,
            revision=COHERE_REVISION,
        )
        with patch.object(client, "stt_pcm", side_effect=fake_stt):
            out2 = capture._transcriber.transcribe_batch(
                np.zeros(SAMPLE_RATE, dtype=np.float32), 5
            )
        assert out2 == "cohere live batch"
        assert seen_models == [Config.PARAKEET_MODEL, COHERE_MODEL_ID]
    finally:
        runtime.shutdown()


def test_saved_cohere_choice_survives_restart_without_opening_settings(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    store = SettingsStore(project_root=project, state_root=project / ".state")
    assert store.save_transcription_model(COHERE_KEY, expected_revision=0) == 1

    runtime = RuntimeCoordinator(
        recordings_root=tmp_path / "recordings",
        component_settings_store=store,
    )
    try:
        snap = runtime.transcription_model_snapshot()
        assert (snap.key, snap.model, snap.revision) == (
            COHERE_KEY,
            COHERE_MODEL_ID,
            COHERE_REVISION,
        )
    finally:
        runtime.shutdown()
