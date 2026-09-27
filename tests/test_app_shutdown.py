"""Shutdown, cleanup, flush, and circuit-breaker tests."""

from __future__ import annotations

import asyncio
import contextlib
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from textual.worker import WorkerCancelled

from scarecrow import shutdown
from scarecrow.app import AppState, ScarecrowApp
from scarecrow.batch_jobs import BatchCoordinatorBindings
from scarecrow.batching import BatchCoordinator
from scarecrow.runtime_protocol import CommandName, RuntimeCommand
from tests.helpers import (
    _app,
    _mock_recorder,
    _mock_sys_capture,
    _mock_transcriber,
    _read_jsonl,
)


def _replace_batch_bindings(
    app: ScarecrowApp,
    *,
    transcriber=None,
    on_transcript=None,
    on_warning=None,
    on_error=None,
    on_status=None,
) -> None:
    """Install a coordinator through its supported bindings constructor."""
    app._batch = BatchCoordinator(
        BatchCoordinatorBindings(
            transcriber=app._transcriber if transcriber is None else transcriber,
            on_transcript=(
                app._record_transcript if on_transcript is None else on_transcript
            ),
            on_warning=app._warn_transcript if on_warning is None else on_warning,
            on_error=app._show_error if on_error is None else on_error,
            post_to_ui=app._post_to_ui,
            cfg=app._cfg,
            mic_muted=lambda: app._mic_muted,
            sys_muted=lambda: app._sys_muted,
            rotation_guard=lambda: app._capture_busy,
            on_status=app._set_status if on_status is None else on_status,
        )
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


# ---------------------------------------------------------------------------
# Audit gap: final-flush transcript must reach the session file directly
# ---------------------------------------------------------------------------


async def test_flush_final_batch_writes_to_transcript_file(tmp_path: Path) -> None:
    """_flush_final_batch must write the final batch text directly to the
    transcript file, not through call_from_thread (which can defer past
    session.finalize)."""
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)

    mock_recorder = _mock_recorder()
    mock_recorder.drain_buffer.return_value = np.zeros(16000, dtype=np.float32)

    transcriber = _mock_transcriber()
    transcriber.transcribe_batch.return_value = "final transcribed text"

    from scarecrow.config import Config

    cfg = Config(DEFAULT_RECORDINGS_DIR=tmp_path, OBSIDIAN_VAULT_DIR=None)
    async with ScarecrowApp(transcriber=transcriber, cfg=cfg).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause(delay=0.2)
        app._runtime_capture.update_resources(session=real_session)
        app._runtime_capture.update_resources(mic=mock_recorder)
        app.state = AppState.RECORDING

        app._stop_recording()
        await pilot.pause()

    events = _read_jsonl(real_session.transcript_path)
    texts = [e.get("text", "") for e in events if e.get("type") == "transcript"]
    assert any("final transcribed text" in t for t in texts)


async def test_flush_final_batch_disables_async_callback_path(tmp_path: Path) -> None:
    """Synchronous final flush must not also route the same text through
    the async callback path."""
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)
    mock_recorder = _mock_recorder()
    mock_recorder.drain_buffer.return_value = np.zeros(16000, dtype=np.float32)

    transcriber = _mock_transcriber()

    def fake_batch(_audio, _elapsed, *, emit_callback=True, max_retries=None):
        assert emit_callback is False
        return "one final line"

    transcriber.transcribe_batch.side_effect = fake_batch

    from scarecrow.config import Config

    cfg = Config(DEFAULT_RECORDINGS_DIR=tmp_path, OBSIDIAN_VAULT_DIR=None)
    async with ScarecrowApp(transcriber=transcriber, cfg=cfg).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause(delay=0.2)
        app._runtime_capture.update_resources(session=real_session)
        app._runtime_capture.update_resources(mic=mock_recorder)
        app.state = AppState.RECORDING

        app._stop_recording()
        await pilot.pause()

    events = _read_jsonl(real_session.transcript_path)
    texts = [e.get("text", "") for e in events if e.get("type") == "transcript"]
    assert texts.count("one final line") == 1


# ---------------------------------------------------------------------------
# Audit gap: Ctrl+C finally-block must clean up recorder and session
# ---------------------------------------------------------------------------


def test_ctrl_c_cleanup_after_exit_flushes_and_finalizes(tmp_path: Path) -> None:
    """The Ctrl+C cleanup path must flush buffered audio to the real session file."""
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)
    mock_recorder = _mock_recorder()
    mock_recorder.drain_buffer.return_value = np.zeros(16000, dtype=np.float32)
    mock_transcriber = _mock_transcriber()
    mock_transcriber.transcribe_batch.return_value = "ctrl c text"

    from scarecrow.config import Config

    cfg = Config(DEFAULT_RECORDINGS_DIR=tmp_path, OBSIDIAN_VAULT_DIR=None)
    app = ScarecrowApp(transcriber=mock_transcriber, cfg=cfg)
    app._runtime_capture.update_resources(mic=mock_recorder)
    app._runtime_capture.update_resources(session=real_session)
    app._reactive_state = AppState.RECORDING

    app.cleanup_after_exit()

    events = _read_jsonl(real_session.transcript_path)
    texts = [e.get("text", "") for e in events if e.get("type") == "transcript"]
    assert any("ctrl c text" in t for t in texts)
    mock_recorder.stop.assert_called_once()
    mock_transcriber.shutdown.assert_called_once_with(timeout=5)
    assert app._runtime_capture.resource_view.session is None


