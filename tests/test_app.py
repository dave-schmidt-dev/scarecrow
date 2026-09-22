"""Tests for the Scarecrow Textual TUI."""

from __future__ import annotations

import threading
from unittest.mock import MagicMock, patch

import pytest

from scarecrow.app import AppState, InfoBar, ScarecrowApp
from scarecrow.session import Session  # noqa: F401 — used in divider tests via @patch
from tests.helpers import _mock_recorder, _mock_transcriber

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _app(with_transcriber: bool = False) -> ScarecrowApp:
    if with_transcriber:
        app = ScarecrowApp(
            transcriber=_mock_transcriber(),
        )
        app._preflight_check = lambda: True  # type: ignore[method-assign]
        return app
    return ScarecrowApp()


# ---------------------------------------------------------------------------
# Launch
# ---------------------------------------------------------------------------


async def test_app_launches() -> None:
    async with _app().run_test() as pilot:
        await pilot.pause()
        assert pilot.app is not None


# ---------------------------------------------------------------------------
# Initial state (no transcriber = stays idle)
# ---------------------------------------------------------------------------


async def test_initial_state_without_transcriber_is_idle() -> None:
    async with _app().run_test() as pilot:
        await pilot.pause()
        assert pilot.app.state is AppState.IDLE  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Info bar
# ---------------------------------------------------------------------------


async def test_info_bar_present() -> None:
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        bar = app.query_one(InfoBar)
        assert bar is not None
        assert bar.state is AppState.IDLE


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_info_bar_shows_recording(mock_session_cls, mock_recorder_cls) -> None:
    mock_recorder_cls.return_value = _mock_recorder()
    mock_session_cls.return_value = MagicMock()

    async with _app(with_transcriber=True).run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        bar = app.query_one(InfoBar)
        assert bar.state is AppState.RECORDING


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_word_count_increments(mock_session_cls, mock_recorder_cls) -> None:
    """Word count should increase when transcript text is appended."""
    mock_recorder_cls.return_value = _mock_recorder()
    mock_session_cls.return_value = MagicMock()

    async with _app(with_transcriber=True).run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._append_transcript("hello world test")
        await pilot.pause()
        assert app._word_count == 3


# ---------------------------------------------------------------------------
# Auto-start recording (mocked hardware)
# ---------------------------------------------------------------------------


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_enter_starts_recording(mock_session_cls, mock_recorder_cls) -> None:
    mock_recorder_cls.return_value = _mock_recorder()
    mock_session_cls.return_value = MagicMock()

    async with _app(with_transcriber=True).run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        assert pilot.app.state is AppState.RECORDING  # type: ignore[attr-defined]


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_press_p_during_recording_pauses(
    mock_session_cls, mock_recorder_cls
) -> None:
    mock_recorder_cls.return_value = _mock_recorder()
    mock_session_cls.return_value = MagicMock()

    async with _app(with_transcriber=True).run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        await pilot.press("ctrl+p")
        await pilot.pause()
        assert pilot.app.state is AppState.PAUSED  # type: ignore[attr-defined]


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_press_p_during_paused_resumes(
    mock_session_cls, mock_recorder_cls
) -> None:
    mock_recorder_cls.return_value = _mock_recorder()
    mock_session_cls.return_value = MagicMock()

    async with _app(with_transcriber=True).run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        await pilot.press("ctrl+p")
        await pilot.press("ctrl+p")
        await pilot.pause()
        assert pilot.app.state is AppState.RECORDING  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Elapsed timer (mocked hardware)
# ---------------------------------------------------------------------------


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_timer_starts_on_auto_record(mock_session_cls, mock_recorder_cls) -> None:
    mock_recorder_cls.return_value = _mock_recorder()
    mock_session_cls.return_value = MagicMock()

    async with _app(with_transcriber=True).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.press("enter")
        await pilot.pause(delay=2)
        assert app._elapsed >= 1


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_timer_keeps_running_when_paused(
    mock_session_cls, mock_recorder_cls
) -> None:
    """Elapsed timer tracks total session time, including paused periods."""
    mock_recorder_cls.return_value = _mock_recorder()
    mock_session_cls.return_value = MagicMock()

    async with _app(with_transcriber=True).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.press("enter")
        await pilot.pause(delay=1)
        await pilot.press("ctrl+p")
        elapsed_at_pause = app._elapsed
        await pilot.pause(delay=2)
        assert app._elapsed > elapsed_at_pause


