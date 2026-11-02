"""Call-mode make-up gain: another app's voice processing quiets the built-in mic.

Regression for BLOCKER-MIC-SILENT (2026-10-21): during a FaceTime/Teams call
macOS switched the built-in mic to its raw 3-channel array and Scarecrow
recorded speech about 32 dB down, so the meter never moved and no mic lines
were transcribed.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from scarecrow import mic_call_mode
from scarecrow.aec_capture import EchoCancelledCapture
from scarecrow.capture_executor.capture_signals import CaptureSignalsMixin
from scarecrow.capture_executor.monitoring import MonitoringMixin
from scarecrow.config import Config
from tests._aec_capture_support import MIC_CHANNELS, TOTAL_CHANNELS, _get_callback
from tests._aec_capture_support import aec_env as aec_env

BUILT_IN = mic_call_mode.BUILT_IN_MIC_UID


@pytest.mark.parametrize(
    ("uid", "channels", "expected"),
    [
        (BUILT_IN, 1, False),
        (BUILT_IN, 3, True),
        (BUILT_IN, None, None),
        (BUILT_IN, 0, None),
        ("SomeUSBMic", 3, False),
        (None, 3, False),
    ],
)
def test_call_mode_classification(uid, channels, expected) -> None:
    assert mic_call_mode.call_mode_from_channels(uid, channels) is expected


def test_gain_matches_measured_drop() -> None:
    assert abs(mic_call_mode.CALL_MODE_GAIN - 10 ** (32 / 20)) < 1e-9


def test_read_call_mode_reads_live_channel_count(monkeypatch) -> None:
    from scarecrow import _coreaudio

    channels = {"value": 3}
    monkeypatch.setattr(
        _coreaudio, "devices_with_string_property", lambda _sel, _uid: iter([107])
    )
    monkeypatch.setattr(_coreaudio, "input_channel_count", lambda _d: channels["value"])
    assert mic_call_mode.read_call_mode(BUILT_IN) is True
    channels["value"] = 1
    assert mic_call_mode.read_call_mode(BUILT_IN) is False
    assert mic_call_mode.read_call_mode("SomeUSBMic") is False


def test_raw_recorder_boosts_stt_and_vad_but_archives_original(tmp_path: Path) -> None:
    from scarecrow.recorder import AudioRecorder

    cfg = Config(
        SAMPLE_RATE=16000,
        RECORDING_SAMPLE_RATE=16000,
        MIC_GAIN=1.0,
        MIC_CALL_MODE_GAIN=mic_call_mode.CALL_MODE_GAIN,
    )
    mocks = {"sounddevice": MagicMock(), "soundfile": MagicMock()}
    with patch.dict("sys.modules", mocks):
        recorder = AudioRecorder(tmp_path / "audio.wav", sample_rate=16000, cfg=cfg)
        recorder._recording = True
        # About -63 dBFS: the level measured in call mode.
        indata = np.full((1024, 1), 23, dtype=np.int16)
        recorder._callback(indata, 1024, None, None)

        _tag, queued = recorder._write_queue.get_nowait()
        assert np.all(queued == 23), "raw archive keeps the device's samples"
        boosted = np.int16(23 * mic_call_mode.CALL_MODE_GAIN)
        assert np.all(recorder._audio_chunks[0] == boosted)
        assert recorder._chunk_energies[0] == pytest.approx(
            mic_call_mode.CALL_MODE_GAIN * 23 / 32768.0, rel=1e-4
        )
        assert recorder._chunk_energies[0] > cfg.VAD_SILENCE_THRESHOLD
        assert recorder.peak_level > 0.02, "meter moves"


def test_aec_boosts_mic_before_apm_not_far_reference(aec_env) -> None:
    cfg = Config(SAMPLE_RATE=16000, MIC_CALL_MODE_GAIN=mic_call_mode.CALL_MODE_GAIN)
    cap = EchoCancelledCapture(cfg=cfg)
    cap.start()
    callback = _get_callback(aec_env["fake_sd"])
    block = np.zeros((1024, TOTAL_CHANNELS), dtype=np.float32)
    block[:, :MIC_CHANNELS] = 0.0007  # about -63 dBFS
    block[:, MIC_CHANNELS:] = 0.1
    callback(block, len(block), None, None)
    mic_block, far_block, *_ = cap._queue.get_nowait()
    assert mic_block == pytest.approx(
        np.full(1024, 0.0007 * mic_call_mode.CALL_MODE_GAIN), rel=1e-4
    )
    assert far_block == pytest.approx(np.full(1024, 0.1))
    cap.stop()


def test_aec_clips_boosted_mic(aec_env) -> None:
    cfg = Config(SAMPLE_RATE=16000, MIC_CALL_MODE_GAIN=mic_call_mode.CALL_MODE_GAIN)
    cap = EchoCancelledCapture(cfg=cfg)
    cap.start()
    callback = _get_callback(aec_env["fake_sd"])
    block = np.full((1024, TOTAL_CHANNELS), 0.5, dtype=np.float32)
    callback(block, len(block), None, None)
    mic_block, *_ = cap._queue.get_nowait()
    assert float(np.max(np.abs(mic_block))) <= 1.0
    cap.stop()


class _Monitor(CaptureSignalsMixin):
    _liveness_event = MonitoringMixin._liveness_event

    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg
        self._liveness_alerts: set[str] = set()
        self.statuses: list[tuple[str, bool]] = []

    def _default_cfg(self) -> Config:
        return self._cfg

    def _runtime_status(self, message, *, warning=False, error=False) -> None:
        self.statuses.append((message, warning))

    def _selected_mic_uid(self, _name):
        return BUILT_IN


def test_monitor_applies_and_clears_gain_once_per_transition(monkeypatch) -> None:
    state = {"value": True}
    monkeypatch.setattr(mic_call_mode, "read_call_mode", lambda _uid: state["value"])
    cfg = Config(MIC_CALL_MODE_GAIN=1.0)
    monitor = _Monitor(cfg)
    aec = MagicMock(_mic_uid=BUILT_IN)

    for _ in range(3):
        monitor._check_mic_call_mode(MagicMock(), aec)
    assert cfg.MIC_CALL_MODE_GAIN == mic_call_mode.CALL_MODE_GAIN
    assert len(monitor.statuses) == 1 and monitor.statuses[0][1] is False
    assert monitor.statuses[0][0] == "Microphone adjusted for call"
    assert "call:mode" not in monitor._liveness_alerts

    state["value"] = None  # failed read keeps the gain
    monitor._check_mic_call_mode(MagicMock(), aec)
    assert cfg.MIC_CALL_MODE_GAIN == mic_call_mode.CALL_MODE_GAIN

    state["value"] = False
    monitor._check_mic_call_mode(MagicMock(), aec)
    assert cfg.MIC_CALL_MODE_GAIN == 1.0
    assert monitor.statuses[-1] == ("Microphone returned to normal", False)
    assert "call:mode" not in monitor._liveness_alerts

    state["value"] = True  # a second call reports adjustment again
    monitor._check_mic_call_mode(MagicMock(), aec)
    assert len(monitor.statuses) == 3


def test_monitor_clears_gain_between_recordings(monkeypatch) -> None:
    monkeypatch.setattr(mic_call_mode, "read_call_mode", lambda _uid: True)
    cfg = Config(MIC_CALL_MODE_GAIN=1.0)
    monitor = _Monitor(cfg)
    monitor._check_mic_call_mode(MagicMock(), MagicMock(_mic_uid=BUILT_IN))
    monitor._clear_mic_call_mode()
    assert cfg.MIC_CALL_MODE_GAIN == 1.0
    assert "call:mode" not in monitor._liveness_alerts


def test_monitor_resolves_raw_recorder_uid_once(monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(
        mic_call_mode, "read_call_mode", lambda uid: calls.append(uid) or False
    )
    monitor = _Monitor(Config())
    resolved = []
    monitor._selected_mic_uid = lambda name: resolved.append(name) or BUILT_IN
    mic = MagicMock(_opened_device_id=None)
    for _ in range(3):
        monitor._check_mic_call_mode(mic, None)
    assert calls == [BUILT_IN] * 3
    assert resolved == [None]