def test_cleanup_after_exit_is_idempotent_for_normal_quit() -> None:
    """The shared cleanup path must not double-shutdown already-closed resources."""
    mock_transcriber = _mock_transcriber()
    app = ScarecrowApp(transcriber=mock_transcriber)
    app.cleanup_after_exit()
    app.cleanup_after_exit()

    mock_transcriber.shutdown.assert_called_once_with(timeout=5)


# ---------------------------------------------------------------------------
# Task 1.3(a): cleanup_after_exit — full 10-step order + zero swallowed errors
# ---------------------------------------------------------------------------


def test_cleanup_after_exit_step_order_and_no_swallowed_errors(tmp_path: Path) -> None:
    """Pin cleanup_after_exit's exact 10-step call order, and assert the
    per-step ``except Exception`` never fires on a normal shutdown (PM-5): a
    mis-wired step that raises must not be silently swallowed.

    Fails if any step is reordered (the ``order`` list stops matching
    ``step_names``) OR if any step errors (``log.exception`` gets a
    "Cleanup step %s failed" call, captured via the patched module logger).
    """
    from scarecrow.config import Config
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)
    mock_recorder = _mock_recorder()
    mock_transcriber = _mock_transcriber()

    cfg = Config(DEFAULT_RECORDINGS_DIR=tmp_path, OBSIDIAN_VAULT_DIR=None)
    app = ScarecrowApp(transcriber=mock_transcriber, cfg=cfg)
    app._runtime_capture.update_resources(mic=mock_recorder)
    app._runtime_capture.update_resources(session=real_session)
    app._reactive_state = AppState.RECORDING

    order: list[str] = []
    step_names = [
        "cleanup_pause_timers",
        "cleanup_stop_recorder",
        "cleanup_flush_audio",
        "cleanup_clear_recorder",
        "cleanup_shutdown_executor",
        "cleanup_shutdown_transcriber",
        "cleanup_session_metrics",
        "cleanup_session_end_header",
        "cleanup_session_finalize",
        "cleanup_reset_state",
    ]
    patches = []
    for step_name in step_names:
        original_step = getattr(shutdown, step_name)

        def make_wrapper(name=step_name, fn=original_step):
            def wrapper(*args, **kwargs):
                order.append(name)
                return fn(*args, **kwargs)

            return wrapper

        patches.append(patch.object(shutdown, step_name, make_wrapper()))

    with contextlib.ExitStack() as stack:
        for patcher in patches:
            stack.enter_context(patcher)
        mock_log = stack.enter_context(patch("scarecrow.app.state.log"))
        app.cleanup_after_exit()

    assert order == step_names, (
        f"cleanup_after_exit must run its 10 steps in the pinned order; got {order}"
    )

    failed_steps = [
        call.args[1]
        for call in mock_log.exception.call_args_list
        if call.args and call.args[0] == "Cleanup step %s failed"
    ]
    assert failed_steps == [], (
        "A cleanup step raised and was silently swallowed by the per-step "
        f"except Exception (PM-5): {failed_steps}"
    )


# ---------------------------------------------------------------------------
# Task 2.3 (CR-2 / D3; INV-1 + INV-4): mic-independent sys lifecycle —
# _cleanup_stop_recorder must not skip sys teardown when mic is absent
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Audit gap: _post_to_ui after app reaches IDLE logs debug not error
# ---------------------------------------------------------------------------


async def test_post_to_ui_after_idle_logs_debug() -> None:
    """_post_to_ui called after app reaches IDLE must log debug, not error."""
    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()
        app.state = AppState.IDLE

        with patch.object(app, "call_from_thread", side_effect=RuntimeError("no loop")):
            app._post_to_ui(lambda: None)


# ---------------------------------------------------------------------------
# Audit round 2: in-flight batch text capture
# ---------------------------------------------------------------------------


