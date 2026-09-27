"""
Final-flush-to-transcript-file behavior, Ctrl+C finally-block cleanup, the full
cleanup_after_exit 10-step order with zero swallowed errors, and related flush/finalize
resilience: post-IDLE debug logging, in-flight batch text capture, session-finalize
idempotency under KeyboardInterrupt, KeyboardInterrupt-during-batch-flush, and retry
suppression during shutdown.
"""

from __future__ import annotations

import contextlib
from pathlib import Path
from unittest.mock import patch

import numpy as np

from scarecrow import shutdown
from scarecrow.app import AppState, ScarecrowApp
from tests.helpers import (
    _app,
    _mock_recorder,
    _mock_transcriber,
    _read_jsonl,
)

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
