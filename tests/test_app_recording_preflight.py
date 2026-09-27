"""
Session I/O startup failure handling and the device preflight/warning checks (no input
devices, device-query failure, Bluetooth input warning, recorder warning surfacing).
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

from scarecrow import capture
from scarecrow.app import AppState, ScarecrowApp
from scarecrow.session import Session
from tests.helpers import (
    _mock_recorder,
    _mock_transcriber,
)

# ---------------------------------------------------------------------------
# Session I/O startup failure handling
# ---------------------------------------------------------------------------


@patch("scarecrow.capture_factories.app_session_factory")
async def test_start_recording_handles_session_creation_failure(
    mock_session_cls,
) -> None:
    """Session creation failure must call _show_error and leave state as IDLE."""
    mock_session_cls.side_effect = OSError("disk full")

    app = ScarecrowApp(transcriber=_mock_transcriber())
    app._preflight_check = lambda: False  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._preflight_check = lambda: True  # type: ignore[method-assign]

        error_messages: list[str] = []
        original_show_error = app._show_error

        def track_error(msg: str, **kwargs) -> None:
            error_messages.append(msg)
            original_show_error(msg, **kwargs)

        app._show_error = track_error  # type: ignore[method-assign]

        app._start_recording()
        await pilot.pause()

        assert app.state is AppState.IDLE, (
            "State must remain IDLE after session failure"
        )
        assert app._runtime_capture.resource_view.session is None, (
            "_session must not be set after failure"
        )
        assert error_messages, (
            "_show_error must be called after session creation failure"
        )


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_start_recording_releases_active_marker_when_recorder_start_fails(
    mock_session_cls, mock_recorder_cls, tmp_path: Path
) -> None:
    """INV-5: if AudioRecorder.start() fails during startup, the just-created
    session never reaches Phase 2 (post_exit_cleanup) — _completed_session is
    never set on this abort path, so nothing else will ever release the
    .active marker. The startup-failure unwind must release it itself.
    """
    real_session = Session(base_dir=tmp_path)
    assert real_session.active_marker_path.exists()
    mock_session_cls.return_value = real_session

    mock_rec = _mock_recorder()
    mock_rec.start.side_effect = RuntimeError("device busy")
    mock_recorder_cls.return_value = mock_rec

    app = ScarecrowApp(transcriber=_mock_transcriber())
    app._preflight_check = lambda: False  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._preflight_check = lambda: True  # type: ignore[method-assign]

        app._start_recording()
        await pilot.pause()

        assert app._runtime_capture.resource_view.session is None, (
            "_session must not be set after failure"
        )

    assert not real_session.active_marker_path.exists(), (
        "marker must be released when the recorder fails to start — nothing "
        "else will ever process this aborted session (INV-5)"
    )


# ---------------------------------------------------------------------------
# Audit gap: _preflight_check failure paths
# ---------------------------------------------------------------------------


@patch("sounddevice.query_devices")
async def test_preflight_check_shows_error_when_no_input_devices(
    mock_qd,
) -> None:
    """_preflight_check must return False and show error when no audio input found."""
    mock_qd.return_value = [{"max_input_channels": 0, "name": "dummy output only"}]

    mock_transcriber = MagicMock()
    mock_transcriber.is_ready = True

    app = ScarecrowApp(transcriber=mock_transcriber)
    async with app.run_test() as pilot:
        await pilot.pause()
        result = app._preflight_check()

    assert result is False
    assert app._status_is_error is True
    assert "No audio input" in app._status_message


@patch("sounddevice.query_devices")
async def test_preflight_check_shows_error_when_device_query_fails(
    mock_qd,
) -> None:
    """_preflight_check must return False and show error when query_devices raises."""
    mock_qd.side_effect = OSError("no audio subsystem")

    mock_transcriber = MagicMock()
    mock_transcriber.is_ready = True

    app = ScarecrowApp(transcriber=mock_transcriber)
    async with app.run_test() as pilot:
        await pilot.pause()
        result = app._preflight_check()

    assert result is False
    assert app._status_is_error is True
    assert "Could not query" in app._status_message


@patch("scarecrow.devices.is_bluetooth_input", return_value=(True, "AirPods"))
@patch(
    "sounddevice.query_devices",
    return_value=[{"max_input_channels": 1, "name": "AirPods"}],
)
def test_preflight_check_warns_for_bluetooth_input(mock_qd, mock_bt) -> None:
    """Bluetooth input remains a warning, not a startup blocker."""
    mock_transcriber = MagicMock()
    mock_transcriber.is_ready = True
    app = ScarecrowApp(transcriber=mock_transcriber)
    app.notify = MagicMock()

    assert capture._preflight_check(app) is True
    mock_bt.assert_called_once_with()
    app.notify.assert_called_once()
    assert "Bluetooth input: AirPods" in app.notify.call_args.args[0]


# ---------------------------------------------------------------------------
# Audit gap: _check_recorder_warnings surfaces recorder warnings
# ---------------------------------------------------------------------------


async def test_check_recorder_warnings_surfaces_warning() -> None:
    """_check_recorder_warnings must write recorder warnings to the overlay."""
    app = ScarecrowApp()
    async with app.run_test() as pilot:
        await pilot.pause()

        mock_rec = MagicMock()
        mock_rec._last_warning = "Audio input overflow"
        mock_rec._disk_write_failed = False
        app._runtime_capture.update_resources(mic=mock_rec)
        app._runtime_capture.update_resources(session=None)

        app._overlay_lines.clear()

        capture._check_recorder_warnings(app)
        await pilot.pause()

        text = " ".join(str(line) for line in app._overlay_lines)
        assert "Audio input overflow" in text
        assert mock_rec._last_warning is None  # consumed
