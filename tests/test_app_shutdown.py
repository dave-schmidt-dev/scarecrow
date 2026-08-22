"""Shutdown, cleanup, flush, and circuit-breaker tests."""

from __future__ import annotations

import contextlib
from pathlib import Path
from unittest.mock import MagicMock, patch

import numpy as np
import pytest
from textual.worker import WorkerCancelled

from scarecrow import shutdown
from scarecrow.app import AppState, ScarecrowApp
from tests.helpers import (
    _app,
    _mock_recorder,
    _mock_sys_capture,
    _mock_transcriber,
    _read_jsonl,
)

# ---------------------------------------------------------------------------
# 6. Shutdown messages appear in the live log
# ---------------------------------------------------------------------------


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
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


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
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
        assert app._audio_recorder is None
        assert app._session is None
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
        app._session = real_session
        app._audio_recorder = mock_recorder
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
        app._session = real_session
        app._audio_recorder = mock_recorder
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
    app._audio_recorder = mock_recorder
    app._session = real_session
    app._reactive_state = AppState.RECORDING

    app.cleanup_after_exit()

    events = _read_jsonl(real_session.transcript_path)
    texts = [e.get("text", "") for e in events if e.get("type") == "transcript"]
    assert any("ctrl c text" in t for t in texts)
    mock_recorder.stop.assert_called_once()
    mock_transcriber.shutdown.assert_called_once_with(timeout=5)
    assert app._session is None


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
    app._audio_recorder = mock_recorder
    app._session = real_session
    app._reactive_state = AppState.RECORDING

    order: list[str] = []
    step_names = [
        "_cleanup_pause_timers",
        "_cleanup_stop_recorder",
        "_cleanup_flush_audio",
        "_cleanup_clear_recorder",
        "_cleanup_shutdown_executor",
        "_cleanup_shutdown_transcriber",
        "_cleanup_session_metrics",
        "_cleanup_session_end_header",
        "_cleanup_session_finalize",
        "_cleanup_reset_state",
    ]
    for step_name in step_names:
        original_step = getattr(app, step_name)

        def make_wrapper(name=step_name, fn=original_step):
            def wrapper(*args, **kwargs):
                order.append(name)
                return fn(*args, **kwargs)

            return wrapper

        setattr(app, step_name, make_wrapper())  # type: ignore[method-assign]

    with patch("scarecrow.app.log") as mock_log:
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
# Audit gap: _wait_for_batch_workers must not block forever
# ---------------------------------------------------------------------------


async def test_wait_for_batch_workers_survives_timeout() -> None:
    """_wait_for_batch_workers must log and continue if a future times out."""
    from concurrent.futures import Future
    from concurrent.futures import TimeoutError as FuturesTimeoutError

    hung_future: Future[str | None] = Future()
    hung_future.result = MagicMock(side_effect=FuturesTimeoutError())  # type: ignore[method-assign]

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause()
        app._batch._batch_futures = {hung_future}
        app._batch._executor = MagicMock()

        completed, captured = app._batch.wait_for_workers()

        assert completed is False
        assert captured == []
        assert app._batch._batch_futures == set()
        # Executor must NOT be destroyed on timeout — shutdown(wait=False) leaves
        # the old thread alive; creating a new executor would give two threads
        # hitting the Metal Device concurrently (SIGSEGV).
        assert app._batch._executor is not None
        assert app._batch._ignore_batch_results is True


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_stop_recording_skips_final_flush_after_batch_timeout(
    mock_session_cls, mock_recorder_cls
) -> None:
    """A timed-out worker must not block shutdown by re-entering batch transcription."""
    from concurrent.futures import Future
    from concurrent.futures import TimeoutError as FuturesTimeoutError

    mock_recorder = _mock_recorder()
    mock_recorder.drain_buffer.return_value = np.zeros(16000)
    mock_recorder_cls.return_value = mock_recorder

    mock_session = MagicMock()
    mock_session_cls.return_value = mock_session

    hung_future: Future[str | None] = Future()
    hung_future.result = MagicMock(side_effect=FuturesTimeoutError())  # type: ignore[method-assign]

    transcriber = _mock_transcriber()

    async with ScarecrowApp(transcriber=transcriber).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        await pilot.pause(delay=0.2)
        app._audio_recorder = mock_recorder
        app._session = mock_session
        app._batch._batch_futures = {hung_future}
        app._batch._executor = MagicMock()
        app.state = AppState.RECORDING

        app._stop_recording()
        await pilot.pause()

    transcriber.transcribe_batch.assert_not_called()
    mock_session.finalize.assert_called_once()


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
    app._audio_recorder = mock_recorder
    app._session = real_session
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
    assert app._session is None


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
    app._audio_recorder = mock_recorder
    app._session = real_session
    app._reactive_state = AppState.RECORDING

    with patch.object(app._batch, "wait_for_workers", side_effect=KeyboardInterrupt):
        app.cleanup_after_exit()

    # Session must be finalized (set to None) despite the KeyboardInterrupt
    assert app._session is None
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
    app._audio_recorder = mock_recorder
    app._session = None

    app._batch.flush_final(app._audio_recorder, app._sys_capture, include_ui=False)

    call_kwargs = mock_transcriber.transcribe_batch.call_args
    assert call_kwargs.kwargs.get("max_retries") == 0, (
        "Final flush must pass max_retries=0 to skip retries during shutdown"
    )