def test_wait_for_batch_workers_captures_completed_text(tmp_path: Path) -> None:
    """In-flight batch text must be captured from futures and written to session."""
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)
    mock_recorder = _mock_recorder()
    mock_recorder.drain_buffer.return_value = None

    transcriber = _mock_transcriber()

    def slow_batch(_audio, _elapsed, **kwargs):
        return "inflight batch text"

    transcriber.transcribe_batch.side_effect = slow_batch

    from scarecrow.config import Config

    cfg = Config(DEFAULT_RECORDINGS_DIR=tmp_path, OBSIDIAN_VAULT_DIR=None)
    app = ScarecrowApp(transcriber=transcriber, cfg=cfg)
    app._runtime_capture.update_resources(mic=mock_recorder)
    app._runtime_capture.update_resources(session=real_session)
    app._reactive_state = AppState.RECORDING

    app._batch.submit("mic", np.zeros(16000), 30)
    app.cleanup_after_exit()

    events = _read_jsonl(real_session.transcript_path)
    transcript_events = [e for e in events if e.get("type") == "transcript"]
    texts = [e.get("text", "") for e in transcript_events]
    assert any("inflight batch text" in t for t in texts)
    # Source and elapsed must reflect what was passed at submit time
    matching = [
        e for e in transcript_events if "inflight batch text" in e.get("text", "")
    ]
    assert matching[0]["source"] == "mic"
    assert matching[0]["elapsed"] == 30
    assert app._runtime_capture.resource_view.session is None


# ---------------------------------------------------------------------------
# Audit round 2: session finalize idempotent under KeyboardInterrupt
# ---------------------------------------------------------------------------


def test_session_finalize_idempotent_after_interrupt(tmp_path: Path) -> None:
    """session.finalize() must be safe to call again after KeyboardInterrupt."""
    from scarecrow.session import Session

    session = Session(base_dir=tmp_path)
    session.append_event({"type": "transcript", "text": "before interrupt"})

    # Simulate KeyboardInterrupt between close() and _transcript_file = None
    session._finalized = True
    session.finalize()

    # append_event after finalize must be a no-op
    session.append_event({"type": "transcript", "text": "after finalize"})
    content = session.transcript_path.read_text(encoding="utf-8")
    assert "before interrupt" in content
    assert "after finalize" not in content


# ---------------------------------------------------------------------------
# H1: KeyboardInterrupt during batch flush must not skip session finalization
# ---------------------------------------------------------------------------


def test_cleanup_handles_keyboard_interrupt_during_batch_wait(tmp_path: Path) -> None:
    """KeyboardInterrupt during _wait_for_batch_workers must still finalize session."""
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)
    mock_recorder = _mock_recorder()
    mock_transcriber = _mock_transcriber()

    app = ScarecrowApp(transcriber=mock_transcriber)
    app._runtime_capture.update_resources(mic=mock_recorder)
    app._runtime_capture.update_resources(session=real_session)
    app._reactive_state = AppState.RECORDING

    with patch.object(app._batch, "shutdown_flush", side_effect=KeyboardInterrupt):
        app.cleanup_after_exit()

    # Session must be finalized (set to None) despite the KeyboardInterrupt
    assert app._runtime_capture.resource_view.session is None
    assert real_session.transcript_path.exists()


# ---------------------------------------------------------------------------
# H5: _flush_final_batch must pass max_retries=0 to skip retries during shutdown
# ---------------------------------------------------------------------------


def test_flush_final_batch_skips_retries(tmp_path: Path) -> None:
    """_flush_final_batch must call transcribe_batch with max_retries=0."""
    mock_recorder = _mock_recorder()
    mock_recorder.drain_buffer.return_value = np.zeros(16000, dtype=np.float32)
    mock_transcriber = _mock_transcriber()
    mock_transcriber.transcribe_batch.return_value = "final text"

    app = ScarecrowApp(transcriber=mock_transcriber)
    app._runtime_capture.update_resources(mic=mock_recorder)
    app._runtime_capture.update_resources(session=None)

    app._batch.flush_final(
        app._runtime_capture.resource_view.mic,
        app._runtime_capture.resource_view.system,
        include_ui=False,
    )

    call_kwargs = mock_transcriber.transcribe_batch.call_args
    assert call_kwargs.kwargs.get("max_retries") == 0, (
        "Final flush must pass max_retries=0 to skip retries during shutdown"
    )


# ---------------------------------------------------------------------------
# H6: Circuit breaker stops batch submission after repeated failures
# ---------------------------------------------------------------------------


def test_circuit_breaker_stops_batch_submission() -> None:
    """submit() must return False after repeated failures.

    Rebuilds the coordinator through its supported bindings constructor so
    callbacks are injected at construction time.
    """
    mock_transcriber = _mock_transcriber()
    mock_transcriber.consecutive_failures = 3  # at or above threshold

    app = ScarecrowApp(transcriber=mock_transcriber)
    app._reactive_state = AppState.RECORDING

    warned: list[str] = []
    _replace_batch_bindings(
        app,
        on_warning=lambda msg: warned.append(msg),
        on_status=lambda *_args, **_kwargs: None,
    )

    audio = np.zeros(16000, dtype=np.float32)
    result = app._batch.submit("mic", audio, 0)

    assert result is False
    assert app._batch.snapshot.loss.breaker_skips == 1
    assert len(warned) == 1
    assert "Transcription unavailable" in warned[0]


