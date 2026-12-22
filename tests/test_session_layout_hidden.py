"""Recording start creates the hidden state folder only when asked to."""

from __future__ import annotations

import json
import logging
import stat
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from scarecrow import session_layout as layout
from scarecrow.capture_executor.monitoring import MonitoringMixin
from scarecrow.legacy_summary import native_pipeline
from scarecrow.native_runtime import (
    RuntimeCoordinator,
    RuntimeState,
    ScarecrowHeadlessCaptureOwner,
)
from scarecrow.pipeline import PostSessionResult
from scarecrow.session import Session
from scarecrow.session_layout import (
    LAYOUT_CLIENT_MARKER_NAME,
    ROOT_ALLOWED,
    STATE_DIR_NAME,
    is_root_allowed,
)
from tests._native_runtime_support import (
    _HeadlessBatch,
    _HeadlessResource,
    _HeadlessTranscriber,
    command,
)
from tests._session_layout_support import make_recording


def _owner() -> ScarecrowHeadlessCaptureOwner:
    """A headless owner that makes REAL sessions and fake audio resources."""
    return ScarecrowHeadlessCaptureOwner(
        transcriber=_HeadlessTranscriber(),
        session_factory=Session,
        recorder_factory=lambda **_kwargs: _HeadlessResource(),
        aec_factory=lambda **_kwargs: _HeadlessResource(),
        batch_factory=lambda **_kwargs: _HeadlessBatch(),
        sys_audio=False,
    )


def _start(tmp_path: Path, **payload: object):
    """Start a recording through the runtime; return (runtime, owner, reply)."""
    owner = _owner()
    events: list = []
    runtime = RuntimeCoordinator(capture=owner, event_sink=events.append)
    reply = runtime.dispatch(
        command("start", surface="native", recordings_dir=str(tmp_path), **payload)
    )
    return runtime, owner, reply


def assert_root_allowed(recording: Path) -> None:
    """Fail when any root entry of a hidden recording is outside ROOT_ALLOWED."""
    stray = sorted(
        entry.name for entry in recording.iterdir() if not is_root_allowed(entry.name)
    )
    assert not stray, f"root entries outside ROOT_ALLOWED: {stray}"


def _run_fake_pipeline(runtime, owner, recording: Path) -> None:
    """Stop, then run post-processing through a stage that writes its outputs."""

    def stage(_directory, **_kwargs) -> PostSessionResult:
        # Capture audio and the root summary are recording content.
        (recording / "audio.flac").write_bytes(b"fLaC")
        (recording / "summary.md").write_text("## Summary\n\nDone.\n")
        (recording / "reports").mkdir(exist_ok=True)
        (recording / "exports").mkdir(exist_ok=True)
        # Every state file goes through the layout owner, as production does.
        layout.diarization_path(recording, "mic", 1).write_text("{}")
        layout.embeddings_path(recording, "mic", 1).write_text("{}")
        layout.SPEAKERS.at(recording).write_text("{}")
        layout.CAPTURE_GAIN.at(recording).write_text("{}")
        layout.LIVE_SUMMARY.at(recording).write_text("{}")
        layout.SUMMARY_REQUESTS.at(recording).mkdir(exist_ok=True)
        layout.SUMMARY_VERSIONS.at(recording).mkdir(exist_ok=True)
        return PostSessionResult()

    assert runtime.dispatch(command("stop", "stop-1")).ok
    assert runtime.state is RuntimeState.PROCESSING
    with patch.object(native_pipeline, "run_post_session_pipeline") as pipeline:
        pipeline.side_effect = stage
        assert runtime.start_pending_postprocessing()
        worker = owner._pipeline_thread
        assert worker is not None
        worker.join(timeout=5.0)
        assert not worker.is_alive()
    assert pipeline.call_count == 1