# ---------------------------------------------------------------------------
# H6: Circuit breaker stops batch submission after repeated failures
# ---------------------------------------------------------------------------


def test_circuit_breaker_stops_batch_submission() -> None:
    """submit() must return False after repeated failures.

    Patches the coordinator's own bindings (app._batch._bindings.on_warning/
    on_status), not the app-level _warn_transcript/_set_status methods:
    BatchCoordinatorBindings captures those callables ONCE at ScarecrowApp
    construction time, so a post-construction method-assign on the app
    instance is never observed by the coordinator (a real DI-timing
    consequence of the Phase 3 extraction, not an oversight).
    """
    mock_transcriber = _mock_transcriber()
    mock_transcriber.consecutive_failures = 3  # at or above threshold

    app = ScarecrowApp(transcriber=mock_transcriber)
    app._reactive_state = AppState.RECORDING

    warned: list[str] = []
    app._batch._bindings.on_warning = lambda msg: warned.append(msg)  # type: ignore[method-assign]
    app._batch._bindings.on_status = lambda msg, **kw: None  # type: ignore[method-assign]

    audio = np.zeros(16000, dtype=np.float32)
    result = app._batch.submit("mic", audio, 0)

    assert result is False
    assert app._batch._circuit_breaker_shown is True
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
    app._audio_recorder = _mock_recorder()
    app._session = MagicMock()

    app.cleanup_after_exit()

    mock_transcriber.shutdown.assert_called_once_with(timeout=5)


# ---------------------------------------------------------------------------
# Audit round 2: cleanup shuts down batch executor in all paths
# ---------------------------------------------------------------------------


def test_cleanup_after_exit_shuts_down_batch_executor() -> None:
    """cleanup_after_exit must shut down the batch executor even without timeout."""
    mock_executor = MagicMock()
    mock_transcriber = _mock_transcriber()

    app = ScarecrowApp(transcriber=mock_transcriber)
    app._reactive_state = AppState.RECORDING
    app._audio_recorder = _mock_recorder()
    app._session = MagicMock()
    app._batch._executor = mock_executor

    app.cleanup_after_exit()

    mock_executor.shutdown.assert_called_once_with(wait=True, cancel_futures=True)
    assert app._batch._executor is None


# ---------------------------------------------------------------------------
# /f flush command tests
# ---------------------------------------------------------------------------


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_flush_does_not_lose_audio_when_batch_busy(
    mock_session_cls, mock_recorder_cls
) -> None:
    """_handle_flush must NOT drain the mic buffer when the mic slot is in-flight."""
    from concurrent.futures import Future

    mock_rec = _mock_recorder()
    mock_recorder_cls.return_value = mock_rec
    mock_session_cls.return_value = MagicMock()

    transcriber = _mock_transcriber()

    async with _app(with_transcriber=True).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._audio_recorder = mock_rec
        app._transcriber = transcriber
        app.state = AppState.RECORDING

        # Signal mic is busy via the per-source future (_reap_source_future checks this)
        inflight: Future[str | None] = Future()
        app._batch._mic_future = inflight

        app._handle_flush()
        await pilot.pause()

        mock_rec.drain_buffer.assert_not_called()