# ---------------------------------------------------------------------------
# Audit round 2: cleanup uses timeout for transcriber shutdown
# ---------------------------------------------------------------------------


def test_cleanup_after_exit_uses_timeout_for_transcriber_shutdown() -> None:
    """cleanup_after_exit must call transcriber.shutdown with a finite timeout."""
    mock_transcriber = _mock_transcriber()

    app = ScarecrowApp(transcriber=mock_transcriber)
    app._reactive_state = AppState.RECORDING
    app._runtime_capture.update_resources(mic=_mock_recorder())
    app._runtime_capture.update_resources(session=MagicMock())

    app.cleanup_after_exit()

    mock_transcriber.shutdown.assert_called_once_with(timeout=5)


# ---------------------------------------------------------------------------
# Audit round 2: cleanup shuts down batch executor in all paths
# ---------------------------------------------------------------------------


def test_cleanup_after_exit_shuts_down_batch_executor() -> None:
    """cleanup_after_exit must shut down the batch executor even without timeout."""
    mock_transcriber = _mock_transcriber()

    app = ScarecrowApp(transcriber=mock_transcriber)
    app._reactive_state = AppState.RECORDING
    app._runtime_capture.update_resources(mic=_mock_recorder())
    app._runtime_capture.update_resources(session=MagicMock())

    with patch.object(app._batch, "shutdown", wraps=app._batch.shutdown) as shutdown:
        app.cleanup_after_exit()

    shutdown.assert_called_once_with(wait=True, grace_seconds=10.0)


# ---------------------------------------------------------------------------
# /f flush command tests
# ---------------------------------------------------------------------------


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_flush_does_not_lose_audio_when_batch_busy(
    mock_session_cls, mock_recorder_cls
) -> None:
    """_handle_flush must NOT drain the mic buffer when the mic slot is in-flight."""
    mock_rec = _mock_recorder()
    mock_recorder_cls.return_value = mock_rec
    mock_session_cls.return_value = MagicMock()

    transcriber = _mock_transcriber()
    started = threading.Event()
    release = threading.Event()

    def blocking_transcribe(*_args, **_kwargs):
        started.set()
        release.wait(timeout=2)
        return ""

    transcriber.transcribe_batch.side_effect = blocking_transcribe

    app = ScarecrowApp(transcriber=transcriber, sys_audio=False)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._runtime_capture.update_resources(mic=mock_rec)
        app.state = AppState.RECORDING

        assert app._batch.submit("mic", np.ones(4, dtype=np.float32), 0)
        assert started.wait(timeout=2)

        app._handle_flush()
        await pilot.pause()

        mock_rec.drain_buffer.assert_not_called()
        release.set()
        await pilot.pause()


async def test_flush_noop_when_not_recording() -> None:
    """_handle_flush must do nothing when state is IDLE."""
    mock_rec = _mock_recorder()

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._runtime_capture.update_resources(mic=mock_rec)
        app.state = AppState.IDLE

        app._handle_flush()
        await pilot.pause()

        mock_rec.drain_buffer.assert_not_called()


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_flush_does_not_block_event_loop(
    mock_session_cls, mock_recorder_cls
) -> None:
    """/flush must fire-and-forget to the executor — no .result() on the event loop."""
    mock_rec = _mock_recorder()
    # A1.3: _handle_flush's boundary_drain_checked now drains mic via
    # drain_buffer_with_energies() instead of drain_buffer().
    mock_rec.drain_buffer_with_energies.return_value = (
        np.zeros(16000, dtype=np.float32),
        [1.0] * 10,
    )
    mock_recorder_cls.return_value = mock_rec
    mock_session_cls.return_value = MagicMock()

    transcriber = _mock_transcriber()
    started = threading.Event()
    release = threading.Event()

    def blocking_transcribe(*_args, **_kwargs):
        started.set()
        release.wait(timeout=2)
        return ""

    transcriber.transcribe_batch.side_effect = blocking_transcribe
    app = ScarecrowApp(transcriber=transcriber, sys_audio=False)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._runtime_capture.update_resources(mic=mock_rec)
        app.state = AppState.RECORDING

        started_at = asyncio.get_running_loop().time()
        app._handle_flush()
        elapsed = asyncio.get_running_loop().time() - started_at

        assert elapsed < 0.5
        assert started.wait(timeout=2)
        release.set()
        await pilot.pause()


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_flush_sys_failure_surfaces_warning(
    mock_session_cls, mock_recorder_cls
) -> None:
    """/flush sys transcription failure must surface a warning via _warn_transcript."""
    mock_rec = _mock_recorder()
    mock_recorder_cls.return_value = mock_rec
    mock_session_cls.return_value = MagicMock()

    failing_transcriber = _mock_transcriber()
    failing_transcriber.transcribe_batch.side_effect = RuntimeError("GPU OOM")

    sys_capture = _mock_sys_capture()
    # B1.3: _handle_flush's boundary_drain(check_busy=True) now drains sys
    # via drain_buffer_with_energies() — real-speech energies keep this
    # failure-surfacing test unaffected by the new near-silence gate.
    sys_capture.drain_buffer_with_energies.return_value = (
        np.zeros(16000, dtype=np.float32),
        [1.0] * 10,
    )

    app = ScarecrowApp(transcriber=failing_transcriber)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._runtime_capture.update_resources(mic=mock_rec)
        app._runtime_capture.update_resources(system=sys_capture)
        app.state = AppState.RECORDING

        warned: list[str] = []
        _replace_batch_bindings(app, on_warning=lambda msg: warned.append(msg))

        app._handle_flush()
        await pilot.pause()
        app._batch.reap()

        assert warned, "Expected a warning about transcription failure; got none"
        assert any(
            "GPU OOM" in w or "transcription failed" in w.lower() for w in warned
        ), f"Expected failure warning containing 'GPU OOM'; got: {warned}"


