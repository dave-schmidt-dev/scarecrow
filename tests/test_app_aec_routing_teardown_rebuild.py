"""
_cleanup_clear_recorder's final AEC teardown, _build_fresh_aec's
rebuild/fallback/identity-transfer behavior, and _start_recording's INV-4 AEC-
construction fallback.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from scarecrow import (
    capture,
    capture_aec,
    shutdown,
)
from scarecrow.app import AppState, ScarecrowApp
from tests._app_aec_routing_support import _mock_aec
from tests.helpers import (
    _app,
    _mock_recorder,
    _mock_sys_capture,
    _mock_transcriber,
)

# ---------------------------------------------------------------------------
# _cleanup_clear_recorder — final AEC teardown (CR-4)
# ---------------------------------------------------------------------------


async def test_cleanup_clear_recorder_stops_and_clears_aec() -> None:
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        aec = _mock_aec(is_alive=True)
        app._runtime_capture.update_resources(aec=aec)
        app._runtime_capture.update_resources(mic=_mock_recorder())
        app._runtime_capture.update_resources(system=_mock_sys_capture())

        shutdown.cleanup_clear_recorder(app)

        aec.stop.assert_called_once()
        assert app._runtime_capture.resource_view.aec is None
        assert app._runtime_capture.resource_view.mic is None
        assert app._runtime_capture.resource_view.system is None


async def test_cleanup_clear_recorder_tolerates_missing_aec() -> None:
    """A missing AEC capture must not make cleanup raise."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        app._runtime_capture.update_resources(aec=None)
        app._runtime_capture.update_resources(mic=_mock_recorder())

        shutdown.cleanup_clear_recorder(app)  # must not raise

        assert app._runtime_capture.resource_view.aec is None
        assert app._runtime_capture.resource_view.mic is None