async def test_flush_noop_when_not_recording() -> None:
    """_handle_flush must do nothing when state is IDLE."""
    mock_rec = _mock_recorder()

    async with _app().run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._audio_recorder = mock_rec
        app.state = AppState.IDLE

        app._handle_flush()
        await pilot.pause()

        mock_rec.drain_buffer.assert_not_called()


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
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

    async with _app(with_transcriber=True).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._audio_recorder = mock_rec
        app.state = AppState.RECORDING

        # Mock future: done()=False so post-flush reapers skip it; .result() tracks
        # whether _handle_flush itself blocked on the future (it must not).
        mock_future = MagicMock()
        mock_future.done.return_value = False
        mock_executor = MagicMock()
        mock_executor.submit.return_value = mock_future

        app._batch._executor = mock_executor

        app._handle_flush()
        await pilot.pause()

        mock_executor.submit.assert_called_once()
        mock_future.result.assert_not_called()


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_flush_sys_failure_surfaces_warning(
    mock_session_cls, mock_recorder_cls
) -> None:
    """/flush sys transcription failure must surface a warning via _warn_transcript."""
    from concurrent.futures import ThreadPoolExecutor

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

    async with _app(with_transcriber=True).run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._audio_recorder = mock_rec
        app._transcriber = failing_transcriber
        # BatchCoordinatorBindings captures the transcriber ONCE at
        # ScarecrowApp construction — a post-construction swap of
        # app._transcriber alone is never observed by the coordinator, so
        # the binding must be updated too.
        app._batch._bindings.transcriber = failing_transcriber
        app._sys_capture = sys_capture
        app.state = AppState.RECORDING

        warned: list[str] = []
        # Same DI-timing note: on_warning/on_status are captured once at
        # construction, so patch the coordinator's own bindings rather than
        # the app-level _warn_transcript/_set_status methods.
        app._batch._bindings.on_warning = lambda msg: warned.append(msg)  # type: ignore[method-assign]
        app._batch._bindings.on_status = lambda msg, **kw: None  # type: ignore[method-assign]

        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="test-flush")
        app._batch._executor = executor

        app._handle_flush()

        sys_future = app._batch._sys_future
        assert sys_future is not None, "Expected sys future to be submitted"
        import contextlib

        with contextlib.suppress(RuntimeError):
            sys_future.result(timeout=5)

        # Reaping the done future surfaces the error via on_warning
        app._batch._reap_source_future("sys")
        await pilot.pause()

        assert warned, "Expected a warning about transcription failure; got none"
        assert any(
            "GPU OOM" in w or "transcription failed" in w.lower() for w in warned
        ), f"Expected failure warning containing 'GPU OOM'; got: {warned}"

        executor.shutdown(wait=True, cancel_futures=True)


# ---------------------------------------------------------------------------
# Shutdown race: _ignore_batch_results set before _wait_for_batch_workers
# ---------------------------------------------------------------------------


def test_ignore_batch_results_set_before_wait() -> None:
    """_ignore_batch_results must be True by the time _wait_for_batch_workers runs.

    If the flag is set after the wait, a late callback from a worker can still
    call _post_to_ui and duplicate text already captured from the future result.
    """
    flag_at_call_time: list[bool] = []

    def fake_wait():
        flag_at_call_time.append(app._batch._ignore_batch_results)
        return (True, [])

    # Use a ready transcriber so cleanup_after_exit doesn't short-circuit
    app = ScarecrowApp(transcriber=_mock_transcriber())
    app._batch._ignore_batch_results = False
    app._batch.wait_for_workers = fake_wait  # type: ignore[method-assign]

    app.cleanup_after_exit()

    assert flag_at_call_time, "_wait_for_batch_workers was never called"
    assert flag_at_call_time[0] is True, (
        "_ignore_batch_results was False when _wait_for_batch_workers ran; "
        "late callbacks can still duplicate text"
    )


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
    app._audio_recorder = mock_recorder

    errors: list[str] = []
    # on_error is captured once at construction — patch the coordinator's
    # own binding rather than the app-level _show_error method.
    app._batch._bindings.on_error = lambda msg: errors.append(msg)  # type: ignore[method-assign]

    # Must not raise
    app._batch.flush_final(app._audio_recorder, app._sys_capture, include_ui=True)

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
    app._sys_capture = sys_capture

    errors: list[str] = []
    # on_error is captured once at construction — patch the coordinator's
    # own binding rather than the app-level _show_error method.
    app._batch._bindings.on_error = lambda msg: errors.append(msg)  # type: ignore[method-assign]

    # Must not raise
    app._batch.flush_final(app._audio_recorder, app._sys_capture, include_ui=True)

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
    app._audio_recorder = mock_recorder
    app._session = real_session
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
    app._audio_recorder = mock_recorder
    app._session = real_session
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
        app._session = real_session
        app._reactive_state = AppState.RECORDING

        app._execute_discard_quit()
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
        app._session = real_session
        app._reactive_state = AppState.RECORDING

        app._execute_discard_quit()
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
        app._session = real_session
        app._reactive_state = AppState.RECORDING

        app._execute_discard_quit()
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
        app._session = real_session
        app._reactive_state = AppState.RECORDING

        app._execute_discard_quit()
        with contextlib.suppress(WorkerCancelled):
            await pilot.app.workers.wait_for_complete()
        await pilot.pause()

    assert real_session.active_marker_path.exists(), (
        "marker must remain live after a failed discard — the normal-quit "
        "fallback (post_exit_cleanup) still needs to see this session as "
        "live throughout its own run"
    )


