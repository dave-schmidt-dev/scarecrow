"""System audio VAD and auto-segmentation tests."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import numpy as np

from scarecrow.app import AppState, ScarecrowApp
from tests.helpers import _mock_recorder, _mock_sys_capture, _mock_transcriber, _sys_app

# ---------------------------------------------------------------------------
# _sys_vad_transcribe()
# ---------------------------------------------------------------------------


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_sys_vad_calls_drain_to_silence(mock_session, mock_rec, mock_sac) -> None:
    """_sys_vad_transcribe() calls drain_to_silence on the sys capture."""
    mock_sys = _mock_sys_capture()
    mock_sys.drain_to_silence.return_value = None
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        mock_sys.drain_to_silence.reset_mock()
        app._batch._soft_drain_sys(app._sys_capture, app._elapsed)
        mock_sys.drain_to_silence.assert_called_once()


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_sys_vad_skips_when_no_sys_capture(mock_session, mock_rec) -> None:
    """_sys_vad_transcribe() does not crash when _sys_capture is None."""
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        assert app._sys_capture is None
        # Must not raise
        app._batch._soft_drain_sys(app._sys_capture, app._elapsed)


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_sys_vad_submits_batch_when_audio_ready(
    mock_session, mock_rec, mock_sac
) -> None:
    """_sys_vad_transcribe() submits a batch future when drain returns audio."""
    mock_sys = _mock_sys_capture()
    # Return audio with energies above the speech ratio threshold
    audio = np.zeros(16000, dtype="float32")
    # All high energies so speech_ratio check passes
    energies = [0.5] * 20
    mock_sys.drain_to_silence.return_value = (audio, energies)
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        # Clear any batch futures from prior VAD polls
        app._batch._batch_futures.clear()
        app._batch._soft_drain_sys(app._sys_capture, app._elapsed)
        assert len(app._batch._batch_futures) > 0


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_sys_vad_marks_last_sys_active_ts_on_speech_batch(
    mock_session, mock_rec, mock_sac
) -> None:
    """A sys batch that passes the speech-ratio gate must update
    _last_sys_active_ts so the mic drain shrinks its max-buffer.
    """
    mock_sys = _mock_sys_capture()
    audio = np.zeros(16000, dtype="float32")
    energies = [0.5] * 20  # well above SYS_VAD_MIN_SPEECH_RATIO
    mock_sys.drain_to_silence.return_value = (audio, energies)
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]

        app._batch._last_sys_active_ts = None
        app._batch._soft_drain_sys(app._sys_capture, app._elapsed)
        assert app._batch._last_sys_active_ts is not None, (
            "Sys batch passing speech gate must mark last_sys_active_ts"
        )


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_sys_vad_does_not_mark_active_on_low_speech_batch(
    mock_session, mock_rec, mock_sac
) -> None:
    """A sys batch rejected by the speech-ratio gate must NOT mark sys active.

    Otherwise paused/silent audio (e.g. between tracks) would keep mic in
    short-buffer mode indefinitely.
    """
    mock_sys = _mock_sys_capture()
    audio = np.zeros(16000, dtype="float32")
    # Energies all below SYS_VAD_SILENCE_THRESHOLD * 0.5 → speech_ratio = 0 → skip
    energies = [0.0001] * 20
    mock_sys.drain_to_silence.return_value = (audio, energies)
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]

        app._batch._last_sys_active_ts = None
        app._batch._soft_drain_sys(app._sys_capture, app._elapsed)
        assert app._batch._last_sys_active_ts is None, (
            "Sys batch rejected by speech gate must not mark sys active"
        )


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_on_vad_poll_runs_sys_vad_when_not_muted(
    mock_session, mock_rec, mock_sac
) -> None:
    """_on_vad_poll() calls drain_to_silence when sys capture present and unmuted."""
    mock_sys = _mock_sys_capture()
    mock_sys.drain_to_silence.return_value = None
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app._sys_muted is False
        mock_sys.drain_to_silence.reset_mock()
        app._on_vad_poll()
        mock_sys.drain_to_silence.assert_called()


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_on_vad_poll_skips_sys_vad_when_muted(
    mock_session, mock_rec, mock_sac
) -> None:
    """_on_vad_poll() does not call drain_to_silence when sys is muted."""
    mock_sys = _mock_sys_capture()
    mock_sys.drain_to_silence.return_value = None
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._sys_muted = True
        mock_sys.drain_to_silence.reset_mock()
        app._on_vad_poll()
        mock_sys.drain_to_silence.assert_not_called()


# ---------------------------------------------------------------------------
# _force_mic_drain_pending flag — set/clear by _sys_vad_transcribe
# ---------------------------------------------------------------------------


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_force_mic_drain_set_on_speech_batch(
    mock_session, mock_rec, mock_sac
) -> None:
    """_force_mic_drain_pending becomes True for any speech-gated sys batch,
    regardless of whether it was a silence-boundary or cap drain. Phase-locking
    mic flushes to every sys batch prevents the 12s/10s cadence drift that lets
    bleed leak through when the run-match decays."""
    mock_sys = _mock_sys_capture()
    audio = np.zeros(16000, dtype="float32")
    energies = [0.5] * 20  # well above speech gate
    mock_sys.drain_to_silence.return_value = (audio, energies)
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]

        app._batch._force_mic_drain_pending = False
        app._batch._soft_drain_sys(app._sys_capture, app._elapsed)
        assert app._batch._force_mic_drain_pending is True, (
            "Any speech-gated sys batch must set _force_mic_drain_pending"
        )


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_force_mic_drain_set_on_cap_drain(
    mock_session, mock_rec, mock_sac
) -> None:
    """_force_mic_drain_pending is set even for cap-drain (max-buffer) batches.

    Phase-drift regression test: mic 12s cap / sys 10s cap → 2s drift per cycle
    → every ~60s a mic cap batch covers audio whose sys transcript hasn't landed
    yet. The echo filter's consecutive-run match decays (observed run=26→13→8→leak
    at 15:44:47 in session 2026-06-09_15-43-59) and a full 12s bleed batch leaks
    into the mic column. Triggering on EVERY speech-gated sys batch (not just
    silence boundaries) phase-locks mic flushes to sys batch boundaries by
    construction, eliminating the drift hole.
    """
    mock_sys = _mock_sys_capture()
    audio = np.zeros(16000, dtype="float32")
    energies = [0.5] * 20  # above speech gate — same as a real cap drain
    mock_sys.drain_to_silence.return_value = (audio, energies)
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]

        app._batch._force_mic_drain_pending = False
        app._batch._soft_drain_sys(app._sys_capture, app._elapsed)
        assert app._batch._force_mic_drain_pending is True, (
            "Cap-drain (max-buffer) sys batch must also set _force_mic_drain_pending "
            "to prevent phase-drift bleed leak"
        )


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_force_mic_drain_not_set_on_low_speech_batch(
    mock_session, mock_rec, mock_sac
) -> None:
    """_force_mic_drain_pending stays False when sys batch fails the speech gate."""
    mock_sys = _mock_sys_capture()
    audio = np.zeros(16000, dtype="float32")
    energies = [0.0001] * 20  # all below speech gate
    mock_sys.drain_to_silence.return_value = (audio, energies)
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]

        app._batch._force_mic_drain_pending = False
        app._batch._soft_drain_sys(app._sys_capture, app._elapsed)
        assert app._batch._force_mic_drain_pending is False, (
            "Low-speech sys batch must not set _force_mic_drain_pending"
        )


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_force_mic_drain_not_set_when_mic_muted(
    mock_session, mock_rec, mock_sac
) -> None:
    """_force_mic_drain_pending stays False when mic is muted, even if sys batch
    passes the speech gate."""
    mock_sys = _mock_sys_capture()
    audio = np.zeros(16000, dtype="float32")
    energies = [0.5] * 20
    mock_sys.drain_to_silence.return_value = (audio, energies)
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]

        app._mic_muted = True
        app._batch._force_mic_drain_pending = False
        app._batch._soft_drain_sys(app._sys_capture, app._elapsed)
        assert app._batch._force_mic_drain_pending is False, (
            "Flag must not be set when mic is muted"
        )


# ---------------------------------------------------------------------------
# Auto-segmentation — _check_segment_boundary
# ---------------------------------------------------------------------------


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_check_segment_boundary_triggers_at_threshold(
    mock_session, mock_rec, mock_sac
) -> None:
    """_check_segment_boundary increments _current_segment at the boundary."""
    mock_sac.return_value = _mock_sys_capture()
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app._current_segment == 1
        # Simulate elapsed time past the boundary
        app._elapsed = app._cfg.SEGMENT_DURATION_SECONDS + 1
        app._check_segment_boundary()
        # Rotation is now async — wait for timers to fire
        assert app._rotation_pending is True
        await pilot.pause(delay=1.0)
        assert app._current_segment == 2
        assert app._rotation_pending is False


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_check_segment_boundary_skips_when_paused(
    mock_session, mock_rec, mock_sac
) -> None:
    """_check_segment_boundary does nothing when state is PAUSED."""
    mock_sac.return_value = _mock_sys_capture()
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app.state = AppState.PAUSED
        app._elapsed = app._cfg.SEGMENT_DURATION_SECONDS + 1
        app._check_segment_boundary()
        assert app._current_segment == 1  # No rotation while paused


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_check_segment_boundary_no_trigger_before_threshold(
    mock_session, mock_rec, mock_sac
) -> None:
    """_check_segment_boundary does nothing before the duration is reached."""
    mock_sac.return_value = _mock_sys_capture()
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._elapsed = app._cfg.SEGMENT_DURATION_SECONDS - 1
        app._check_segment_boundary()
        assert app._current_segment == 1


# ---------------------------------------------------------------------------
# Regression: rotation_pending reset on failure (BUG-20260411-rotation-pending)
# ---------------------------------------------------------------------------


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_finalize_rotation_resets_pending_on_exception(
    mock_session, mock_rec, mock_sac
) -> None:
    """_rotation_pending must be False even if _finalize_rotation raises."""
    mock_sac.return_value = _mock_sys_capture()
    mock_rec.return_value = _mock_recorder()
    mock_sess = MagicMock()
    # Force write_segment_boundary to raise, simulating a disk/IO error
    mock_sess.write_segment_boundary.side_effect = OSError("disk full")
    mock_session.return_value = mock_sess

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app._elapsed = app._cfg.SEGMENT_DURATION_SECONDS + 1
        app._check_segment_boundary()
        assert app._rotation_pending is True
        # Wait for poll + finalize timers to fire (real time — these are
        # Textual set_timer calls), then for the off-loop worker _finalize_rotation
        # dispatches (and its on-loop completion callback) to finish.
        await pilot.pause(delay=2.0)
        await pilot.app.workers.wait_for_complete()
        # Must be reset even though write_segment_boundary raised
        assert app._rotation_pending is False


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_poll_rotation_flush_resets_pending_on_exception(
    mock_session, mock_rec, mock_sac
) -> None:
    """_rotation_pending must be False if _poll_rotation_flush raises."""
    mock_sac.return_value = _mock_sys_capture()
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        # Set up a corrupt future that raises on .done()
        app._rotation_pending = True
        app._rotation_poll_count = 0
        bad_future = MagicMock()
        bad_future.done.side_effect = RuntimeError("corrupt future")
        app._batch._mic_future = bad_future
        # Manually trigger the poll
        app._poll_rotation_flush()
        # Clear the bad mock before event loop ticks again
        app._batch._mic_future = None
        await pilot.pause(delay=0.3)
        assert app._rotation_pending is False
