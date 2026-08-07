"""Mounted-app contracts for aggregate-fed system audio."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from scarecrow.app import AppState, InfoBar, ScarecrowApp
from tests.helpers import _mock_recorder, _mock_sys_capture, _mock_transcriber, _sys_app


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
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
    assert app._sys_capture is sys_capture
    assert app._tee_sample_rate == 48000


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_start_recording_without_aggregate_degrades_without_standalone_fallback(
    mock_session, mock_recorder_cls
) -> None:
    mock_session.return_value = MagicMock()
    mock_recorder_cls.return_value = _mock_recorder()

    async with _sys_app(mic_tap_handle=None).run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause()
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]

    assert app._sys_capture is None
    assert app._far_sink_holder.target is None
    assert "System audio unavailable" in " ".join(
        str(line) for line in app._overlay_lines
    )


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_sys_audio_disabled_does_not_build_writer(
    mock_session, mock_recorder_cls
):
    mock_session.return_value = MagicMock()
    mock_recorder_cls.return_value = _mock_recorder()
    with patch("scarecrow.sys_audio.SystemAudioCapture") as sys_cls:
        app = ScarecrowApp(
            transcriber=_mock_transcriber(), sys_audio=False, mic_tap_handle=None
        )
        app._preflight_check = lambda: True  # type: ignore[method-assign]
        async with app.run_test() as pilot:
            await pilot.press("enter")
            await pilot.pause()
            assert app.state is AppState.RECORDING
    sys_cls.assert_not_called()
    assert app._sys_capture is None


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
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


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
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
        app._cleanup_stop_recorder(include_ui=False)

    sys_capture.stop.assert_called_once()


def test_focus_and_standalone_recovery_api_are_removed() -> None:
    assert not hasattr(ScarecrowApp, "action_sys_focus")
    assert not hasattr(ScarecrowApp, "_check_sys_capture_loss")
    assert not hasattr(ScarecrowApp, "_poll_sys_focus")