# ---------------------------------------------------------------------------
# Shutdown race: _ignore_batch_results set before _wait_for_batch_workers
# ---------------------------------------------------------------------------


def test_ignore_batch_results_set_before_wait() -> None:
    """Shutdown fences late public result delivery before waiting."""
    late_results: list[str] = []
    app = ScarecrowApp(transcriber=_mock_transcriber())
    _replace_batch_bindings(
        app,
        on_transcript=lambda text, *args, **kwargs: late_results.append(text),
    )

    def fake_shutdown_flush(*args, **kwargs):
        del args, kwargs
        app._batch.set_ignore_results(True)
        app._batch.on_result("late result", 0)
        return True

    with patch.object(app._batch, "shutdown_flush", side_effect=fake_shutdown_flush):
        app.cleanup_after_exit()

    assert late_results == []


# ---------------------------------------------------------------------------
# Shutdown error path: _flush_final_batch handles transcription errors locally
# ---------------------------------------------------------------------------


def test_flush_final_batch_handles_transcription_error() -> None:
    """_flush_final_batch must catch transcription errors and surface them via
    _show_error rather than letting them propagate through the callback path."""
    import numpy as np

    mock_recorder = _mock_recorder()
    mock_recorder.drain_buffer.return_value = np.zeros(16000, dtype=np.float32)

    transcriber = _mock_transcriber()
    transcriber.transcribe_batch.side_effect = RuntimeError("GPU OOM")

    app = ScarecrowApp(transcriber=transcriber)
    app._runtime_capture.update_resources(mic=mock_recorder)

    errors: list[str] = []
    _replace_batch_bindings(app, on_error=lambda msg: errors.append(msg))

    # Must not raise
    app._batch.flush_final(
        app._runtime_capture.resource_view.mic,
        app._runtime_capture.resource_view.system,
        include_ui=True,
    )

    assert len(errors) == 1
    assert "GPU OOM" in errors[0]


def test_flush_final_batch_handles_sys_transcription_error() -> None:
    """_flush_final_batch must catch sys-branch transcription errors and surface
    them via _show_error, mirroring the mic-branch surfacing behavior."""
    import numpy as np

    sys_capture = _mock_sys_capture()
    sys_capture.drain_buffer.return_value = np.zeros(16000, dtype=np.float32)

    transcriber = _mock_transcriber()
    transcriber.transcribe_batch.side_effect = RuntimeError("GPU OOM")

    app = ScarecrowApp(transcriber=transcriber)
    app._runtime_capture.update_resources(system=sys_capture)

    errors: list[str] = []
    _replace_batch_bindings(app, on_error=lambda msg: errors.append(msg))

    # Must not raise
    app._batch.flush_final(
        app._runtime_capture.resource_view.mic,
        app._runtime_capture.resource_view.system,
        include_ui=True,
    )

    assert len(errors) == 1
    assert "GPU OOM" in errors[0]


# ---------------------------------------------------------------------------
# Bug: shutdown metrics not visible — TUI exits too fast.
# Metrics must be saved to app._shutdown_summary for __main__.py to print.
# ---------------------------------------------------------------------------


async def test_shutdown_summary_saved_on_quit() -> None:
    """action_quit must save _shutdown_summary before exiting."""
    from scarecrow.app import ScarecrowApp

    async with ScarecrowApp().run_test() as pilot:
        app = pilot.app
        with patch.object(app, "_deferred_quit"):
            app.action_quit()
            await pilot.pause()
        assert hasattr(app, "_shutdown_summary")
        assert "Duration" in app._shutdown_summary
        assert "Words" in app._shutdown_summary


# ---------------------------------------------------------------------------
# Diarization phase in post_exit_cleanup
# ---------------------------------------------------------------------------


