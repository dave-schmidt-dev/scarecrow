"""Mic and sys-audio mute/unmute control tests."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import numpy as np

from scarecrow.app import AppState, InfoBar, ScarecrowApp
from tests.helpers import _mock_recorder, _mock_sys_capture, _mock_transcriber, _sys_app

# ---------------------------------------------------------------------------
# action_mute_sys()
# ---------------------------------------------------------------------------


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_mute_sys_toggles_flag(mock_session, mock_rec, mock_sac) -> None:
    """action_mute_sys() sets _sys_muted to True on first call."""
    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        assert app._sys_muted is False
        app.action_mute_sys()
        assert app._sys_muted is True


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_mute_sys_pauses_capture(mock_session, mock_rec, mock_sac) -> None:
    """action_mute_sys() calls pause() on the sys capture."""
    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app.action_mute_sys()
        assert app._aec_capture is not None
        assert app._aec_capture._far_paused is True


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_unmute_sys_resumes_capture(mock_session, mock_rec, mock_sac) -> None:
    """action_mute_sys() twice: second call resumes the capture."""
    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app.action_mute_sys()  # mute
        app.action_mute_sys()  # unmute
        assert app._aec_capture is not None
        assert app._aec_capture._far_paused is False
        assert app._sys_muted is False


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_mute_sys_noop_when_not_recording(
    mock_session, mock_rec, mock_sac
) -> None:
    """action_mute_sys() does nothing when state is not RECORDING."""
    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        # Force state to IDLE without going through normal shutdown
        app._reactive_state = AppState.IDLE
        app.action_mute_sys()
        assert app._sys_muted is False
        mock_sys.pause.assert_not_called()


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_mute_sys_noop_when_no_capture(mock_session, mock_rec) -> None:
    """action_mute_sys() with no sys capture does not crash."""
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING
        assert app._sys_capture is None
        # Must not raise
        app.action_mute_sys()
        assert app._sys_muted is False


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_info_bar_reflects_sys_muted(mock_session, mock_rec, mock_sac) -> None:
    """After action_mute_sys(), InfoBar.sys_muted is True."""
    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]
        app.action_mute_sys()
        await pilot.pause()
        bar = app.query_one(InfoBar)
        assert bar.sys_muted is True


# ---------------------------------------------------------------------------
# action_mute_mic()
# ---------------------------------------------------------------------------


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_mute_mic_toggles_flag(mock_session, mock_rec) -> None:
    """action_mute_mic() sets _mic_muted to True on first call."""
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        assert app.state is AppState.RECORDING
        assert app._mic_muted is False
        app.action_mute_mic()
        assert app._mic_muted is True


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_mute_mic_pauses_recorder(mock_session, mock_rec) -> None:
    """action_mute_mic() calls pause() on the audio recorder."""
    recorder = _mock_recorder()
    mock_rec.return_value = recorder
    mock_session.return_value = MagicMock()

    app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        recorder.pause.reset_mock()
        app.action_mute_mic()
        recorder.pause.assert_called_once()


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_unmute_mic_resumes_recorder(mock_session, mock_rec) -> None:
    """action_mute_mic() twice: second call resumes the recorder."""
    recorder = _mock_recorder()
    mock_rec.return_value = recorder
    mock_session.return_value = MagicMock()

    app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app.action_mute_mic()  # mute
        recorder.resume.reset_mock()
        app.action_mute_mic()  # unmute
        recorder.resume.assert_called_once()
        assert app._mic_muted is False


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_info_bar_reflects_mic_muted(mock_session, mock_rec) -> None:
    """After action_mute_mic(), InfoBar.mic_muted is True."""
    recorder = _mock_recorder()
    mock_rec.return_value = recorder
    mock_session.return_value = MagicMock()

    app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app.action_mute_mic()
        await pilot.pause()
        bar = app.query_one(InfoBar)
        assert bar.mic_muted is True


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_mute_mic_no_streak_no_audio_leaves_window_untouched(
    mock_session, mock_rec
) -> None:
    """No pending streak and an empty pre-mute drain: nothing is submitted,
    and the mic window-start must NOT advance either — regression guard for
    a scope-creep bug caught during Finding-1's fix, where swap_window() was
    briefly called unconditionally and silently moved the window forward
    even when nothing was submitted."""
    recorder = _mock_recorder()  # drain_buffer() defaults to None
    mock_rec.return_value = recorder
    mock_session.return_value = MagicMock()

    app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)

        original_window_start = app._batch._batch_window_start
        submit_calls: list[tuple] = []
        app._batch.submit = lambda *a, **k: submit_calls.append((a, k))  # type: ignore[method-assign]

        app.action_mute_mic()

        assert submit_calls == []
        assert app._batch._batch_window_start == original_window_start


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_mute_mic_merges_pending_low_floor_streak(mock_session, mock_rec) -> None:
    """action_mute_mic() must not strand a pending low-floor rescue streak
    across the mute gap (bug-hunter review round 2 2026-07-24, Finding 1 —
    mute is a drain/gap boundary of the same class as pause; left unfixed,
    a pending streak would survive an arbitrarily long mute gap and later
    glue pre-mute and post-mute audio together under a stale timestamp).

    A pending streak plus a fresh pre-mute remainder must merge into one
    submission, contiguous-audio-first, stamped with the streak's earlier
    window-start."""
    recorder = _mock_recorder()
    fresh_audio = np.full(6, 0.2, dtype=np.float32)
    recorder.drain_buffer.return_value = fresh_audio
    mock_rec.return_value = recorder
    mock_session.return_value = MagicMock()

    app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)

        pending_audio = np.full(4, 0.1, dtype=np.float32)
        app._batch._low_floor_pending_audio = [pending_audio]
        app._batch._low_floor_pending_elapsed = 3
        app._batch._low_floor_streak = 1

        submit_calls: list[tuple] = []
        original_submit = app._batch.submit

        def track_submit(source, audio, elapsed):
            submit_calls.append((source, audio, elapsed))
            return original_submit(source, audio, elapsed)

        app._batch.submit = track_submit  # type: ignore[method-assign]

        app.action_mute_mic()

        assert app._batch._low_floor_streak == 0
        assert app._batch._low_floor_pending_audio == []
        assert len(submit_calls) == 1
        source, audio, elapsed = submit_calls[0]
        assert source == "mic"
        assert np.array_equal(audio, np.concatenate([pending_audio, fresh_audio]))
        assert elapsed == 3  # the streak's earlier window-start, not swap_window's


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_mute_mic_discards_pending_low_floor_streak_when_executor_busy(
    mock_session, mock_rec
) -> None:
    """Mirrors this call site's pre-existing "discard fresh audio if the
    executor is busy" policy: a pending low-floor streak gets the same
    treatment (discarded, not stranded to be incorrectly glued to
    post-unmute audio later) rather than silently surviving the mute gap."""
    recorder = _mock_recorder()
    recorder.drain_buffer.return_value = np.full(6, 0.2, dtype=np.float32)
    mock_rec.return_value = recorder
    mock_session.return_value = MagicMock()

    app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)

        app._batch._low_floor_pending_audio = [np.full(4, 0.1, dtype=np.float32)]
        app._batch._low_floor_pending_elapsed = 3
        app._batch._low_floor_streak = 1

        # Force the busy-executor branch (has_pending() -> True) without a
        # real in-flight transcription.
        from concurrent.futures import Future

        busy_future: Future = Future()
        app._batch._mic_future = busy_future
        app._batch._batch_futures.add(busy_future)

        app.action_mute_mic()

        assert app._batch._low_floor_streak == 0
        assert app._batch._low_floor_pending_audio == []
        busy_future.set_result(None)


# ---------------------------------------------------------------------------
# Audit gap: action_mute_mic/action_mute_sys handle pause()/resume() failures
# the same way action_pause does — a broad `except Exception`, not a narrow
# PortAudioError-only guard (mirrors test_app_recording.py's
# test_pause_handles_stream_stop_failure / test_resume_handles_stream_start_
# failure). Exercised with a plain RuntimeError and a plain OSError to prove
# the guard is genuinely broad, not tied to one exception type.
# ---------------------------------------------------------------------------


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_mute_mic_handles_pause_failure(mock_session, mock_rec) -> None:
    """action_mute_mic must not crash if recorder.pause() raises."""
    recorder = _mock_recorder()
    recorder.pause.side_effect = RuntimeError("device disconnected")
    mock_rec.return_value = recorder
    mock_session.return_value = MagicMock()

    app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)

        # Must not raise
        app.action_mute_mic()

        # Mute state still flips regardless of the hardware failure.
        assert app._mic_muted is True


@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_unmute_mic_handles_resume_failure(mock_session, mock_rec) -> None:
    """action_mute_mic (resume branch) must not crash if recorder.resume() raises."""
    recorder = _mock_recorder()
    mock_rec.return_value = recorder
    mock_session.return_value = MagicMock()

    app = ScarecrowApp(transcriber=_mock_transcriber(), sys_audio=False)
    app._preflight_check = lambda: True  # type: ignore[method-assign]
    async with app.run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)

        app.action_mute_mic()  # mute (pause succeeds)
        recorder.resume.side_effect = OSError("device gone")

        # Must not raise
        app.action_mute_mic()  # unmute

        assert app._mic_muted is False


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_mute_sys_handles_pause_failure(mock_session, mock_rec, mock_sac) -> None:
    """action_mute_sys must not crash if sys_capture.pause() raises."""
    mock_sys = _mock_sys_capture()
    mock_sys.pause.side_effect = RuntimeError("device disconnected")
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]

        # Must not raise
        app.action_mute_sys()

        assert app._sys_muted is True


@patch("scarecrow.sys_audio.SystemAudioCapture")
@patch("scarecrow.app.AudioRecorder")
@patch("scarecrow.app.Session")
async def test_unmute_sys_handles_resume_failure(
    mock_session, mock_rec, mock_sac
) -> None:
    """action_mute_sys (resume branch) must not crash if sys_capture.resume() raises."""
    mock_sys = _mock_sys_capture()
    mock_sac.return_value = mock_sys
    mock_rec.return_value = _mock_recorder()
    mock_session.return_value = MagicMock()

    async with _sys_app().run_test() as pilot:
        await pilot.press("enter")
        await pilot.pause(delay=0.3)
        app: ScarecrowApp = pilot.app  # type: ignore[assignment]

        app.action_mute_sys()  # mute (pause succeeds)
        mock_sys.resume.side_effect = OSError("device gone")

        # Must not raise
        app.action_mute_sys()  # unmute

        assert app._sys_muted is False