async def test_cleanup_clear_recorder_swallows_stop_exception() -> None:
    """A raising aec.stop() must not prevent _aec_capture from being cleared."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        aec = _mock_aec(is_alive=True)
        aec.stop.side_effect = RuntimeError("aggregate teardown failed")
        app._runtime_capture.update_resources(aec=aec)
        app._runtime_capture.update_resources(mic=_mock_recorder())

        shutdown.cleanup_clear_recorder(app)  # must not raise

        assert app._runtime_capture.resource_view.aec is None


# ---------------------------------------------------------------------------
# _build_fresh_aec — rebuild/fallback identity (Step 3.4)
# ---------------------------------------------------------------------------


@patch("scarecrow.capture_factories.fresh_aec_factory")
def test_build_fresh_aec_no_old_builds_and_starts(mock_aec_cls) -> None:
    """With no old capture, build and start a fresh AEC capture."""
    fresh = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = fresh
    cfg = MagicMock()

    result = capture_aec.build_fresh_aec(None, cfg, False)

    mock_aec_cls.assert_called_once_with(cfg=cfg, far_sink_holder=None)
    fresh.start.assert_called_once()
    fresh.pause.assert_not_called()
    assert result is fresh


@patch("scarecrow.capture_factories.fresh_aec_factory")
def test_build_fresh_aec_with_old_and_muted_stops_builds_pauses(
    mock_aec_cls,
) -> None:
    """With an old capture present and mic muted, stop, rebuild, and pause it;
    mute state must carry across
    a rebuild rather than resetting to unmuted."""
    old = _mock_aec(is_alive=True)
    fresh = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = fresh
    cfg = MagicMock()

    result = capture_aec.build_fresh_aec(old, cfg, True)

    old.stop.assert_called_once()
    mock_aec_cls.assert_called_once_with(cfg=cfg, far_sink_holder=None)
    fresh.start.assert_called_once()
    fresh.pause.assert_called_once()
    assert result is fresh


@patch("scarecrow.capture_factories.fresh_aec_factory")
def test_build_fresh_aec_supplied_handle_passed_to_aec(mock_aec_cls) -> None:
    fresh = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = fresh
    cfg = MagicMock()
    sentinel_handle = object()

    result = capture_aec.build_fresh_aec(
        None, cfg, False, mic_tap_handle=sentinel_handle
    )

    mock_aec_cls.assert_called_once_with(
        mic_tap_handle=sentinel_handle, cfg=cfg, far_sink_holder=None
    )
    fresh.start.assert_called_once()
    assert result is fresh


@patch("scarecrow.capture_factories.fresh_aec_factory")
def test_build_fresh_aec_recovery_transfers_old_handle(mock_aec_cls) -> None:
    old = _mock_aec(is_alive=False)
    fresh = _mock_aec(is_alive=True)
    handle = object()
    old.detach_mic_tap_handle.return_value = handle
    mock_aec_cls.return_value = fresh
    cfg = MagicMock()

    result = capture_aec.build_fresh_aec(old, cfg, False, reuse_old_handle=True)

    old.detach_mic_tap_handle.assert_called_once()
    old.stop.assert_not_called()
    mock_aec_cls.assert_called_once_with(
        mic_tap_handle=handle, cfg=cfg, far_sink_holder=None
    )
    assert result is fresh


@patch("scarecrow.capture_factories.fresh_aec_factory")
def test_build_fresh_aec_recovery_failed_start_stays_degraded(mock_aec_cls) -> None:
    old = _mock_aec(is_alive=False)
    old.detach_mic_tap_handle.return_value = object()
    fresh = _mock_aec(is_alive=False)
    mock_aec_cls.return_value = fresh

    result = capture_aec.build_fresh_aec(old, MagicMock(), False, reuse_old_handle=True)

    fresh.start.assert_called_once()
    fresh.stop.assert_called_once()
    assert result is None


@patch("scarecrow.capture_factories.fresh_aec_factory")
def test_build_fresh_aec_recovery_failed_handoff_cleans_old_capture(
    mock_aec_cls,
) -> None:
    old = _mock_aec(is_alive=False)
    old.detach_mic_tap_handle.side_effect = RuntimeError("stream close failed")

    with pytest.raises(RuntimeError, match="stream close failed"):
        capture_aec.build_fresh_aec(old, MagicMock(), False, reuse_old_handle=True)

    old.stop.assert_called_once()
    mock_aec_cls.assert_not_called()


@patch("scarecrow.capture_factories.fresh_aec_factory")
def test_build_fresh_aec_recovery_without_old_handle_stays_degraded(
    mock_aec_cls,
) -> None:
    old = _mock_aec(is_alive=False)
    old.detach_mic_tap_handle.return_value = None

    result = capture_aec.build_fresh_aec(old, MagicMock(), False, reuse_old_handle=True)

    old.detach_mic_tap_handle.assert_called_once()
    mock_aec_cls.assert_not_called()
    assert result is None


@patch("scarecrow.capture_factories.fresh_aec_factory")
def test_build_fresh_aec_default_handle_is_none_constructs_without_kwarg(
    mock_aec_cls,
) -> None:
    fresh = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = fresh
    cfg = MagicMock()

    result = capture_aec.build_fresh_aec(None, cfg, False)

    mock_aec_cls.assert_called_once_with(cfg=cfg, far_sink_holder=None)
    fresh.start.assert_called_once()
    fresh.pause.assert_not_called()
    assert result is fresh


# ---------------------------------------------------------------------------
# INV-4 fallback — _start_recording's AEC construction (Step 3.4)
# ---------------------------------------------------------------------------


@patch("scarecrow.capture_factories.fresh_aec_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_start_recording_aec_dead_falls_back_to_raw(
    mock_session_cls, mock_recorder_cls, mock_aec_cls
) -> None:
    """INV-4: EchoCancelledCapture.start() never raises — on failure is_alive
    stays False. Recording must proceed anyway (AEC never blocks recording),
    ``_aec_capture`` holds the dead instance, and ``_stt_mic_source`` must
    fall back to the raw recorder for the whole session."""
    mock_session_cls.return_value = MagicMock()
    raw = _mock_recorder()
    mock_recorder_cls.return_value = raw
    dead_aec = _mock_aec(is_alive=False)
    mock_aec_cls.return_value = dead_aec

    # on_mount() auto-calls _start_recording() (guarded by _preflight_check,
    # which _app(with_transcriber=True) overrides to True) BEFORE the pilot
    app = _app(with_transcriber=True)
    async with app.run_test() as pilot:
        app = pilot.app  # type: ignore[assignment]
        app._start_recording()  # no-op: on_mount already started it
        await pilot.pause(delay=0.3)

        assert app.state is AppState.RECORDING
        assert app._runtime_capture.resource_view.aec is dead_aec
        assert capture._stt_mic_source(app) is raw


@patch("scarecrow.capture_factories.fresh_aec_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_start_recording_aec_alive_becomes_stt_source(
    mock_session_cls, mock_recorder_cls, mock_aec_cls
) -> None:
    """Primary path: the AEC capture _start_recording constructs, once alive,
    IS the STT mic source (routed through the real construction call, not a
    hand-assigned mock)."""
    mock_session_cls.return_value = MagicMock()
    raw = _mock_recorder()
    mock_recorder_cls.return_value = raw
    live_aec = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = live_aec

    app = _app(with_transcriber=True)
    async with app.run_test() as pilot:
        app = pilot.app  # type: ignore[assignment]
        app._start_recording()  # no-op: on_mount already started it
        await pilot.pause(delay=0.3)

        assert app.state is AppState.RECORDING
        assert app._runtime_capture.resource_view.aec is live_aec
        assert capture._stt_mic_source(app) is live_aec


@patch("scarecrow.capture_factories.fresh_aec_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_start_recording_passes_preset_mic_tap_handle_to_aec(
    mock_session_cls, mock_recorder_cls, mock_aec_cls
) -> None:
    """The pre-built mic_tap_handle (2026-07-22 sys-audio-silence fix —
    created in __main__ before any sounddevice stream opens) must be
    threaded through to EchoCancelledCapture's construction as-is, and
    consumed (cleared to None) so nothing later could reuse a one-shot
    startup handle."""
    mock_session_cls.return_value = MagicMock()
    mock_recorder_cls.return_value = _mock_recorder()
    live_aec = _mock_aec(is_alive=True)
    mock_aec_cls.return_value = live_aec

    sentinel_handle = object()
    app = ScarecrowApp(transcriber=_mock_transcriber(), mic_tap_handle=sentinel_handle)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        app = pilot.app  # type: ignore[assignment]
        app._start_recording()  # no-op: on_mount already started it
        await pilot.pause(delay=0.3)

        _, kwargs = mock_aec_cls.call_args
        assert kwargs["mic_tap_handle"] is sentinel_handle
        assert app._runtime_capture.resource_view.mic_tap is None
