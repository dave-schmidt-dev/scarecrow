"""Cohere Nano Q4 is selectable only when its files are installed.

Scarecrow never downloads model files. The Settings card reports the daemon's
view of the files, shows the install command otherwise, and keeps the saved
selection untouched. These tests cover: selection refusal and recheck, the typed
load failure shown although capabilities said installed, the active recording's
model, the Record start path never reading capabilities, and recovery of a
Cohere recording stopped while the files were missing.
"""

from __future__ import annotations

import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from scarecrow import gap_fills
from scarecrow import transcriber as transcriber_module
from scarecrow.audio_import_chunking import SAMPLE_RATE
from scarecrow.capture_executor.gap_recovery import recover_gaps_before_summary
from scarecrow.components.settings_store import SettingsStore
from scarecrow.config import Config
from scarecrow.native_runtime import RuntimeCoordinator
from scarecrow.session_layout import TRANSCRIPTION_MODEL, create_state_dir
from scarecrow.transcriber import Transcriber
from scarecrow.transcription_models import (
    COHERE_INSTALL_COMMAND,
    COHERE_KEY,
    COHERE_MODEL_ID,
    PARAKEET_KEY,
    bind_capture_transcription_model,
    last_cohere_failure,
    load_session_transcription_model,
    resolve_transcription_model,
)
from tests import test_transcription_model_replay as _replay
from tests._transcription_model_helpers import component_cmd, ready_caps
from tests.test_transcription_model_integrity import _word_counts
from tests.test_transcription_model_replay import (
    _cohere_stt,
    _real_gap_fill_transcriber,
)

client = transcriber_module.client
recording = _replay.recording  # shared fixture: one real two-segment recording

INSTALL_COMMAND = (
    "~/.venvs/speech/bin/python -m speech_stack.model_assets install "
    "cohere-transcribe-2.0-nano-q4"
)


def _store(tmp_path: Path) -> SettingsStore:
    project = tmp_path / "project"
    return SettingsStore(project_root=project, state_root=project / ".state")


def _read(runtime: RuntimeCoordinator, gen: int, action: str = "read"):
    response = runtime.dispatch(component_cmd(gen, transcription_action=action))
    assert response.ok
    return response.payload["transcription_model"]


def _select(runtime: RuntimeCoordinator, gen: int, key: str, expected: int):
    response = runtime.dispatch(
        component_cmd(
            gen,
            transcription_action="select",
            transcription_model=key,
            expected_transcription_revision=expected,
        )
    )
    assert response.ok
    return response.payload["transcription_model"]


class _Session:
    def __init__(self, path: Path) -> None:
        self.session_dir = path
        path.mkdir(parents=True, exist_ok=True)
        create_state_dir(path)


