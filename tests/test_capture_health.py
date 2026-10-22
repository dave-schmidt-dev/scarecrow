"""Live capture health sidecar and its read-only reader (TASKS LIVE-STATUS)."""

from __future__ import annotations

import importlib.util
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from scarecrow.capture_executor import capture_health as ch
from scarecrow.capture_executor.capture_health import CaptureHealthMixin
from scarecrow.capture_executor.monitoring import MonitoringMixin
from scarecrow.config import Config

ROOT = Path(__file__).resolve().parents[1]


def _load_reader():
    spec = importlib.util.spec_from_file_location(
        "capture_status_under_test", ROOT / "scripts" / "capture_status.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _Owner(CaptureHealthMixin):
    _liveness_event = MonitoringMixin._liveness_event

    def __init__(self, path: Path | None, session_dir: Path | None = None) -> None:
        self._health_path = path
        self._cfg = Config(MIC_GAIN=1.0)
        self._liveness_alerts: set[str] = set()
        self._paused = False
        self._elapsed = 12
        self._session = SimpleNamespace(session_dir=session_dir)
        self.now = 1000.0
        self.statuses: list[str] = []

    def _monotonic(self) -> float:
        return self.now

    def _default_cfg(self) -> Config:
        return self._cfg

    def _runtime_status(self, message, *, warning=False, error=False) -> None:
        self.statuses.append(message)


def _source(peak: float, last_callback: float = 999.5):
    return SimpleNamespace(_held_peak=peak, _last_callback_time=last_callback)


def _observe(owner, mic, system, *, mic_muted=False, sys_muted=False):
    owner._observe_capture_health(
        mic, system, None, mic_muted=mic_muted, sys_muted=sys_muted
    )


def test_sidecar_publishes_window_peak_on_interval(tmp_path) -> None:
    path = tmp_path / ".logs" / "capture_health.json"
    owner = _Owner(path, tmp_path / "rec")
    _observe(owner, _source(0.1), _source(0.2))
    first = json.loads(path.read_text())
    assert first["state"] == "recording"
    assert first["mic"]["window_peak_dbfs"] == -20.0
    assert first["mic"]["seconds_since_callback"] == 0.5
    assert first["session_dir"] == str(tmp_path / "rec")

    owner.now += 1.0
    _observe(owner, _source(0.5), _source(0.2))  # louder, but not due yet
    assert json.loads(path.read_text()) == first
    owner.now += ch.HEALTH_INTERVAL_SECONDS
    _observe(owner, _source(0.01), _source(0.2))
    later = json.loads(path.read_text())
    assert later["mic"]["window_peak_dbfs"] == pytest.approx(-6.0, abs=0.1)
    assert not list(path.parent.glob(".*.tmp")), "atomic replace leaves no temp"


def test_muted_mic_reports_muted_not_level(tmp_path) -> None:
    path = tmp_path / "capture_health.json"
    owner = _Owner(path)
    _observe(owner, _source(0.0), _source(0.2), mic_muted=True)
    health = json.loads(path.read_text())
    assert health["mic"]["muted"] is True
    assert health["mic"]["window_peak_dbfs"] is None


def test_no_path_writes_nothing(tmp_path) -> None:
    owner = _Owner(None)
    _observe(owner, _source(0.1), _source(0.2))
    owner._publish_capture_idle()
    assert not list(tmp_path.iterdir())


def test_idle_written_once_after_recording(tmp_path) -> None:
    path = tmp_path / "capture_health.json"
    owner = _Owner(path)
    owner._publish_capture_idle()
    assert not path.exists(), "never recorded: no idle file"
    _observe(owner, _source(0.1), _source(0.2))
    owner._publish_capture_idle()
    assert json.loads(path.read_text())["state"] == "idle"


def test_low_mic_warns_after_30s_with_system_audio_and_clears(tmp_path) -> None:
    owner = _Owner(None)
    quiet, playing = _source(0.0005), _source(0.2)
    for _ in range(7):  # 30 s at 5 s steps
        _observe(owner, quiet, playing)
        owner.now += 5.0
    assert any("Microphone level is very low" in s for s in owner.statuses)
    assert "mic:level_low" in owner._liveness_alerts
    _observe(owner, _source(0.05), playing)
    assert "mic:level_low" not in owner._liveness_alerts


@pytest.mark.parametrize(
    ("mic_muted", "sys_peak"), [(True, 0.2), (False, 0.0), (False, 0.001)]
)
def test_low_mic_never_fires_when_muted_or_nothing_plays(
    tmp_path, mic_muted, sys_peak
) -> None:
    owner = _Owner(None)
    for _ in range(10):
        _observe(owner, _source(0.0005), _source(sys_peak), mic_muted=mic_muted)
        owner.now += 5.0
    assert owner.statuses == []


def _fresh_sidecar(path: Path, session_dir: Path, *, age: float = 1.0) -> None:
    stamp = datetime.now(UTC) - timedelta(seconds=age)
    path.write_text(
        json.dumps(
            {
                "schema": 1,
                "updated_at": stamp.isoformat(timespec="seconds"),
                "state": "recording",
                "session_dir": str(session_dir),
                "elapsed": 30,
                "mic": {"uid": "BuiltInMicrophoneDevice", "window_peak_dbfs": -30.0},
                "sys": {"window_peak_dbfs": -20.0},
                "alerts": [],
            }
        )
    )


def _session(tmp_path: Path) -> Path:
    session = tmp_path / "rec"
    session.mkdir()
    lines = [
        {"type": "transcript", "source": "mic", "text": f"line {i}"} for i in range(8)
    ]
    (session / "transcript.jsonl").write_text(
        "".join(json.dumps(e) + "\n" for e in lines)
    )
    return session


def _snapshot(directory: Path) -> dict:
    return {
        p.relative_to(directory): (p.read_bytes(), os.stat(p).st_mtime_ns)
        for p in sorted(directory.rglob("*"))
        if p.is_file()
    }


def test_reader_reports_live_recording_read_only(tmp_path, monkeypatch, capsys) -> None:
    reader = _load_reader()
    session = _session(tmp_path)
    sidecar = tmp_path / "capture_health.json"
    _fresh_sidecar(sidecar, session)
    monkeypatch.setattr(reader, "session_is_live", lambda _d: True)
    before = _snapshot(tmp_path)
    assert reader.main(["--path", str(sidecar), "--lines", "3"]) == 0
    out = capsys.readouterr().out
    assert "State: recording" in out and "BuiltInMicrophoneDevice" in out
    assert "[mic] line 7" in out and "[mic] line 4" not in out
    assert _snapshot(tmp_path) == before, "reader must not write or touch files"


def test_reader_exits_2_when_stale_idle_missing_or_owner_gone(
    tmp_path, monkeypatch
) -> None:
    reader = _load_reader()
    session = _session(tmp_path)
    sidecar = tmp_path / "capture_health.json"
    monkeypatch.setattr(reader, "session_is_live", lambda _d: True)
    assert reader.main(["--path", str(sidecar)]) == 2  # missing
    _fresh_sidecar(sidecar, session, age=60)
    assert reader.main(["--path", str(sidecar)]) == 2  # stale
    _fresh_sidecar(sidecar, session)
    monkeypatch.setattr(reader, "session_is_live", lambda _d: False)
    assert reader.main(["--path", str(sidecar)]) == 2  # owner gone
    sidecar.write_text(json.dumps({"state": "idle", "updated_at": "x"}))
    assert reader.main(["--path", str(sidecar)]) == 2


def test_reader_exits_1_on_corrupt_sidecar(tmp_path) -> None:
    reader = _load_reader()
    sidecar = tmp_path / "capture_health.json"
    sidecar.write_text("{not json")
    assert reader.main(["--path", str(sidecar)]) == 1


def test_production_bridge_publishes_to_project_logs() -> None:
    assert ch.default_health_path() == ROOT / ".logs" / "capture_health.json"
    source = (ROOT / "scarecrow" / "native_bridge" / "server.py").read_text()
    assert "health_path=default_health_path()" in source


def test_health_read_never_decays_the_owner_meter(tmp_path) -> None:
    from scarecrow.recorder import AudioRecorder

    recorder = AudioRecorder.__new__(AudioRecorder)
    import threading

    recorder._lock = threading.Lock()
    recorder._held_peak = 0.5
    recorder._peak_decay = 0.1
    owner = _Owner(tmp_path / "capture_health.json")
    for _ in range(3):
        _observe(owner, recorder, None)
        owner.now += ch.HEALTH_INTERVAL_SECONDS
    assert recorder.peak_level == 0.5


def _production_owner(tmp_path: Path):
    from scarecrow.native_runtime import (
        RuntimeCoordinator,
        ScarecrowHeadlessCaptureOwner,
    )
    from tests._native_runtime_support import _HeadlessResource

    path = tmp_path / "capture_health.json"
    owner = ScarecrowHeadlessCaptureOwner(sys_audio=False, health_path=path)
    RuntimeCoordinator(capture=owner, event_sink=lambda _event: None)
    owner._recording = True
    owner._audio_recorder = _HeadlessResource()
    return owner, path


def test_poll_keeps_sidecar_fresh_while_paused(tmp_path) -> None:
    owner, path = _production_owner(tmp_path)
    owner._paused = True
    owner.poll()
    health = json.loads(path.read_text())
    assert health["state"] == "paused"
    assert health["mic"]["muted"] is True


def test_stop_marks_sidecar_idle_and_drops_call_mode_gain(tmp_path) -> None:
    owner, path = _production_owner(tmp_path)
    owner._paused = True
    owner.poll()
    owner._mic_call_mode = True
    owner._default_cfg().MIC_CALL_MODE_GAIN = 40.0
    owner.stop()
    assert json.loads(path.read_text())["state"] == "idle"
    assert owner._default_cfg().MIC_CALL_MODE_GAIN == 1.0


def test_discard_marks_sidecar_idle_and_drops_call_mode_gain(tmp_path) -> None:
    owner, path = _production_owner(tmp_path)
    owner._paused = True
    owner.poll()
    owner._mic_call_mode = True
    owner._default_cfg().MIC_CALL_MODE_GAIN = 40.0
    owner.discard()
    assert json.loads(path.read_text())["state"] == "idle"
    assert owner._default_cfg().MIC_CALL_MODE_GAIN == 1.0


def test_system_capture_age_comes_from_ingest_progress(tmp_path) -> None:
    path = tmp_path / "capture_health.json"
    owner = _Owner(path)
    system = SimpleNamespace(_held_peak=0.2, capture_progress={"last_frame_at": 998.0})
    _observe(owner, _source(0.1), system)
    assert json.loads(path.read_text())["sys"]["seconds_since_callback"] == 2.0


def test_batch_exhaustion_emits_transcription_gap_warning(tmp_path: Path) -> None:
    """A live batch that exhausts retries stays a WARNING and carries transcription_gap.

    The Mac client reads the payload key ``code`` as ``event.errorCode``. The
    timeline warning record stays; the event is not downgraded to a status.
    """
    from unittest.mock import MagicMock, patch

    import numpy as np

    from scarecrow.capture_executor.core import HeadlessCaptureExecutor
    from scarecrow.native_runtime import RuntimeCoordinator
    from scarecrow.runtime_protocol import EventName, RuntimeErrorCode
    from scarecrow.transcriber import Transcriber

    transcriber = Transcriber()
    transcriber._ready = True
    transcriber._model_manager = MagicMock()
    owner = HeadlessCaptureExecutor(transcriber=transcriber)
    runtime = RuntimeCoordinator(recordings_root=tmp_path)
    owner._runtime = runtime
    timeline: list[dict] = []

    def _keep(event: dict) -> bool:
        timeline.append(dict(event))
        return True

    owner._recording = True
    owner._session = MagicMock()
    owner._session.append_event.side_effect = _keep
    batch = owner._build_batch()
    try:
        with (
            patch.object(
                transcriber, "_transcribe_parakeet", side_effect=RuntimeError("boom")
            ),
            patch("scarecrow.transcriber.time.sleep"),
        ):
            assert (
                transcriber.transcribe_batch(
                    np.zeros(1600, dtype=np.float32), batch_elapsed=1
                )
                is None
            )
        events = runtime.drain_events()
    finally:
        batch.shutdown(wait=True)
        runtime.shutdown()

    warnings = [
        event
        for event in events
        if event.name is EventName.WARNING and "missed some audio" in str(event.payload)
    ]
    assert len(warnings) == 1
    assert warnings[0].payload["code"] == RuntimeErrorCode.TRANSCRIPTION_GAP.value
    assert not any(
        event.name is EventName.STATUS and "missed some audio" in str(event.payload)
        for event in events
    )
    assert timeline and timeline[-1]["type"] == "warning"
    assert "missed some audio" in timeline[-1]["text"]
