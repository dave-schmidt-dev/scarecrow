"""Tests for device resolution and aggregate-safe refresh workers."""

from __future__ import annotations

import subprocess
from concurrent.futures import Future
from unittest.mock import MagicMock, patch

import pytest

from scarecrow import devices
from tests.helpers import _mock_recorder, _mock_sys_capture


def _sp_result(stdout: str) -> MagicMock:
    result = MagicMock()
    result.stdout = stdout
    return result


def test_is_bluetooth_input_uses_profiler_and_name():
    sd = MagicMock()
    sd.default.device = (0, 1)
    sd.query_devices.return_value = {"name": "AirPods Pro"}
    with (
        patch.dict("sys.modules", {"sounddevice": sd}),
        patch(
            "subprocess.run",
            return_value=_sp_result(
                '{"SPBluetoothDataType": [{"device_title": [{"AirPods Pro": {}}]}]}'
            ),
        ),
    ):
        assert devices.is_bluetooth_input() == (True, "AirPods Pro")


def test_is_bluetooth_input_keyword_fallback():
    sd = MagicMock()
    sd.default.device = (0, 1)
    sd.query_devices.return_value = {"name": "Jabra Elite"}
    with (
        patch.dict("sys.modules", {"sounddevice": sd}),
        patch("subprocess.run", side_effect=subprocess.TimeoutExpired("cmd", 3)),
    ):
        assert devices.is_bluetooth_input() == (True, "Jabra Elite")


def test_find_input_index_by_name_requires_input_channels():
    sd = MagicMock()
    sd.query_devices.return_value = [
        {"name": "Mic", "max_input_channels": 0},
        {"name": "Mic", "max_input_channels": 2},
    ]
    assert devices.find_input_index_by_name(sd, "Mic") == 1


def test_start_input_device_resolves_name_before_opening():
    recorder = _mock_recorder()
    sd = MagicMock()
    sd.query_devices.return_value = [
        {"name": "Output", "max_input_channels": 0},
        {"name": "USB Mic", "max_input_channels": 2},
    ]
    with patch.dict("sys.modules", {"sounddevice": sd}):
        result = devices.start_input_device(
            recorder, mic_muted=True, device_id=9, device_name="USB Mic"
        )
    assert result == 1
    recorder.set_device.assert_called_once_with(1)
    recorder.start.assert_called_once()
    recorder.pause.assert_called_once()


@patch("scarecrow.capture_factories.device_recorder_factory")
def test_switch_input_device_waits_stops_builds_and_starts(mock_rec_cls):
    old = _mock_recorder()
    new = _mock_recorder()
    mock_rec_cls.return_value = new
    cfg = MagicMock(RECORDING_SAMPLE_RATE=16000)
    done = Future[str | None]()
    done.set_result("done")

    result = devices.switch_input_device(
        new_mic_path="/tmp/seg.wav",
        device_id=7,
        cfg=cfg,
        mic_muted=False,
        pre_futures=[done],
        old_recorder=old,
    )

    old.stop.assert_called_once()
    mock_rec_cls.assert_called_once_with(
        output_path="/tmp/seg.wav", sample_rate=16000, device=7, cfg=cfg
    )
    new.start.assert_called_once()
    assert result.mic_recorder is new


@patch("scarecrow.capture_factories.device_recorder_factory")
def test_switch_input_device_can_return_unstarted_recorder(mock_rec_cls):
    old = _mock_recorder()
    new = _mock_recorder()
    mock_rec_cls.return_value = new
    cfg = MagicMock(RECORDING_SAMPLE_RATE=16000)

    result = devices.switch_input_device(
        new_mic_path="/tmp/seg.wav",
        device_id=7,
        cfg=cfg,
        mic_muted=False,
        pre_futures=[],
        old_recorder=old,
        start_recorder=False,
    )

    new.start.assert_not_called()
    assert result.mic_recorder is new


def _refresh_sd():
    sd = MagicMock()
    sd.query_devices.return_value = [
        {"name": "Built-in Mic", "max_input_channels": 1},
    ]
    return sd


def test_refresh_devices_stops_both_cycles_and_rebuilds():
    old_mic = _mock_recorder()
    old_sys = _mock_sys_capture()
    new_mic = _mock_recorder()
    new_sys = _mock_sys_capture()
    build = MagicMock(return_value=(new_mic, new_sys))
    sd = _refresh_sd()

    with patch.dict("sys.modules", {"sounddevice": sd}):
        result = devices.refresh_devices(
            old_mic_recorder=old_mic,
            old_sys_capture=old_sys,
            pinned_mic_name="Built-in Mic",
            next_seg=3,
            build_recorders=build,
        )

    old_mic.stop.assert_called_once()
    old_sys.stop.assert_called_once()
    sd._terminate.assert_called_once()
    sd._initialize.assert_called_once()
    build.assert_called_once_with(3, mic_device_id=0)
    assert result.new_mic_device_id == 0
    assert result.mic_recorder is new_mic
    assert result.sys_capture is new_sys


def test_refresh_devices_skip_reinit_and_tolerate_missing_recorders():
    sd = _refresh_sd()
    build = MagicMock(return_value=(None, None))

    with patch.dict("sys.modules", {"sounddevice": sd}):
        result = devices.refresh_devices(
            old_mic_recorder=None,
            old_sys_capture=None,
            pinned_mic_name=None,
            next_seg=1,
            build_recorders=build,
            skip_reinit=True,
        )

    sd._terminate.assert_not_called()
    sd._initialize.assert_not_called()
    build.assert_called_once_with(1, mic_device_id=None)
    assert result == devices.DeviceRefreshResult(None, None, None)


def test_refresh_devices_reinit_failure_propagates():
    sd = _refresh_sd()
    sd._initialize.side_effect = RuntimeError("PortAudio init failed")
    build = MagicMock()

    with (
        patch.dict("sys.modules", {"sounddevice": sd}),
        pytest.raises(RuntimeError, match="PortAudio init failed"),
    ):
        devices.refresh_devices(
            old_mic_recorder=None,
            old_sys_capture=None,
            pinned_mic_name=None,
            next_seg=1,
            build_recorders=build,
        )

    build.assert_not_called()