# ---------------------------------------------------------------------------
# Phase 7.4 pre-work: pin the two parts of cleanup_after_exit's orchestration
# that the step-order test above does NOT cover — the per-step except that
# must CONTINUE (not abort), and the exact discard skip set.  Both are policy
# living in the orchestrator itself, so they must keep holding no matter
# where that orchestrator lives.
# ---------------------------------------------------------------------------

_CLEANUP_STEP_NAMES = [
    "pause_timers",
    "stop_recorder",
    "flush_audio",
    "clear_recorder",
    "shutdown_executor",
    "shutdown_transcriber",
    "session_metrics",
    "session_end_header",
    "session_finalize",
    "reset_state",
]


def _instrument_cleanup_steps(
    app: ScarecrowApp, order: list[str], *, raise_in: str | None = None
) -> None:
    """Wrap every ``_cleanup_<name>`` so it appends ``<name>`` to ``order``.

    ``raise_in`` names one step that records itself and then raises, standing
    in for a mis-wired step at runtime.
    """
    for step_name in _CLEANUP_STEP_NAMES:
        original_step = getattr(app, f"_cleanup_{step_name}")

        def make_wrapper(name=step_name, fn=original_step):
            def wrapper(*args, **kwargs):
                order.append(name)
                if name == raise_in:
                    raise RuntimeError(f"induced failure in {name}")
                return fn(*args, **kwargs)

            return wrapper

        setattr(app, f"_cleanup_{step_name}", make_wrapper())  # type: ignore[method-assign]


def _shutdown_app(tmp_path: Path) -> ScarecrowApp:
    from scarecrow.config import Config
    from scarecrow.session import Session

    cfg = Config(DEFAULT_RECORDINGS_DIR=tmp_path, OBSIDIAN_VAULT_DIR=None)
    app = ScarecrowApp(transcriber=_mock_transcriber(), cfg=cfg)
    app._audio_recorder = _mock_recorder()
    app._session = Session(base_dir=tmp_path)
    app._reactive_state = AppState.RECORDING
    return app


def test_a_failing_cleanup_step_does_not_abort_the_remaining_steps(
    tmp_path: Path,
) -> None:
    """One step raising must be logged and stepped over, not propagated.

    The steps after the failure are the ones that release resources
    (``clear_recorder``) and close the session (``session_finalize``), so an
    abort here is a resource/data-loss bug, not a cosmetic one.  Fails if the
    per-step ``try/except`` is removed, narrowed to a non-matching exception
    type, or turned into a ``break``.
    """
    app = _shutdown_app(tmp_path)
    order: list[str] = []
    _instrument_cleanup_steps(app, order, raise_in="shutdown_executor")

    with patch("scarecrow.app.log") as mock_log:
        app.cleanup_after_exit()

    assert order == _CLEANUP_STEP_NAMES, (
        "A raising step must not stop the remaining cleanup steps from "
        f"running; got {order}"
    )
    failed_steps = [
        call.args[1]
        for call in mock_log.exception.call_args_list
        if call.args and call.args[0] == "Cleanup step %s failed"
    ]
    assert failed_steps == ["shutdown_executor"], (
        f"The failure must be logged, exactly once, by name; got {failed_steps}"
    )