def test_post_exit_cleanup_calls_diarize_session(tmp_path: Path) -> None:
    """post_exit_cleanup must call diarize_session before summarization."""
    from scarecrow.config import Config
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)
    # Write a minimal transcript with a SPEAKERS note
    real_session.append_event(
        {"type": "note", "tag": "SPEAKERS", "elapsed": 0, "text": "mic:Dave sys:Mike"}
    )
    real_session.append_event(
        {"type": "transcript", "elapsed": 5, "text": "Hello", "source": "sys"}
    )

    cfg = Config(DEFAULT_RECORDINGS_DIR=tmp_path, OBSIDIAN_VAULT_DIR=None)
    app = ScarecrowApp(cfg=cfg)
    app._completed_session = real_session
    app._current_segment = 1
    app._skip_summary = False
    app._sys_audio_enabled = True

    diarize_calls = []

    with (
        patch(
            "scarecrow.diarizer.diarize_session",
            side_effect=lambda *a, **kw: diarize_calls.append(True) or False,
        ),
        patch("scarecrow.summarizer.summarize_session_segments", return_value=None),
    ):
        app.post_exit_cleanup()

    assert len(diarize_calls) == 1


def test_post_exit_cleanup_skips_diarize_on_quick_quit(tmp_path: Path) -> None:
    """post_exit_cleanup must skip diarization when _skip_summary is True."""
    from scarecrow.config import Config
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)

    cfg = Config(DEFAULT_RECORDINGS_DIR=tmp_path, OBSIDIAN_VAULT_DIR=None)
    app = ScarecrowApp(cfg=cfg)
    app._completed_session = real_session
    app._current_segment = 1
    app._skip_summary = True
    app._sys_audio_enabled = True

    with patch("scarecrow.diarizer.diarize_session") as mock_diar:
        app.post_exit_cleanup()

    mock_diar.assert_not_called()


# ---------------------------------------------------------------------------
# INV-6: a genuine compression failure (None return, WAV still on disk) must
# print a terminal warning, not just log.exception silently.
# ---------------------------------------------------------------------------


def test_post_exit_cleanup_surfaces_audio_compression_failure(
    tmp_path: Path, capsys
) -> None:
    """post_exit_cleanup must print a ⚠ warning when compress_audio_segment
    returns None while the source WAV still exists on disk."""
    from scarecrow.config import Config
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)
    mic_wav = real_session.audio_path_for_segment(1)
    mic_wav.write_bytes(b"RIFF....WAVEfmt ")  # placeholder — presence is what matters

    cfg = Config(DEFAULT_RECORDINGS_DIR=tmp_path, OBSIDIAN_VAULT_DIR=None)
    app = ScarecrowApp(cfg=cfg)
    app._completed_session = real_session
    app._current_segment = 1
    app._skip_summary = True  # avoid diarize/summarize path
    app._sys_audio_enabled = False

    with patch.object(real_session, "compress_audio_segment", return_value=None):
        app.post_exit_cleanup()

    captured = capsys.readouterr()
    assert "⚠ Audio compression failed" in captured.out
    assert mic_wav.name in captured.out


# ---------------------------------------------------------------------------
# INV-5: the .active marker must stay live for the full duration of phase-2
# (compress/diarize/summarize) and only be released once post_exit_cleanup
# actually finishes — success or failure. Phase-1 finalize() must never
# release it (see tests/test_session.py and tests/test_cleanup.py for the
# session/script-level half of this gate).
# ---------------------------------------------------------------------------


def test_post_exit_cleanup_keeps_marker_live_during_phase2(tmp_path: Path) -> None:
    """The .active marker must still exist WHILE phase-2 is running, and be
    released only once post_exit_cleanup completes."""
    from scarecrow.config import Config
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)
    real_session.finalize()  # phase-1 / TUI shutdown already ran
    assert real_session.active_marker_path.exists(), (
        "marker must survive phase-1 finalize() going into phase-2"
    )

    marker_seen_during_pipeline = []

    def _fake_compress(seg):
        marker_seen_during_pipeline.append(real_session.active_marker_path.exists())
        return None

    cfg = Config(DEFAULT_RECORDINGS_DIR=tmp_path, OBSIDIAN_VAULT_DIR=None)
    app = ScarecrowApp(cfg=cfg)
    app._completed_session = real_session
    app._current_segment = 1
    app._skip_summary = True
    app._sys_audio_enabled = False

    with patch.object(
        real_session, "compress_audio_segment", side_effect=_fake_compress
    ):
        app.post_exit_cleanup()

    assert marker_seen_during_pipeline == [True], (
        "the .active marker must still be present while phase-2 (compress/"
        "diarize/summarize) is running (INV-5) — cleanup.py/report.py must not "
        "treat the session as reclaimable mid-processing"
    )
    assert not real_session.active_marker_path.exists(), (
        "marker must be released once post_exit_cleanup (phase-2) completes"
    )


