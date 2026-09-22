"""Mounted-app contracts for aggregate-fed system audio."""

from __future__ import annotations

import threading
from unittest.mock import MagicMock, patch

import pytest

from scarecrow import shutdown
from scarecrow.app import AppState, InfoBar, ScarecrowApp
from tests.helpers import _mock_recorder, _mock_sys_capture, _mock_transcriber, _sys_app


@patch("scarecrow.capture_factories.app_system_capture_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_start_recording_uses_one_aggregate_rate(
    mock_session, mock_recorder_cls, mock_sys_cls
) -> None:
    mock_session.return_value = MagicMock()
    mock_recorder_cls.return_value = _mock_recorder()
    sys_capture = _mock_sys_capture()
    mock_sys_cls.return_value = sys_capture

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause()
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]

    assert app.state is AppState.RECORDING
    mock_sys_cls.assert_called_once_with(
        output_path=mock_session.return_value.audio_sys_path,
        sample_rate=48000,
    )
    sys_capture.start.assert_called_once()
    assert app._runtime_capture.resource_view.system is sys_capture
    assert app._tee_sample_rate == 48000


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_start_recording_without_aggregate_degrades_without_standalone_fallback(
    mock_session, mock_recorder_cls
) -> None:
    mock_session.return_value = MagicMock()
    mock_recorder_cls.return_value = _mock_recorder()

    async with _sys_app(mic_tap_handle=None).run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause()
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]

    assert app._runtime_capture.resource_view.system is None
    assert app._runtime_capture.resource_view.aggregate.target is None
    assert "System audio unavailable" in " ".join(
        str(line) for line in app._overlay_lines
    )


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_sys_audio_disabled_does_not_build_writer(
    mock_session, mock_recorder_cls
):
    mock_session.return_value = MagicMock()
    mock_recorder_cls.return_value = _mock_recorder()
    with patch("scarecrow.capture_factories.app_system_capture_factory") as sys_cls:
        app = ScarecrowApp(
            transcriber=_mock_transcriber(), sys_audio=False, mic_tap_handle=None
        )
        app._preflight_check = lambda: True  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            await pilot.press("enter")
            await pilot.pause()
            assert app.state is AppState.RECORDING
    sys_cls.assert_not_called()
    assert app._runtime_capture.resource_view.system is None


@patch("scarecrow.capture_factories.app_system_capture_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_info_bar_reports_aggregate_writer(
    mock_session, mock_recorder_cls, mock_sys_cls
) -> None:
    mock_session.return_value = MagicMock()
    mock_recorder_cls.return_value = _mock_recorder()
    mock_sys_cls.return_value = _mock_sys_capture()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause()
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app.query_one(InfoBar).has_sys_audio is True


@patch("scarecrow.capture_factories.app_system_capture_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_cleanup_stops_aggregate_writer(
    mock_session, mock_recorder_cls, mock_sys_cls
) -> None:
    mock_session.return_value = MagicMock()
    mock_recorder_cls.return_value = _mock_recorder()
    sys_capture = _mock_sys_capture()
    mock_sys_cls.return_value = sys_capture

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause()
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        shutdown.cleanup_stop_recorder(app, include_ui=False)

    sys_capture.stop.assert_called_once()


@pytest.mark.parametrize(
    ("is_durably_closed", "disk_write_failed", "warning_fragment"),
    [
        (False, False, "did not close durably"),
        (True, True, "disk-write failure"),
    ],
)
async def test_replaced_sys_capture_stop_surfaces_close_failure(
    is_durably_closed, disk_write_failed, warning_fragment
) -> None:
    async with _sys_app().run_test() as pilot:
        await pilot.pause()
        app = pilot.app
        old_capture = _mock_sys_capture()
        old_capture.is_durably_closed = is_durably_closed
        old_capture.disk_write_failed = disk_write_failed
        loop_thread = threading.current_thread()
        stop_threads = []
        old_capture.stop.side_effect = lambda: stop_threads.append(
            threading.current_thread()
        )
        app._plane.stop_replaced_sys_capture_off_loop(
            old_capture, _mock_sys_capture(), label="test"
        )
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert stop_threads
        assert stop_threads[0] is not loop_thread
        warning = app._overlay_lines[-1]
        assert warning_fragment in warning


async def test_replaced_sys_capture_stop_exception_surfaces_warning() -> None:
    async with _sys_app().run_test() as pilot:
        await pilot.pause()
        app = pilot.app
        old_capture = _mock_sys_capture()
        old_capture.stop.side_effect = RuntimeError("writer failed")

        app._plane.stop_replaced_sys_capture_off_loop(
            old_capture, _mock_sys_capture(), label="test"
        )
        await app.workers.wait_for_complete()
        await pilot.pause()

        assert any(
            "Could not stop previous system-audio capture" in line
            for line in app._overlay_lines
        )


def test_focus_and_standalone_recovery_api_are_removed() -> None:
    assert not hasattr(ScarecrowApp, "action_sys_focus")
    assert not hasattr(ScarecrowApp, "_check_sys_capture_loss")
    assert not hasattr(ScarecrowApp, "_poll_sys_focus")