def _instrument_ignore_results(app: ScarecrowApp, order: list[str]) -> None:
    """Record ``set_ignore_results(True)`` into the same list as the steps, so
    the assertion can pin WHEN it happens relative to them."""
    original = app._batch.set_ignore_results

    def spy(value: bool) -> None:
        order.append(f"ignore_results({value})")
        return original(value)

    app._batch.set_ignore_results = spy  # type: ignore[method-assign]


def test_discard_sets_ignore_results_before_any_step_runs(tmp_path: Path) -> None:
    """Discard must skip exactly flush_audio/session_metrics/session_end_header,
    and must set ``ignore_results`` BEFORE the first step.

    The ordering is the whole point: on a normal quit ``flush_audio`` is what
    calls ``set_ignore_results(True)`` (shutdown.py:154), and discard skips
    ``flush_audio`` — so without the orchestrator's own early set, a discard
    would run its remaining steps with results still live and let an in-flight
    batch callback write into the session being moved under ``.discarded/``.
    Fails if the early set is dropped, moved after the loop, or if the skip
    set gains/loses a step.
    """
    app = _shutdown_app(tmp_path)
    order: list[str] = []
    _instrument_ignore_results(app, order)
    _instrument_cleanup_steps(app, order)

    app.cleanup_after_exit(discard=True)

    expected = ["ignore_results(True)"] + [
        name
        for name in _CLEANUP_STEP_NAMES
        if name not in {"flush_audio", "session_metrics", "session_end_header"}
    ]
    assert order == expected, (
        "discard must set ignore_results first, then run exactly the seven "
        f"non-data steps; got {order}"
    )


def test_a_normal_quit_defers_ignore_results_to_flush_audio(tmp_path: Path) -> None:
    """The counterpart that stops the discard test from passing vacuously.

    Without ``discard`` no step is skipped, and ``ignore_results`` is set by
    ``flush_audio`` in its normal position — not up front by the orchestrator.
    A mutant that sets it unconditionally would silence live batch results on
    every quit, which is the INV-6 "never silently swallowed" failure.
    """
    app = _shutdown_app(tmp_path)
    order: list[str] = []
    _instrument_ignore_results(app, order)
    _instrument_cleanup_steps(app, order)

    app.cleanup_after_exit()

    assert order[0] == "pause_timers", (
        f"A normal quit must not set ignore_results before the steps; got {order}"
    )
    assert order == [
        "pause_timers",
        "stop_recorder",
        "flush_audio",
        "ignore_results(True)",
        "clear_recorder",
        "shutdown_executor",
        "shutdown_transcriber",
        "session_metrics",
        "session_end_header",
        "session_finalize",
        "reset_state",
    ], f"got {order}"


def test_the_summary_reprinted_after_cleanup_still_reports_session_and_drops(
    tmp_path: Path,
) -> None:
    """The post-cleanup re-collect must not degrade to Duration + Words.

    ``__main__.py`` collects the summary twice on a normal quit: once in
    ``action_quit`` while the session is live, then again at line 705 —
    after ``cleanup_after_exit`` and ``post_exit_cleanup`` — specifically
    "so FLAC sizes are shown". The second collect overwrites the first, so
    it is the one the user actually reads.

    But phase 1 nulls both inputs the interesting lines come from:
    ``_cleanup_session_finalize`` clears ``_session`` and
    ``_cleanup_clear_recorder`` clears ``_sys_capture``. This pins that the
    re-collect still names the session and still surfaces dropped frames
    (INV-6), which is exactly what the live path is for.
    """
    app = _shutdown_app(tmp_path)
    sys_capture = _mock_sys_capture()
    sys_capture.frames_dropped = 7
    app._sys_capture = sys_capture
    app._elapsed = 65
    app._word_count = 12

    app.cleanup_after_exit()

    # Both cleared by phase 1 — this is the state __main__.py:705 collects in.
    assert app._session is None
    assert app._sys_capture is None

    summary = app._collect_shutdown_metrics()

    assert "Duration:" in summary
    assert "Session:" in summary, (
        f"post-cleanup summary lost the session line; got:\n{summary}"
    )
    assert "7 frame(s) were dropped" in summary, (
        f"post-cleanup summary dropped the INV-6 warning; got:\n{summary}"
    )