class _Capture:
    """Smallest capture owner that freezes the snapshot the way Start does."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.session: _Session | None = None
        self._session: _Session | None = None
        self._runtime: RuntimeCoordinator | None = None
        self._transcriber = Transcriber(cfg=Config())
        self._transcriber._model_manager = MagicMock()
        self._transcriber._ready = True
        self._count = 0

    def _default_cfg(self) -> Config:
        return Config()

    def _ensure_transcriber(self) -> Transcriber:
        return self._transcriber

    def start(self, _payload: dict) -> str:
        self._count += 1
        session = _Session(self.root / f"session_{self._count}")
        self.session = self._session = session
        bind_capture_transcription_model(self, session)
        return str(session.session_dir)

    def stop(self) -> str:
        return "stopped"


def _runtime_with_capture(tmp_path: Path, caps) -> tuple[RuntimeCoordinator, _Capture]:
    recordings = tmp_path / "recordings"
    recordings.mkdir()
    capture = _Capture(recordings)
    runtime = RuntimeCoordinator(
        capture=capture,
        recordings_root=recordings,
        component_settings_store=_store(tmp_path),
    )
    capture._runtime = runtime
    runtime._transcription_capabilities_probe = caps
    return runtime, capture


# -- selection is refused until the files are installed ----------------------


def test_the_card_shows_the_state_and_command_until_the_files_are_installed(
    tmp_path: Path,
) -> None:
    caps = {"value": ready_caps(asset_state="partial")}
    runtime, _capture = _runtime_with_capture(tmp_path, lambda **_kw: caps["value"])
    try:
        assert COHERE_INSTALL_COMMAND == INSTALL_COMMAND
        card = _read(runtime, 1)["cohere"]
        assert (card["availability"], card["asset_state"]) == ("partial", "partial")
        assert card["install_command"] == INSTALL_COMMAND

        refused = _select(runtime, 2, COHERE_KEY, 0)
        assert (refused["status"], refused["code"]) == ("refused", "install_model")
        assert (refused["selected"], refused["revision"]) == (PARAKEET_KEY, 0)

        # The owner installs from Terminal; Recheck sees it and selection works.
        caps["value"] = ready_caps(asset_state="installed")
        card = _read(runtime, 3, "recheck")["cohere"]
        assert card["availability"] == "ready"
        assert card["install_command"] is None
        saved = _select(runtime, 4, COHERE_KEY, 0)
        assert (saved["status"], saved["selected"]) == ("saved", COHERE_KEY)
    finally:
        runtime.shutdown()


def test_a_selected_model_is_never_changed_by_what_the_files_look_like(
    tmp_path: Path,
) -> None:
    runtime, _capture = _runtime_with_capture(
        tmp_path, lambda **_kw: ready_caps(asset_state="installed")
    )
    try:
        assert _select(runtime, 1, COHERE_KEY, 0)["status"] == "saved"
        runtime._transcription_capabilities_probe = lambda **_kw: ready_caps(
            asset_state="missing"
        )
        body = _read(runtime, 2)
        assert body["selected"] == COHERE_KEY  # shown as the saved choice
        assert body["cohere"]["availability"] == "not_installed"
        assert body["cohere"]["install_command"] == INSTALL_COMMAND
        assert _select(runtime, 3, PARAKEET_KEY, 1)["status"] == "saved"
    finally:
        runtime.shutdown()


# -- a load failure the capabilities did not predict -------------------------


def _cohere_engine() -> Transcriber:
    engine = Transcriber(model_snapshot=resolve_transcription_model(COHERE_KEY))
    engine._ready = True
    engine._model_manager = MagicMock()
    return engine


def test_an_invalid_load_after_an_installed_report_shows_the_failure_and_command(
    tmp_path: Path,
) -> None:
    runtime, _capture = _runtime_with_capture(
        tmp_path, lambda **_kw: ready_caps(asset_state="installed")
    )
    try:
        assert _select(runtime, 1, COHERE_KEY, 0)["status"] == "saved"
        assert _read(runtime, 2)["cohere"]["availability"] == "ready"

        def invalid(_audio, **_kwargs):
            raise client.WorkerError("cohere_assets_invalid: checksum mismatch")

        with patch.object(client, "stt_pcm", side_effect=invalid):
            _cohere_engine().transcribe_batch(np.zeros(SAMPLE_RATE, np.float32), 5)

        body = _read(runtime, 3)
        card = body["cohere"]
        assert body["selected"] == COHERE_KEY  # the selection is not rewritten
        assert card["availability"] == "invalid"
        assert card["asset_state"] == "installed"  # what capabilities said
        assert card["failure_code"] == "cohere_assets_invalid"
        assert card["install_command"] == INSTALL_COMMAND
        assert _select(runtime, 4, PARAKEET_KEY, 1)["status"] == "saved"
        assert _select(runtime, 5, COHERE_KEY, 2)["status"] == "refused"

        # The installer repairs the files; Recheck clears the recorded failure.
        card = _read(runtime, 6, "recheck")["cohere"]
        assert (card["availability"], card["failure_code"]) == ("ready", None)
        assert last_cohere_failure() is None
    finally:
        runtime.shutdown()


def test_a_validated_cohere_reply_clears_the_recorded_failure(
    tmp_path: Path,
) -> None:
    runtime, _capture = _runtime_with_capture(
        tmp_path, lambda **_kw: ready_caps(asset_state="installed")
    )
    try:

        def invalid(_audio, **_kwargs):
            raise client.WorkerError("cohere_assets_invalid: checksum mismatch")

        engine = _cohere_engine()
        with patch.object(client, "stt_pcm", side_effect=invalid):
            engine.transcribe_batch(np.zeros(SAMPLE_RATE, np.float32), 5)
        assert _read(runtime, 1)["cohere"]["failure_code"] == "cohere_assets_invalid"

        with patch.object(client, "stt_pcm", side_effect=_cohere_stt):
            engine.transcribe_batch(np.zeros(SAMPLE_RATE, np.float32), 5)
        card = _read(runtime, 2)["cohere"]
        assert (card["availability"], card["failure_code"]) == ("ready", None)
    finally:
        runtime.shutdown()


# -- the recording's model is what is active ---------------------------------


def test_the_active_model_is_the_recordings_snapshot_not_the_saved_choice(
    tmp_path: Path,
) -> None:
    runtime, capture = _runtime_with_capture(
        tmp_path, lambda **_kw: ready_caps(asset_state="installed")
    )
    try:
        assert _read(runtime, 1)["active"] is None  # nothing is recording
        assert _select(runtime, 2, COHERE_KEY, 0)["status"] == "saved"
        assert runtime.dispatch({"command": "start"}).ok
        assert load_session_transcription_model(capture.session.session_dir).key == (
            COHERE_KEY
        )

        body = _select(runtime, 3, PARAKEET_KEY, 1)  # preference changes mid-recording
        assert body["selected"] == PARAKEET_KEY
        assert body["active"] == {"key": COHERE_KEY, "title": "Cohere Nano Q4"}

        assert runtime.dispatch({"command": "stop"}).ok
        assert _read(runtime, 4)["active"] is None
    finally:
        runtime.shutdown()


# -- reading capabilities never touches Record --------------------------------


def test_record_start_never_reads_capabilities_or_waits_on_the_settings_lock(
    tmp_path: Path,
) -> None:
    entered, release = threading.Event(), threading.Event()
    calls: list[str] = []

    def probe(**_kw):
        calls.append("probe")
        entered.set()
        release.wait(5)
        return ready_caps(asset_state="installed")

    runtime, capture = _runtime_with_capture(tmp_path, probe)
    answers: list[object] = []
    reader = threading.Thread(
        target=lambda: answers.append(
            runtime.dispatch(
                component_cmd(1, transcription_action="read", deadline=8.0)
            )
        )
    )
    try:
        reader.start()
        assert entered.wait(5)  # a Settings read is mid-probe
        with _store(tmp_path)._locked():  # and the settings flock is held
            started = time.monotonic()
            assert runtime.dispatch({"command": "start"}).ok
            assert time.monotonic() - started < 2.0
        assert calls == ["probe"], "Start read the daemon capabilities"
        assert capture.session is not None
    finally:
        release.set()
        reader.join(10)
        runtime.shutdown()


# -- a Cohere recording stopped while the files were missing -----------------


async def test_a_recording_stopped_without_the_files_is_repaired_once_installed(
    recording: Path,
) -> None:
    session = SimpleNamespace(session_dir=recording)
    audio_before = sorted(p.name for p in recording.rglob("*.wav"))
    assert audio_before
    snapshot_before = TRANSCRIPTION_MODEL.at(recording).read_bytes()

    def missing(_audio, **_kwargs):
        raise client.WorkerError("cohere_assets_missing: model files not installed")

    # Stop's pipeline calls this step. The files are gone, so it reports the
    # blocker, spends no attempt, and keeps the audio and the deferred rows.
    with (
        _real_gap_fill_transcriber(),
        patch.object(client, "stt_pcm", side_effect=missing),
        pytest.raises(RuntimeError, match="waiting for the speech model"),
    ):
        recover_gaps_before_summary(session, lambda _m: None, lambda: False)

    (row,) = gap_fills.load_rows(recording)
    assert row["status"] == gap_fills.NOT_ATTEMPTED
    assert row["reason"] == "cohere_assets_missing"
    assert row["provenance"]["retry_attempts"] == 0
    assert sorted(p.name for p in recording.rglob("*.wav")) == audio_before
    assert TRANSCRIPTION_MODEL.at(recording).read_bytes() == snapshot_before
    assert last_cohere_failure() == "cohere_assets_missing"

    # The owner installs from Terminal; the same repair step now recovers it
    # from the retained audio with the same snapshot, once, with nothing lost.
    with (
        _real_gap_fill_transcriber(),
        patch.object(client, "stt_pcm", side_effect=_cohere_stt) as stt,
    ):
        recover_gaps_before_summary(session, lambda _m: None, lambda: False)

    assert {c.kwargs["model"] for c in stt.call_args_list} == {COHERE_MODEL_ID}
    (row,) = gap_fills.load_rows(recording)
    assert (row["status"], row["text"]) == (gap_fills.FILLED, "burst 11000")
    assert _word_counts(recording) == [1, 1, 1]
    assert last_cohere_failure() is None