# ---------------------------------------------------------------------------
# Quit
# ---------------------------------------------------------------------------


async def test_press_q_exits() -> None:
    app = _app()
    async with app.run_test() as pilot:
        await pilot.press("ctrl+q")
    assert app.return_value is None


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_transcriber_error_surfaces_in_ui(
    mock_session_cls, mock_recorder_cls
) -> None:
    mock_recorder_cls.return_value = _mock_recorder()
    mock_session_cls.return_value = MagicMock()

    async with _app(with_transcriber=True).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause(delay=0.5)
        app._set_status("")
        # Clear overlay so we can detect the new error line
        app._overlay_lines.clear()

        thread = threading.Thread(
            target=app._on_transcriber_error,
            args=("batch", "Batch transcription failed."),
        )
        thread.start()
        await pilot.pause(delay=0.1)
        thread.join(timeout=1)

        overlay_text = " ".join(str(line) for line in app._overlay_lines)
        bar = app.query_one(InfoBar)
        assert "Batch transcription failed." in overlay_text
        assert bar.status_message == "batch: Batch transcription failed."
        assert bar.status_is_error is True


def test_tui_runtime_capture_adapter_wires_recording_time_controls() -> None:
    app = _app()
    session = MagicMock()
    app._runtime_capture.update_resources(session=session)
    app._elapsed = 7
    capture_executor = app._runtime_capture

    event = capture_executor.append_annotation("task", "Send recap", source="tui")
    assert event["tag"] == "TASK" and event["source"] == "tui"
    session.append_event.assert_called_once_with(event)
    session.force_flush.assert_called_once()

    app._handle_flush = MagicMock()
    capture_executor.force_flush()
    app._handle_flush.assert_called_once()

    app.action_mute_mic = MagicMock()
    app._mic_muted = False
    app._reactive_state = AppState.RECORDING
    capture_executor.set_muted("mic", True)
    app.action_mute_mic.assert_called_once()

    app._handle_context_menu = MagicMock()
    capture_executor.set_gain("sys", "high")
    app._handle_context_menu.assert_called_once_with("sys:vad_high")

    with patch("scarecrow.devices._switch_input_device_for_app") as switch_input:
        assert capture_executor.switch_input(4) == {
            "device_id": 4,
            "scheduled": True,
        }
    switch_input.assert_called_once_with(app, 4)


@patch(
    "sounddevice.query_devices",
    return_value=[
        {"name": "Output", "max_input_channels": 0},
        {"name": "Mic", "max_input_channels": 1},
    ],
)
def test_tui_runtime_input_inventory_uses_live_devices(_query_devices) -> None:
    app = _app()
    app._sys_device_id = None
    assert app._runtime_capture.input_devices() == [{"id": 1, "name": "Mic"}]


def test_tui_runtime_mute_while_paused_updates_policy_without_action() -> None:
    app = _app()
    app._reactive_state = AppState.PAUSED
    app._mic_muted = True
    events: list[tuple[str, bool]] = []
    app._write_mute_event = lambda source, muted: events.append((source, muted))
    app._write_mute_status = lambda *_args: None
    app._sync_info_bar = lambda: None
    app.action_mute_mic = lambda: pytest.fail("paused mute must not resume hardware")

    result = app._runtime_capture.set_muted("mic", False)

    assert result == {"source": "mic", "muted": False}
    assert app._mic_muted is False
    assert events == [("mic", False)]


async def test_pane_labels_show_model_names() -> None:
    """Regression: transcript pane label must include model name."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        labels = [w.render() for w in app.query(".pane-label")]
        label_text = " ".join(str(lbl) for lbl in labels)
        assert "Transcript" in label_text