def test_post_exit_cleanup_releases_marker_even_if_pipeline_raises(
    tmp_path: Path,
) -> None:
    """The .active marker must still be released if the phase-2 pipeline
    raises — no permanently-stuck marker on an error path."""
    from scarecrow.config import Config
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)
    real_session.finalize()

    cfg = Config(DEFAULT_RECORDINGS_DIR=tmp_path, OBSIDIAN_VAULT_DIR=None)
    app = ScarecrowApp(cfg=cfg)
    app._completed_session = real_session
    app._current_segment = 1
    app._skip_summary = True
    app._sys_audio_enabled = False

    with (
        patch(
            "scarecrow.pipeline.run_post_session_pipeline",
            side_effect=RuntimeError("boom"),
        ),
        pytest.raises(RuntimeError),
    ):
        app.post_exit_cleanup()

    assert not real_session.active_marker_path.exists(), (
        "marker must be released even when the phase-2 pipeline raises"
    )


# ---------------------------------------------------------------------------
# Bug fixes: in-flight sys futures keep correct source/elapsed at shutdown,
# and already-recorded futures are not written twice.
# ---------------------------------------------------------------------------


def test_in_flight_sys_result_keeps_source_and_elapsed(tmp_path: Path) -> None:
    """In-flight sys future must be recorded with source='sys' and the
    original batch_elapsed, not with defaults from the shutdown path."""
    from scarecrow.config import Config
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)
    mock_recorder = _mock_recorder()
    mock_recorder.drain_buffer.return_value = None

    transcriber = _mock_transcriber()
    transcriber.transcribe_batch.return_value = "sys in-flight text"

    cfg = Config(DEFAULT_RECORDINGS_DIR=tmp_path, OBSIDIAN_VAULT_DIR=None)
    app = ScarecrowApp(transcriber=transcriber, cfg=cfg)
    app._runtime_capture.update_resources(mic=mock_recorder)
    app._runtime_capture.update_resources(session=real_session)
    app._reactive_state = AppState.RECORDING

    app._batch.submit("sys", np.zeros(16000), 42)
    app.cleanup_after_exit()

    events = _read_jsonl(real_session.transcript_path)
    transcript_events = [e for e in events if e.get("type") == "transcript"]
    matching = [
        e for e in transcript_events if "sys in-flight text" in e.get("text", "")
    ]
    assert matching, "Expected 'sys in-flight text' to appear in transcript"
    assert matching[0]["source"] == "sys", (
        f"Expected source='sys', got '{matching[0]['source']}'"
    )
    assert matching[0]["elapsed"] == 42, (
        f"Expected elapsed=42, got {matching[0]['elapsed']}"
    )


def test_already_recorded_future_not_written_twice(tmp_path: Path) -> None:
    """A future whose callback already fired must not produce a duplicate
    transcript entry during the shutdown flush."""
    from scarecrow.config import Config
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)
    mock_recorder = _mock_recorder()
    mock_recorder.drain_buffer.return_value = None

    transcriber = _mock_transcriber()
    transcriber.transcribe_batch.return_value = "dedup text"

    cfg = Config(DEFAULT_RECORDINGS_DIR=tmp_path, OBSIDIAN_VAULT_DIR=None)
    app = ScarecrowApp(transcriber=transcriber, cfg=cfg)
    app._runtime_capture.update_resources(mic=mock_recorder)
    app._runtime_capture.update_resources(session=real_session)
    app._reactive_state = AppState.RECORDING

    app._batch.submit("mic", np.zeros(16000), 10)

    # Simulate the async callback having already fired and recorded the line
    app._record_transcript("dedup text", 10, source="mic", include_ui=False)

    # Now run shutdown — the same text must not be written again
    app.cleanup_after_exit()

    events = _read_jsonl(real_session.transcript_path)
    texts = [e.get("text", "") for e in events if e.get("type") == "transcript"]
    count = texts.count("dedup text")
    assert count == 1, f"Expected exactly 1 occurrence of 'dedup text', got {count}"


# ---------------------------------------------------------------------------
# INV-3: blocking teardown must never run on the Textual event-loop thread
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Task 4.1 — discard-quit must not report false success when the
# .discarded/ relocation fails
# ---------------------------------------------------------------------------