def test_hidden_start_pipeline_leaves_only_allowed_root_entries(tmp_path):
    runtime, owner, reply = _start(tmp_path, state_layout="hidden")
    assert reply.ok
    recording = Path(owner._session.session_dir)
    assert (recording / STATE_DIR_NAME).is_dir()
    _run_fake_pipeline(runtime, owner, recording)
    recording = Path(owner._session.session_dir)
    assert_root_allowed(recording)
    state = {entry.name for entry in (recording / STATE_DIR_NAME).iterdir()}
    assert {"speakers.json", "capture_gain.json", "diarization_mic.json"} <= state
    # Nothing a state file would be called leaked into the root.
    root = {entry.name for entry in recording.iterdir()}
    assert not root & {"speakers.json", "capture_gain.json", "live_summary.json"}


def test_root_allowed_check_fails_on_a_stray_root_entry(tmp_path):
    recording = make_recording(tmp_path, "hidden")
    (recording / "transcript.jsonl").write_text("")
    assert_root_allowed(recording)
    (recording / "recording_document.json").write_text("{}")
    with pytest.raises(AssertionError, match=r"recording_document\.json"):
        assert_root_allowed(recording)


@pytest.mark.parametrize(
    "name",
    [
        "audio.wav",
        "audio.flac",
        "audio_sys.wav",
        "audio_seg2.wav",
        "audio_sys_seg12.flac",
        "audio.wav.incomplete",
        "audio.wav.partial",
        "audio.flac.tmp",
        "transcript.jsonl",
        "summary.md",
        "reports",
        "exports",
        "attachments",
        ".active",
        ".active.claim.lock",
        ".discarded",
        ".resume",
        ".incomplete",
        ".scarecrow-trash-action.json",
        ".scarecrow",
    ],
)
def test_root_allowed_accepts_content_markers_and_the_state_dir(name):
    assert is_root_allowed(name)


@pytest.mark.parametrize(
    "name",
    [
        "recording_document.json",
        ".native-pipeline.json",
        "summary_versions",
        "speakers.json",
        "aec_near_input.wav",
        "audio_compaction.json",
        "attachments.json",
        "audio.wav.bak",
        "audio.ogg",
        "summary.html",
        ".scarecrow.moving",
        ".scarecrow-layout.json",
        ".scarecrow/",
    ],
)
def test_root_allowed_rejects_state_names(name):
    assert not is_root_allowed(name)
    assert ROOT_ALLOWED.fullmatch(name) is None


def test_start_without_state_layout_creates_no_state_dir_or_marker(tmp_path):
    runtime, owner, reply = _start(tmp_path)
    assert reply.ok
    recording = Path(owner._session.session_dir)
    assert not (recording / STATE_DIR_NAME).exists()
    assert not (tmp_path / LAYOUT_CLIENT_MARKER_NAME).exists()
    # Flat keeps every state file at the root, exactly as before.
    assert {".active", "transcript.jsonl", "live_transcript_format.json"} <= {
        entry.name for entry in recording.iterdir()
    }
    assert runtime.dispatch(command("stop", "stop-1")).ok


@pytest.mark.parametrize("value", ["flat", "", None, True, 1, "Hidden", ["hidden"]])
def test_any_other_state_layout_value_is_an_error_reply(tmp_path, value):
    _runtime, owner, reply = _start(tmp_path, state_layout=value)
    assert not reply.ok
    assert owner._session is None
    assert list(tmp_path.iterdir()) == []


def test_hidden_start_creates_a_private_state_dir_first(tmp_path):
    runtime, owner, reply = _start(tmp_path, state_layout="hidden")
    assert reply.ok
    recording = Path(owner._session.session_dir)
    state = recording / STATE_DIR_NAME
    assert stat.S_IMODE(state.stat().st_mode) == 0o700
    assert layout.state_dir(recording) == state
    assert runtime.dispatch(command("stop", "stop-1")).ok


