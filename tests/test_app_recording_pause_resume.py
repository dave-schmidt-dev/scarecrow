"""
action_pause/resume device-loss exception handling, pre-pause buffer flushing, and mic-
independent system-audio pause/resume lifecycle.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import numpy as np

from scarecrow.app import AppState, ScarecrowApp
from tests.helpers import (
    _mock_recorder,
    _mock_sys_capture,
    _mock_transcriber,
    _sys_app,
)

# ---------------------------------------------------------------------------
# Audit gap: action_pause handles device-loss exceptions from stream.pause/resume
# ---------------------------------------------------------------------------


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_pause_handles_stream_stop_failure(
    mock_session_cls, mock_recorder_cls
) -> None:
    """action_pause must not crash if recorder.pause() raises (e.g. device lost)."""
    mock_rec = _mock_recorder()
    mock_rec.pause.side_effect = OSError("device disconnected")
    mock_recorder_cls.return_value = mock_rec
    mock_session_cls.return_value = MagicMock()

    app = ScarecrowApp(transcriber=_mock_transcriber())
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        app._start_recording()
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        # Must not raise
        app.action_pause()
        await pilot.pause()

        # State transitions to PAUSED regardless
        assert app.state is AppState.PAUSED


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_resume_handles_stream_start_failure(
    mock_session_cls, mock_recorder_cls
) -> None:
    """action_pause (resume branch) must not crash if recorder.resume() raises."""
    mock_rec = _mock_recorder()
    mock_rec.resume.side_effect = OSError("device gone")
    mock_recorder_cls.return_value = mock_rec
    mock_session_cls.return_value = MagicMock()

    app = ScarecrowApp(transcriber=_mock_transcriber())
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        app._start_recording()
        await pilot.pause(delay=0.3)

        # Pause first (recorder.pause works fine here)
        mock_rec.pause.side_effect = None
        app.action_pause()
        await pilot.pause()
        assert app.state is AppState.PAUSED

        # Now resume — recorder.resume raises
        app.action_pause()
        await pilot.pause()

        # State transitions to RECORDING regardless
        assert app.state is AppState.RECORDING


# ---------------------------------------------------------------------------
# M2: action_pause must flush remaining pre-pause audio buffer
# ---------------------------------------------------------------------------


@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_pause_flushes_remaining_audio_buffer(
    mock_session_cls, mock_recorder_cls
) -> None:
    """action_pause must call drain_buffer() to flush any audio VAD didn't drain.

    Regression: pre-pause audio without a silence boundary was left in the
    buffer and would bleed into the post-resume transcription window.
    """
    mock_rec = _mock_recorder()
    # drain_to_silence returns None (no silence boundary found)
    mock_rec.drain_to_silence.return_value = None
    # drain_buffer_with_energies returns leftover speech audio — A1.3:
    # pause_drain's Stage 2 force-flush now drains mic via
    # drain_buffer_with_energies() instead of drain_buffer().
    leftover = np.zeros(8000, dtype=np.float32)
    mock_rec.drain_buffer_with_energies.return_value = (leftover, [1.0] * 10)
    mock_recorder_cls.return_value = mock_rec
    mock_session_cls.return_value = MagicMock()

    app = ScarecrowApp(transcriber=_mock_transcriber())
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        app._start_recording()
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING

        app.action_pause()
        await pilot.pause()

        assert app.state is AppState.PAUSED
        # drain_buffer_with_energies must have been called to flush
        # pre-pause audio (A1.3: mic Stage 2 no longer uses drain_buffer()).
        mock_rec.drain_buffer_with_energies.assert_called()


# ---------------------------------------------------------------------------
# Task 2.3 (CR-2 / D3; INV-1 + INV-4): mic-independent sys lifecycle —
# pause/resume must not skip sys handling when mic is absent
# ---------------------------------------------------------------------------


@patch("scarecrow.capture_factories.app_system_capture_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_pause_drains_and_pauses_sys_when_mic_absent(
    mock_session_cls, mock_recorder_cls, mock_sac_cls
) -> None:
    """action_pause must drain+submit and pause sys audio even when mic is
    absent (mic=None, sys=running is reachable via
    _build_recorders_for_segment's per-slot failure tolerance — Task 1.3(c)).

    Pre-Task-2.3, the sys drain/submit/pause block was nested under
    ``if self._audio_recorder is not None:`` alongside the mic block — with
    mic absent, sys could never be drained or paused, leaking a running sys
    capture across the pause boundary.
    """
    mock_recorder_cls.return_value = _mock_recorder()
    mock_sys = _mock_sys_capture()
    mock_sys.drain_to_silence.return_value = None
    # B1.3: pause_drain's Stage 2 force-flush now drains sys via
    # drain_buffer_with_energies() — real-speech energies keep this test
    # unaffected by the new near-silence gate.
    mock_sys.drain_buffer_with_energies.return_value = (
        np.zeros(4000, dtype=np.float32),
        [1.0] * 10,
    )
    mock_sac_cls.return_value = mock_sys
    mock_session_cls.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app.state is AppState.RECORDING

        # Simulate mic construction having failed for this segment while sys
        # succeeded — a state _build_recorders_for_segment can produce.
        app._runtime_capture.update_resources(mic=None)

        app.action_pause()
        await pilot.pause()

        assert app.state is AppState.PAUSED
        mock_sys.drain_buffer_with_energies.assert_called()
        mock_sys.pause.assert_called_once()


@patch("scarecrow.capture_factories.app_system_capture_factory")
@patch("scarecrow.capture_factories.app_recorder_factory")
@patch("scarecrow.capture_factories.app_session_factory")
async def test_resume_resumes_sys_when_mic_absent(
    mock_session_cls, mock_recorder_cls, mock_sac_cls
) -> None:
    """action_pause's resume branch must resume sys audio even when mic is
    absent.

    Pre-Task-2.3, sys resume was nested under ``if self._audio_recorder is
    not None:`` alongside the mic resume — with mic absent, sys could never
    be resumed after a pause.
    """
    mock_recorder_cls.return_value = _mock_recorder()
    mock_sys = _mock_sys_capture()
    mock_sac_cls.return_value = mock_sys
    mock_session_cls.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app.state is AppState.RECORDING

        app.action_pause()
        await pilot.pause()
        assert app.state is AppState.PAUSED
        app._runtime_capture.update_resources(mic=None)
        mock_sys.resume.reset_mock()

        app.action_pause()
        await pilot.pause()

        assert app.state is AppState.RECORDING
        mock_sys.resume.assert_called_once()
