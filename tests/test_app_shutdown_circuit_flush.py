"""
Circuit breaker for repeated batch-submission failures, cleanup timeout for transcriber
shutdown, batch-executor shutdown in all paths, and the /f flush command family: busy-
batch handling, idle no-op, non-blocking flush, sys-channel failure warnings, results-
ignored-before-wait race, and transcription-error handling for both channels.
"""

from __future__ import annotations

import asyncio
import threading
from unittest.mock import MagicMock, patch

import numpy as np

from scarecrow.app import AppState, ScarecrowApp
from scarecrow.batch_jobs import BatchCoordinatorBindings
from scarecrow.batching import BatchCoordinator
from tests.helpers import (
    _app,
    _mock_recorder,
    _mock_sys_capture,
    _mock_transcriber,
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