def test_each_start_logs_the_layout_it_chose(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    for payload, expected in (({}, "flat"), ({"state_layout": "hidden"}, "hidden")):
        caplog.clear()
        runtime, _unused, reply = _start(tmp_path, **payload)
        assert reply.ok
        messages = [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]
        assert f"recording layout for this start: {expected}" in messages
        assert runtime.dispatch(command("stop", "stop-1")).ok
        runtime.dispatch(command("discard", "discard-1"))


def test_first_hidden_start_records_the_client_once(tmp_path):
    marker = tmp_path / LAYOUT_CLIENT_MARKER_NAME
    first = Session(base_dir=tmp_path, hidden_layout=True)
    value = json.loads(marker.read_text())
    assert list(value) == ["hidden_layout_client_seen_at"]
    seen = datetime.fromisoformat(value["hidden_layout_client_seen_at"])
    assert seen.tzinfo is not None
    assert stat.S_IMODE(marker.stat().st_mode) == 0o600
    before = marker.read_bytes()
    second = Session(base_dir=tmp_path, hidden_layout=True)
    assert marker.read_bytes() == before
    assert first.session_dir != second.session_dir
    # A flat start neither creates nor touches it.
    marker.unlink()
    Session(base_dir=tmp_path)
    assert not marker.exists()
    assert not list(tmp_path.glob(".scarecrow-layout.json.*"))


def test_open_existing_never_creates_a_state_dir(tmp_path):
    recording = make_recording(tmp_path, "flat")
    (recording / "transcript.jsonl").write_text("")
    Session.open_existing(recording)
    assert not (recording / STATE_DIR_NAME).exists()
    assert not (tmp_path / LAYOUT_CLIENT_MARKER_NAME).exists()


def test_hidden_start_writes_nothing_before_the_state_dir(tmp_path, monkeypatch):
    seen_at_creation = []
    real = layout.create_state_dir

    def spy(recording):
        seen_at_creation.append(sorted(p.name for p in Path(recording).iterdir()))
        return real(recording)

    monkeypatch.setattr("scarecrow.session.core.create_state_dir", spy)
    session = Session(base_dir=tmp_path, hidden_layout=True)
    assert seen_at_creation == [[]]
    assert (session.session_dir / STATE_DIR_NAME).is_dir()


def test_failed_state_dir_creation_leaves_no_half_layout(tmp_path, monkeypatch):
    def fail(_recording):
        raise OSError("synthetic mkdir failure")

    monkeypatch.setattr("scarecrow.session.core.create_state_dir", fail)
    with pytest.raises(OSError, match="synthetic"):
        Session(base_dir=tmp_path, name="rec", hidden_layout=True)
    assert not (tmp_path / "rec").exists()
    assert not (tmp_path / LAYOUT_CLIENT_MARKER_NAME).exists()


def test_make_session_passes_hidden_only_when_requested(tmp_path):
    calls = []

    class _Owner:
        _session_factory = staticmethod(lambda **kwargs: calls.append(kwargs) or "s")

        @staticmethod
        def _default_cfg():
            from scarecrow.config import config

            return config

    assert MonitoringMixin._make_session(_Owner, {"recordings_dir": tmp_path}) == "s"
    assert "hidden_layout" not in calls[-1]
    payload = {"recordings_dir": tmp_path, "state_layout": "hidden"}
    MonitoringMixin._make_session(_Owner, payload)
    assert calls[-1]["hidden_layout"] is True
    with pytest.raises(ValueError, match="state_layout"):
        MonitoringMixin._make_session(
            _Owner, {"recordings_dir": tmp_path, "state_layout": "flat"}
        )
    assert len(calls) == 2


def test_stray_state_dir_over_a_flat_document_warns_once(tmp_path, caplog):
    from scarecrow.recording_document_io import read_sidecar_or_recovery

    recording = make_recording(tmp_path, "flat")
    layout.create_state_dir(recording)
    (recording / "recording_document.json").write_text("{}")
    caplog.set_level(logging.WARNING)
    assert read_sidecar_or_recovery(recording) is None
    assert read_sidecar_or_recovery(recording) is None
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1
    assert str(recording) in warnings[0].getMessage()
    # A healthy hidden recording and a flat one stay quiet.
    caplog.clear()
    hidden = make_recording(tmp_path, "hidden", "healthy")
    assert read_sidecar_or_recovery(hidden) is None
    assert read_sidecar_or_recovery(make_recording(tmp_path, "flat", "plain")) is None
    assert not [r for r in caplog.records if r.levelno == logging.WARNING]
