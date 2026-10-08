"""Startup recovery of interrupted recordings and targeted postprocessing recovery."""

from __future__ import annotations

import json
import threading
import time
import wave
from pathlib import Path

import pytest

from scarecrow.native_runtime import (
    EventName,
    RuntimeCoordinator,
    RuntimeErrorCode,
    RuntimeState,
    ScarecrowHeadlessCaptureOwner,
)
from scarecrow.session import Session
from tests._native_runtime_support import FakeCapture, command


def _finalized_protected_session(recordings: Path, *, n_segments: int = 2) -> Session:
    session = Session(base_dir=recordings)
    session.finalize()
    (session.session_dir / ".native-processing-control.json").write_text(
        json.dumps(
            {
                "version": 1,
                "action": "skip",
                "n_segments": n_segments,
                "sys_audio_enabled": True,
                "skip_summary": False,
            }
        ),
        encoding="utf-8",
    )
    return session


def _mark_not_live(session: Session) -> None:
    marker = json.loads(session.active_marker_path.read_text(encoding="utf-8"))
    marker.update({"pid": 2_000_000_000, "create_time": 1.0})
    session.active_marker_path.write_text(json.dumps(marker), encoding="utf-8")


def _write_closed_wav(path: Path) -> None:
    """Make a small real RIFF/WAV fixture without touching audio hardware."""
    with wave.open(str(path), "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(16_000)
        output.writeframes(b"\0\0" * 16)


def test_recover_interrupted_recording_creates_checkpoint_only_for_closed_wavs(
    tmp_path, monkeypatch
) -> None:
    from scarecrow import config as config_module

    recordings = tmp_path / "recordings"
    session = Session(base_dir=recordings)
    _write_closed_wav(session.audio_path)
    _write_closed_wav(session.audio_sys_path)
    transcript_before = session.transcript_path.read_text(encoding="utf-8")
    _mark_not_live(session)
    monkeypatch.setattr(config_module.config, "DEFAULT_RECORDINGS_DIR", recordings)
    owner = ScarecrowHeadlessCaptureOwner()

    assert owner.recover_postprocessing(session.session_dir.name) == "resumable"

    checkpoint = json.loads(
        (session.session_dir / ".native-pipeline.json").read_text(encoding="utf-8")
    )
    assert checkpoint == {
        "version": 1,
        "completed": [],
        "n_segments": 1,
        "sys_audio_enabled": True,
        "skip_summary": False,
    }
    assert session.transcript_path.read_text(encoding="utf-8") == transcript_before
    assert session.audio_path.exists() and session.audio_sys_path.exists()


@pytest.mark.parametrize("corrupt,incomplete", [(True, False), (False, True)])
def test_recover_interrupted_recording_refuses_corrupt_or_incomplete_wavs(
    tmp_path, monkeypatch, corrupt, incomplete
) -> None:
    from scarecrow import config as config_module

    recordings = tmp_path / "recordings"
    session = Session(base_dir=recordings)
    if corrupt:
        session.audio_path.write_bytes(b"not a wav")
    else:
        _write_closed_wav(session.audio_path)
    _write_closed_wav(session.audio_sys_path)
    if incomplete:
        session.audio_path.with_name("audio.wav.incomplete").touch()
    transcript_before = session.transcript_path.read_text(encoding="utf-8")
    _mark_not_live(session)
    marker_before = session.active_marker_path.read_text(encoding="utf-8")
    monkeypatch.setattr(config_module.config, "DEFAULT_RECORDINGS_DIR", recordings)
    owner = ScarecrowHeadlessCaptureOwner()

    assert owner.recover_postprocessing(session.session_dir.name) == "protected"

    assert "manual recovery required" in (owner.recovery_warning or "")
    assert not (session.session_dir / ".native-pipeline.json").exists()
    assert session.active_marker_path.read_text(encoding="utf-8") == marker_before
    assert session.transcript_path.read_text(encoding="utf-8") == transcript_before


def test_startup_discovery_leaves_plain_interrupted_recording_for_explicit_review(
    tmp_path, monkeypatch
) -> None:
    from scarecrow import config as config_module

    recordings = tmp_path / "recordings"
    session = Session(base_dir=recordings)
    _write_closed_wav(session.audio_path)
    _mark_not_live(session)
    marker_before = session.active_marker_path.read_text(encoding="utf-8")
    monkeypatch.setattr(config_module.config, "DEFAULT_RECORDINGS_DIR", recordings)
    owner = ScarecrowHeadlessCaptureOwner()

    assert owner.recover_postprocessing() is None

    assert not (session.session_dir / ".native-pipeline.json").exists()
    assert session.active_marker_path.read_text(encoding="utf-8") == marker_before


def test_recover_postprocessing_targets_named_session_leaving_others_untouched(
    tmp_path, monkeypatch
) -> None:
    from scarecrow import config as config_module

    recordings = tmp_path / "recordings"
    older = _finalized_protected_session(recordings, n_segments=3)
    time.sleep(0.01)
    newer = _finalized_protected_session(recordings, n_segments=5)
    _mark_not_live(older)
    _mark_not_live(newer)
    monkeypatch.setattr(config_module.config, "DEFAULT_RECORDINGS_DIR", recordings)
    owner = ScarecrowHeadlessCaptureOwner()

    assert owner.recover_postprocessing(older.session_dir.name) == "resumable"

    assert owner.session.session_dir == older.session_dir
    checkpoint = json.loads(
        (older.session_dir / ".native-pipeline.json").read_text(encoding="utf-8")
    )
    assert checkpoint["n_segments"] == 3
    assert not (newer.session_dir / ".native-pipeline.json").exists()
    newer_marker = json.loads(newer.active_marker_path.read_text(encoding="utf-8"))
    assert newer_marker["pid"] == 2_000_000_000


def test_recover_postprocessing_refuses_marker_owned_by_live_process(
    tmp_path, monkeypatch
) -> None:
    from scarecrow import config as config_module

    recordings = tmp_path / "recordings"
    session = _finalized_protected_session(recordings)
    monkeypatch.setattr(config_module.config, "DEFAULT_RECORDINGS_DIR", recordings)
    owner = ScarecrowHeadlessCaptureOwner()

    assert owner.recover_postprocessing(session.session_dir.name) == "protected"

    assert owner.recovery_warning is not None
    assert "ownership changed" in owner.recovery_warning
    assert owner.session is None


def test_recover_command_refuses_with_busy_while_recording() -> None:
    capture = FakeCapture()
    runtime = RuntimeCoordinator(capture=capture)

    assert runtime.dispatch(command("start")).ok
    response = runtime.dispatch(command("recover", session_dir="whatever"))

    assert not response.ok
    assert response.error_code is RuntimeErrorCode.BUSY
    assert capture.calls == [("start", {})]


def test_recover_command_dispatches_targeted_recovery_and_resumes_pipeline() -> None:
    class RecoveringCapture(FakeCapture):
        def __init__(self) -> None:
            super().__init__()
            self.recovered_with: str | None = None
            self.post_processing_pending = True
            self.recovery_warning = None

        def recover_postprocessing(self, session_name: str) -> str | None:
            self.recovered_with = session_name
            return "resumable"

        def begin_postprocessing(self, callback) -> bool:
            self.calls.append(("begin_postprocessing", None))
            return True

    capture = RecoveringCapture()
    runtime = RuntimeCoordinator(capture=capture)

    response = runtime.dispatch(command("recover", session_dir="2026-09-10-030000"))

    assert response.ok
    assert capture.recovered_with == "2026-09-10-030000"
    assert ("begin_postprocessing", None) in capture.calls


@pytest.mark.parametrize(
    ("command_name", "action", "final_state"),
    [
        ("skip_processing", "skip", RuntimeState.STOPPED),
        ("discard_processing", "discard", RuntimeState.DISCARDED),
    ],
)
def test_processing_control_commands_acknowledge_before_current_stage_exits(
    tmp_path, monkeypatch, command_name, action, final_state
) -> None:
    from scarecrow.pipeline import NativePipelineControlRequestedError

    session = Session(base_dir=tmp_path)
    owner = ScarecrowHeadlessCaptureOwner(sys_audio=False)
    owner._session = session
    owner._post_processing_pending = True
    runtime = RuntimeCoordinator(capture=owner)
    runtime._state = RuntimeState.PROCESSING
    runtime._postprocessing_ready = True
    stage_started = threading.Event()
    allow_stage_exit = threading.Event()
    pipeline_finished = threading.Event()

    def blocked_pipeline(*_args, processing_control, **_kwargs):
        stage_started.set()
        assert allow_stage_exit.wait(1)
        raise NativePipelineControlRequestedError(processing_control())

    monkeypatch.setattr(
        "scarecrow.pipeline.run_native_post_session_pipeline", blocked_pipeline
    )
    runtime.bind_event_sink(
        lambda event: (
            pipeline_finished.set()
            if event.name is EventName.PIPELINE_FINISHED
            else None
        )
    )
    assert runtime.start_pending_postprocessing()
    assert stage_started.wait(1)

    response = runtime.dispatch(command(command_name, "control"))

    assert response.ok
    assert response.payload["action"] == action
    assert not pipeline_finished.is_set()
    assert session.session_dir.exists()
    allow_stage_exit.set()
    assert pipeline_finished.wait(1)
    assert runtime.state is final_state
    events = runtime.drain_events()
    finished = next(
        event for event in events if event.name is EventName.PIPELINE_FINISHED
    )
    assert finished.payload["processing_skipped"] is (action == "skip")
    assert finished.payload["discarded"] is (action == "discard")
    if action == "skip":
        assert session.session_dir.exists()
        assert not session.active_marker_path.exists()
    else:
        discarded = tmp_path / ".discarded" / session.session_dir.name
        assert discarded.exists()
        assert not (discarded / ".active").exists()


@pytest.mark.parametrize(
    "payload",
    [
        {"session_dir": "selected", "expected_marker_digest": "0" * 64},
        {
            "session_dir": "selected",
            "action": "resume_legacy",
            "expected_marker_digest": "0" * 64,
        },
        {
            "session_dir": "../outside",
            "action": "reprocess_legacy",
            "expected_marker_digest": "0" * 64,
        },
        {
            "session_dir": "selected",
            "action": "reprocess_legacy",
            "expected_marker_digest": None,
        },
        {
            "session_dir": "selected",
            "action": "reprocess_legacy",
            "expected_marker_digest": "A" * 64,
        },
        {
            "session_dir": "selected",
            "action": "reprocess_legacy",
            "expected_marker_digest": "0",
        },
        {
            "session_dir": "selected",
            "action": "reprocess_legacy",
            "expected_marker_digest": "0" * 64,
            "force": True,
        },
    ],
)
def test_explicit_legacy_reprocess_requires_exact_intent_and_digest(tmp_path, payload):
    capture = FakeCapture()
    runtime = RuntimeCoordinator(capture=capture, recordings_root=tmp_path)
    try:
        response = runtime.dispatch(
            {"command": "recover", "request_id": "invalid-intent", "payload": payload}
        )
        assert not response.ok
        assert response.error_code is RuntimeErrorCode.INVALID_COMMAND
        assert runtime.state is RuntimeState.IDLE
    finally:
        runtime.shutdown()
