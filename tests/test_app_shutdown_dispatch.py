"""
Runtime-command dispatch/admission for TUI terminal callbacks (self-wait avoidance,
Textual-loop marshalling), the shutting-down status message, the deferred-quit non-
blocking pattern, shutdown summary metrics, and start_recording unwind on recorder-start
failure.
"""

from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from scarecrow import shutdown
from scarecrow.app import AppState, ScarecrowApp
from scarecrow.runtime_protocol import CommandName, RuntimeCommand
from tests.helpers import (
    _app,
    _mock_recorder,
    _mock_transcriber,
)


@pytest.mark.parametrize("command", [CommandName.STOP, CommandName.DISCARD])
def test_admitted_tui_terminal_callback_does_not_self_wait(command) -> None:
    """Coordinator-admitted TUI terminal callbacks finish without re-entry."""
    app = ScarecrowApp(sys_audio=False)
    teardown_calls: list[bool] = []

    def cleanup(_app, *, include_ui: bool = False, discard: bool = False) -> None:
        teardown_calls.append(discard)

    runtime = app._runtime_owner
    app._runtime_capture._operation_callbacks["start"] = lambda _payload: None
    assert runtime.dispatch(RuntimeCommand(CommandName.START)).ok

    with patch.object(shutdown, "_cleanup_after_exit_impl", cleanup):
        handle = runtime.dispatch_operation(
            RuntimeCommand(command),
            operation_id=f"test-tui-{command.value}",
            deadline=0.5,
        )
        outcome = handle.wait(0.5)

    assert outcome.ok
    assert teardown_calls == [command is CommandName.DISCARD]
    runtime.shutdown()


async def test_admitted_tui_callback_runs_on_textual_loop() -> None:
    """Lifecycle admission must marshal TUI effects back to Textual's loop."""
    app = ScarecrowApp(sys_audio=False)
    observed: dict[str, object] = {}

    def start(_payload: object) -> str:
        observed["thread"] = threading.get_ident()
        observed["loop"] = asyncio.get_running_loop()
        return "session"

    async with app.run_test() as pilot:
        await pilot.pause()
        app._runtime_capture._operation_callbacks["start"] = start
        app._runtime_capture._operation_callbacks["stop"] = lambda: None

        handle = app._runtime_owner.dispatch_operation(
            RuntimeCommand(CommandName.START),
            operation_id="test-tui-affinity-start",
            deadline=0.5,
        )
        outcome = await asyncio.to_thread(handle.wait, 0.5)
        assert outcome.ok
        assert observed["thread"] == app._thread_id
        assert observed["loop"] is app._loop

        stop = await asyncio.to_thread(
            app._runtime_owner.dispatch,
            RuntimeCommand(CommandName.STOP),
        )
        assert stop.ok
        app._runtime_owner.shutdown()


# ---------------------------------------------------------------------------
# 6. Shutdown messages appear in the live log
# ---------------------------------------------------------------------------


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_shutdown_writes_shutting_down_message(
    mock_session_cls, mock_recorder_cls
) -> None:
    """action_quit must set status to 'Shutting down' before the deferred exit fires."""
    mock_recorder_cls.return_value = _mock_recorder()
    mock_session = MagicMock()
    mock_session.session_dir = Path("/tmp/test-session")
    mock_session.audio_path = Path("/tmp/test-session/audio.wav")
    mock_session.transcript_path = Path("/tmp/test-session/transcript.jsonl")
    mock_session_cls.return_value = mock_session

    async with _app(with_transcriber=True).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause(delay=0.5)

        messages: list[str] = []
        original_set_status = app._set_status

        def track_status(text: str, **kwargs) -> None:
            messages.append(text)
            original_set_status(text, **kwargs)

        app._set_status = track_status  # type: ignore[method-assign]

        # Suppress the deferred quit so the app doesn't close under us
        with patch.object(app, "_deferred_quit"):
            app.action_quit()
            await pilot.pause(delay=0.1)

        assert any("Shutting down" in m for m in messages), (
            f"Expected 'Shutting down' in status messages; got: {messages}"
        )


# ---------------------------------------------------------------------------
# 10. Deferred quit pattern — action_quit uses timer, not direct exit
# ---------------------------------------------------------------------------


async def test_action_quit_does_not_call_exit_immediately() -> None:
    """action_quit must NOT call exit() synchronously; it defers via set_timer."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        exit_calls: list[bool] = []
        original_exit = app.exit

        def tracking_exit(*args, **kwargs):
            exit_calls.append(True)
            return original_exit(*args, **kwargs)

        app.exit = tracking_exit  # type: ignore[method-assign]

        # Call action_quit but don't wait long enough for the deferred timer
        app.action_quit()
        # exit should NOT have been called yet — it's deferred by 0.05s
        assert len(exit_calls) == 0, (
            "action_quit must defer exit via set_timer, not call it synchronously"
        )


async def test_deferred_quit_exits_without_blocking_on_cleanup() -> None:
    """_deferred_quit must call exit() immediately — cleanup runs post-TUI."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()

        stop_called: list[bool] = []
        exit_called: list[bool] = []

        original_exit = app.exit

        def track_stop():
            stop_called.append(True)

        def track_exit(*args, **kwargs):
            exit_called.append(True)
            return original_exit(*args, **kwargs)

        app._stop_recording = track_stop  # type: ignore[method-assign]
        app.exit = track_exit  # type: ignore[method-assign]

        app._deferred_quit()
        await pilot.pause()

        assert len(stop_called) == 0, "_deferred_quit must NOT call _stop_recording"
        assert len(exit_called) == 1, "_deferred_quit must call exit"


async def test_shutdown_summary_contains_metrics() -> None:
    """_shutdown_summary must contain duration and word count for terminal output."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._elapsed = 125  # 2:05
        app._word_count = 42
        await pilot.pause()

        with patch.object(app, "_deferred_quit"):
            app.action_quit()
            await pilot.pause()

        assert "00:02:05" in app._shutdown_summary
        assert "42" in app._shutdown_summary


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_start_recording_unwinds_recorder_when_recorder_start_fails(
    mock_session_cls, mock_recorder_cls
) -> None:
    """Startup failure in AudioRecorder.start() must unwind recorder and session."""
    mock_recorder = _mock_recorder()
    mock_recorder.start.side_effect = RuntimeError("mic unavailable")
    mock_session = MagicMock()
    mock_recorder_cls.return_value = mock_recorder
    mock_session_cls.return_value = mock_session

    app = ScarecrowApp(transcriber=_mock_transcriber())
    app._preflight_check = lambda: False  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        # Re-enable so the manual call works
        app._preflight_check = lambda: True  # type: ignore[method-assign]
        app._start_recording()
        await pilot.pause()

        mock_recorder.stop.assert_called_once()
        mock_session.finalize.assert_called_once()
        assert app._runtime_capture.resource_view.mic is None
        assert app._runtime_capture.resource_view.session is None
        assert app.state is AppState.IDLE