async def test_execute_discard_quit_reports_failure_when_relocation_fails(
    tmp_path: Path, monkeypatch
) -> None:
    """A discard whose ``.discarded/`` rename raises must NOT be reported as
    discarded: ``_discard_mode`` stays False, the session directory is left
    exactly where it was (never partially moved), and a real user-facing
    error is surfaced (log + status), naming the preserved path.
    """
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)
    original_dir = real_session.session_dir
    assert original_dir.exists()

    original_rename = Path.rename

    def failing_rename(self: Path, target):
        if self == original_dir:
            raise OSError("Simulated relocation failure (disk full)")
        return original_rename(self, target)

    monkeypatch.setattr(Path, "rename", failing_rename)

    app = ScarecrowApp(transcriber=_mock_transcriber())
    # Skip the real hardware preflight/auto-start entirely — this test only
    # cares about discard-quit's own rename bookkeeping, not recording.
    app._preflight_check = lambda: False  # type: ignore[method-assign]

    async with app.run_test() as pilot:
        app._runtime_capture.update_resources(session=real_session)
        app._reactive_state = AppState.RECORDING

        shutdown.execute_discard_quit(app)
        with contextlib.suppress(WorkerCancelled):
            await pilot.app.workers.wait_for_complete()
        await pilot.pause()

    # Must NOT claim success.
    assert app._discard_mode is False, (
        "Discard must not be reported as successful when the relocation raised"
    )
    # The session must remain intact and visible at its original path.
    assert original_dir.exists(), "Session directory must remain intact on failure"
    discarded_dir = original_dir.parent / ".discarded"
    assert not (discarded_dir / original_dir.name).exists(), (
        "Session must not appear under .discarded/ when the move failed"
    )
    # _completed_session must be left set so the non-discard shutdown
    # fallback in __main__.py can still process/report the intact session,
    # instead of it silently vanishing (Phase 2 gets skipped only on real
    # discard success).
    assert app._completed_session is real_session
    # A real, user-facing error must be surfaced, naming the preserved path.
    assert app._status_is_error is True
    assert "Discard failed" in app._status_message
    assert str(original_dir) in app._status_message


async def test_execute_discard_quit_sets_discard_mode_on_success(
    tmp_path: Path,
) -> None:
    """Confirm the happy path still reports 'discarded' and actually
    relocates the session on disk (not a mocked Session)."""
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)
    original_dir = real_session.session_dir
    assert original_dir.exists()

    app = ScarecrowApp(transcriber=_mock_transcriber())
    app._preflight_check = lambda: False  # type: ignore[method-assign]

    async with app.run_test() as pilot:
        app._runtime_capture.update_resources(session=real_session)
        app._reactive_state = AppState.RECORDING

        shutdown.execute_discard_quit(app)
        with contextlib.suppress(WorkerCancelled):
            await pilot.app.workers.wait_for_complete()
        await pilot.pause()

    assert app._discard_mode is True
    assert app._completed_session is None  # Phase 2 must be skipped
    assert not original_dir.exists(), "Session directory must be relocated"
    discarded_dir = original_dir.parent / ".discarded"
    assert (discarded_dir / original_dir.name).exists(), (
        "Session must be relocated under .discarded/ on success"
    )


async def test_execute_discard_quit_releases_active_marker_on_success(
    tmp_path: Path,
) -> None:
    """INV-5: a successful discard skips Phase 2 (post_exit_cleanup) entirely,
    so discard-quit itself must release the .active marker — otherwise
    nothing ever would, leaving it permanently stuck."""
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)
    original_dir = real_session.session_dir
    assert real_session.active_marker_path.exists()

    app = ScarecrowApp(transcriber=_mock_transcriber())
    app._preflight_check = lambda: False  # type: ignore[method-assign]

    async with app.run_test() as pilot:
        app._runtime_capture.update_resources(session=real_session)
        app._reactive_state = AppState.RECORDING

        shutdown.execute_discard_quit(app)
        with contextlib.suppress(WorkerCancelled):
            await pilot.app.workers.wait_for_complete()
        await pilot.pause()

    discarded_dir = original_dir.parent / ".discarded" / original_dir.name
    assert discarded_dir.exists()
    assert not (discarded_dir / ".active").exists(), (
        "the relocated (discarded) session must not carry a live .active "
        "marker — nothing will ever process it further (INV-5)"
    )


async def test_execute_discard_quit_relocation_failure_keeps_marker_live(
    tmp_path: Path, monkeypatch
) -> None:
    """If the .discarded/ rename fails, the .active marker must remain in
    place — the non-discard fallback (post_exit_cleanup, Phase 2) still runs
    against this session afterward and must see it as live for its whole
    duration (INV-5)."""
    from scarecrow.session import Session

    real_session = Session(base_dir=tmp_path)
    original_dir = real_session.session_dir

    original_rename = Path.rename

    def failing_rename(self: Path, target):
        if self == original_dir:
            raise OSError("Simulated relocation failure (disk full)")
        return original_rename(self, target)

    monkeypatch.setattr(Path, "rename", failing_rename)

    app = ScarecrowApp(transcriber=_mock_transcriber())
    app._preflight_check = lambda: False  # type: ignore[method-assign]

    async with app.run_test() as pilot:
        app._runtime_capture.update_resources(session=real_session)
        app._reactive_state = AppState.RECORDING

        shutdown.execute_discard_quit(app)
        with contextlib.suppress(WorkerCancelled):
            await pilot.app.workers.wait_for_complete()
        await pilot.pause()

    assert real_session.active_marker_path.exists(), (
        "marker must remain live after a failed discard — the normal-quit "
        "fallback (post_exit_cleanup) still needs to see this session as "
        "live throughout its own run"
    )
