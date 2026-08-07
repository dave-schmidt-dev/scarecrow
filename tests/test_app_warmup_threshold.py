"""Regression coverage for per-instance watchdog warm-up grace.

A long-running session can create a new recorder, sys capture, or AEC stream.
Those objects must receive their own warm-up window; session elapsed time is
not a proxy for the age of a replacement capture.
"""

from __future__ import annotations

import time
from unittest.mock import MagicMock

from scarecrow.app import AppState, ScarecrowApp
from tests.helpers import (
    _app,
    _install_sync_teardown,
    _mock_recorder,
    _mock_sys_capture,
)

NOW = 1000.0
MID_SESSION = 60
DISCRIMINATING_AGE = 5.0  # > 3s loss threshold, < 10s warm-up grace


def test_warmup_threshold_uses_capture_age_not_session_age() -> None:
    app = _app()

    assert app._warmup_threshold(NOW - DISCRIMINATING_AGE, NOW) == 10.0
    assert app._warmup_threshold(NOW - 11.0, NOW) == app._DEVICE_LOSS_THRESHOLD
    assert app._warmup_threshold(0.0, NOW) == app._DEVICE_LOSS_THRESHOLD


def test_warmup_threshold_is_independent_of_session_elapsed() -> None:
    app = _app()
    app._elapsed = MID_SESSION

    # The old implementation selected 3s solely from this session age. The
    # replacement capture is only 5s old and still receives the 10s grace.
    assert app._warmup_threshold(NOW - DISCRIMINATING_AGE, NOW) == app._WARMUP_GRACE
    assert app._DEVICE_LOSS_THRESHOLD < app._WARMUP_GRACE


def _recording_mic_app(recorder: MagicMock) -> ScarecrowApp:
    app = _app()
    app._sync_info_bar = MagicMock()  # type: ignore[method-assign]
    app.state = AppState.RECORDING
    app._audio_recorder = recorder
    app._rotation_pending = False
    app._mic_muted = False
    app._sync_audio_devices_if_stale = lambda: False  # type: ignore[method-assign]
    app._warn_transcript = MagicMock()  # type: ignore[method-assign]
    app._set_status = MagicMock()  # type: ignore[method-assign]
    return app


def test_mid_session_recorder_rebuild_gets_its_own_grace() -> None:
    recorder = _mock_recorder()
    recorder.has_received_callback = True
    recorder.seconds_since_last_callback = DISCRIMINATING_AGE
    recorder.default_device_changed = False
    recorder.is_stream_dead = False
    recorder.is_stream_active = False
    recorder._start_monotonic = time.monotonic() - DISCRIMINATING_AGE

    app = _recording_mic_app(recorder)
    app._elapsed = MID_SESSION

    app._check_device_loss()

    recorder.restart_stream.assert_not_called()


def test_active_stall_waits_for_capture_warmup() -> None:
    recorder = _mock_recorder()
    recorder.has_received_callback = True
    recorder.seconds_since_last_callback = DISCRIMINATING_AGE
    recorder.default_device_changed = False
    recorder.is_stream_dead = False
    recorder.is_stream_active = True
    recorder._start_monotonic = time.monotonic() - DISCRIMINATING_AGE

    app = _recording_mic_app(recorder)
    app._elapsed = MID_SESSION
    _install_sync_teardown(app)

    app._check_device_loss()

    recorder.restart_stream.assert_not_called()


def test_active_stall_restarts_after_capture_warmup() -> None:
    recorder = _mock_recorder()
    recorder.has_received_callback = True
    recorder.seconds_since_last_callback = DISCRIMINATING_AGE
    recorder.default_device_changed = False
    recorder.is_stream_dead = False
    recorder.is_stream_active = True
    recorder._start_monotonic = time.monotonic() - 11.0

    app = _recording_mic_app(recorder)
    app._elapsed = MID_SESSION
    _install_sync_teardown(app)

    app._check_device_loss()

    recorder.restart_stream.assert_called_once()


def _recording_aec_app(aec: MagicMock) -> ScarecrowApp:
    app = _app()
    app._sync_info_bar = MagicMock()  # type: ignore[method-assign]
    app.state = AppState.RECORDING
    app._mic_muted = False
    app._rotation_pending = False
    app._aec_capture = aec
    app._audio_recorder = _mock_recorder()
    app._tick_restarted_aggregates = set()
    app._tick_start_alive = {"sys": False, "aec": False}
    app._aec_recovery_abandoned = False
    app._aec_recovery_failing = False
    app._aec_recovery_failures = 0
    app._aec_full_rebuild_failures = 0
    app._aec_last_alive_state = None
    app._aec_alive_since = None
    app._last_aec_recovery_time = 0.0
    app._last_aec_full_rebuild_time = 0.0
    app._warn_transcript = MagicMock()  # type: ignore[method-assign]
    _install_sync_teardown(app)
    return app


def test_mid_session_aec_rebuild_gets_its_own_grace() -> None:
    aec = MagicMock()
    aec.is_alive = False
    aec.has_received_callback = True
    aec.restart_stream = MagicMock()

    app = _recording_aec_app(aec)
    app._elapsed = MID_SESSION
    app._aec_started_at = time.monotonic() - DISCRIMINATING_AGE

    app._recover_aec_if_dead()

    aec.restart_stream.assert_not_called()


def test_aec_recovers_after_its_own_grace_expires() -> None:
    aec = MagicMock()
    aec.is_alive = False
    aec.has_received_callback = True
    aec.restart_stream = MagicMock()

    app = _recording_aec_app(aec)
    app._elapsed = MID_SESSION
    app._aec_started_at = time.monotonic() - 11.0

    app._recover_aec_if_dead()

    aec.restart_stream.assert_called_once()


def test_mid_session_sys_capture_gets_its_own_grace() -> None:
    sys_capture = _mock_sys_capture()
    sys_capture.is_alive = False
    sys_capture.has_received_callback = False
    sys_capture._start_monotonic = time.monotonic() - DISCRIMINATING_AGE

    app = _app()
    app._sync_info_bar = MagicMock()  # type: ignore[method-assign]
    app.state = AppState.RECORDING
    app._rotation_pending = False
    app._sys_standalone_active = True
    app._sys_muted = False
    app._sys_capture = sys_capture
    app._sys_capture_recovery_abandoned = False
    app._sys_capture_last_alive_state = None
    app._sys_capture_alive_since = None
    app._sys_capture_recovery_failing = False
    app._sys_capture_recovery_failures = 0
    app._last_sys_capture_recovery_time = 0.0
    app._tick_restarted_aggregates = set()
    app._tick_start_alive = {"sys": False, "aec": False}
    app._elapsed = MID_SESSION

    app._check_sys_capture_loss()

    assert app._sys_capture_recovery_failures == 0
    sys_capture.restart_stream.assert_not_called()