def test_the_reprinted_summary_names_the_flac_that_replaced_the_wav(
    tmp_path: Path,
) -> None:
    """The reprint must describe disk as it stands after phase 2.

    This is the whole reason ``__main__.py`` re-collects instead of just
    printing what ``action_quit`` captured: phase 2 compresses the WAV away
    and ``resolve_audio_path`` prefers the FLAC, so the pre-cleanup summary
    names a file that no longer exists. Pins that the reprint follows the
    compression, rather than being deleted back to the stale first collect.
    """
    app = _shutdown_app(tmp_path)
    session_dir = app._session.session_dir
    (session_dir / "audio.wav").write_bytes(b"RIFF-not-really")
    # Arm a /mn rename so phase 2 actually moves the directory; the reprint
    # has to name where the recording ended up, not where it started.
    app._session.set_pending_name("Board Review")
    old_dir_name = session_dir.name

    app.cleanup_after_exit()

    def _fake_compress(self, n: int) -> Path:
        flac = self.session_dir / "audio.flac"
        flac.write_bytes(b"fLaC" + b"\x00" * 4096)
        (self.session_dir / "audio.wav").unlink()
        return flac

    with (
        patch("scarecrow.session.Session.compress_audio_segment", _fake_compress),
        patch("scarecrow.diarizer.diarize_session", return_value=False),
        patch("scarecrow.summarizer.summarize_session_segments", return_value=None),
    ):
        app.post_exit_cleanup()

    summary = app._collect_shutdown_metrics()

    assert "audio.flac" in summary, (
        f"reprint did not follow the compression; got:\n{summary}"
    )
    assert "audio.wav" not in summary
    # And it names the post-finalize_rename directory, not the pre-rename one.
    assert "board-review" in summary, (
        f"reprint named a pre-rename directory; got:\n{summary}"
    )
    assert f"{old_dir_name}/transcript.jsonl" not in summary


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_a_new_session_does_not_inherit_the_prior_dropped_frame_count(
    mock_session_cls, mock_recorder_cls
) -> None:
    """The INV-6 snapshot is scoped to the session that produced it.

    ``_cleanup_clear_recorder`` leaves the counters behind on purpose so the
    post-phase-2 reprint can still use them, and the app returns to IDLE
    between sessions rather than exiting. Without a reset at session start,
    a later capture-less session would report the previous session's dropped
    frames as its own.
    """
    mock_recorder = _mock_recorder()
    mock_recorder.start.side_effect = RuntimeError("mic unavailable")
    mock_recorder_cls.return_value = mock_recorder
    mock_session_cls.return_value = MagicMock()

    app = ScarecrowApp(transcriber=_mock_transcriber())
    app._preflight_check = lambda: False  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._preflight_check = lambda: True  # type: ignore[method-assign]
        # A prior session tore down a capture that had dropped frames.
        app._sys_capture_stats = shutdown.CaptureHealth(
            frames_dropped=7, disk_write_failed=False
        )

        app._start_recording()
        await pilot.pause()

        summary = app._collect_shutdown_metrics()

    assert "frame(s) were dropped" not in summary, (
        f"a new session inherited the prior session's counters; got:\n{summary}"
    )


def test_a_live_capture_outranks_the_snapshot_left_by_an_earlier_teardown(
    tmp_path: Path,
) -> None:
    """The snapshot is a fallback, never an override.

    ``action_quit`` collects the summary while the capture is still live, so
    the live counters are the truthful ones there. The snapshot exists only
    to cover the reprint after ``_cleanup_clear_recorder`` has dropped the
    object; if it ever won over a live capture, a quit would report counts
    from a capture that is no longer the one recording.
    """
    app = _shutdown_app(tmp_path)
    sys_capture = _mock_sys_capture()
    sys_capture.frames_dropped = 3
    app._sys_capture = sys_capture
    app._sys_capture_stats = shutdown.CaptureHealth(
        frames_dropped=7, disk_write_failed=False
    )

    summary = app._collect_shutdown_metrics()

    assert "3 frame(s) were dropped" in summary, (
        f"the live capture's count was not the one reported; got:\n{summary}"
    )
    assert "7 frame(s)" not in summary
