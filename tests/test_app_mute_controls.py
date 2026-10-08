"""Actual native mute boundaries; two explicit caller-only sys fault injections."""

from __future__ import annotations

import threading
from unittest.mock import patch

import numpy as np

from scarecrow.native_runtime import CommandName, RuntimeCommand
from tests._native_runtime_support import _fake_stt
from tests.native_pipeline_harness import native_pipeline


def _mute(owner, source, muted):
    return owner._runtime.dispatch(
        RuntimeCommand(
            CommandName.MUTE, f"{source}-{muted}", {"source": source, "muted": muted}
        )
    )


def _feed_raw(owner, level, chunks):
    for _ in range(chunks):
        owner.audio_recorder._stream.feed(np.full((4800, 1), level, np.int16))


def _pending(owner):
    owner._cfg.VAD_LOW_FLOOR_STREAK = 2
    owner._batch.reset_windows(3)
    _feed_raw(owner, 40, 7)
    _feed_raw(owner, 0, 13)
    owner._batch.poll_drain(owner.audio_recorder, None, 3)
    assert owner._batch.snapshot.low_floor_streak == 1
    return np.concatenate(owner._batch._impl._low_floor_pending_audio).copy()


async def test_mute_sys_toggles_flag():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        assert not owner._sys_muted
        assert _mute(owner, "sys", True).ok
        assert owner._sys_muted


async def test_mute_sys_pauses_capture():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        system = owner.sys_capture
        with patch.object(system, "pause", wraps=system.pause) as pause:
            assert _mute(owner, "sys", True).ok
            pause.assert_called_once()
        assert system._paused and owner.aec_capture._far_paused


async def test_unmute_sys_resumes_capture():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        assert _mute(owner, "sys", True).ok
        system = owner.sys_capture
        with patch.object(system, "resume", wraps=system.resume) as resume:
            assert _mute(owner, "sys", False).ok
            resume.assert_called_once()
        assert not system._paused and not owner.aec_capture._far_paused
        assert not owner._sys_muted


async def test_mute_sys_noop_when_not_recording():
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        system = owner.sys_capture
        owner.stop()
        with patch.object(system, "pause", wraps=system.pause) as pause:
            assert not _mute(owner, "sys", True).ok
            assert not owner._sys_muted
            pause.assert_not_called()


async def test_mute_sys_noop_when_no_capture():
    async with native_pipeline(with_runtime=True) as owner:
        assert owner.sys_capture is None
        assert not _mute(owner, "sys", True).ok
        assert not owner._sys_muted


async def test_info_bar_reflects_sys_muted():
    """Presentation disposition: authoritative native controls replace InfoBar."""
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        assert _mute(owner, "sys", True).ok
        assert owner.capture_controls_snapshot()["mute"]["sys"]["applied"] is True


async def test_mute_mic_toggles_flag():
    async with native_pipeline(with_runtime=True) as owner:
        assert not owner._mic_muted
        assert _mute(owner, "mic", True).ok
        assert owner._mic_muted


async def test_mute_mic_pauses_recorder():
    async with native_pipeline(with_runtime=True) as owner:
        recorder = owner.audio_recorder
        with patch.object(recorder, "pause", wraps=recorder.pause) as pause:
            assert _mute(owner, "mic", True).ok
            pause.assert_called_once()
        assert recorder.is_paused and not recorder._stream.active


async def test_unmute_mic_resumes_recorder():
    async with native_pipeline(with_runtime=True) as owner:
        assert _mute(owner, "mic", True).ok
        recorder = owner.audio_recorder
        with patch.object(recorder, "resume", wraps=recorder.resume) as resume:
            assert _mute(owner, "mic", False).ok
            resume.assert_called_once()
        assert not owner._mic_muted and recorder._stream.active


async def test_info_bar_reflects_mic_muted():
    """Presentation disposition: authoritative native controls replace InfoBar."""
    async with native_pipeline(with_runtime=True) as owner:
        assert _mute(owner, "mic", True).ok
        assert owner.capture_controls_snapshot()["mute"]["mic"]["applied"] is True


async def test_mute_mic_no_streak_no_audio_leaves_window_untouched():
    async with native_pipeline(with_runtime=True) as owner:
        calls = []
        owner._batch._impl._bindings.on_submit = lambda *args: calls.append(args)
        window = owner._batch.snapshot.mic_window_start
        assert _mute(owner, "mic", True).ok
        assert calls == []
        assert owner._batch.snapshot.mic_window_start == window


async def test_mute_mic_merges_pending_low_floor_streak():
    async with native_pipeline(with_runtime=True) as owner:
        pending = _pending(owner)
        _feed_raw(owner, 3276, 6)
        submitted, fresh = [], []
        owner._batch._impl._bindings.on_submit = lambda *args: submitted.append(args)
        recorder = owner.audio_recorder
        drain = recorder.drain_buffer_with_spans

        def observe_drain():
            result = drain()
            if result is not None:
                fresh.append(result.audio.copy())
            return result

        with patch.object(
            recorder, "drain_buffer_with_spans", side_effect=observe_drain
        ):
            assert _mute(owner, "mic", True).ok
        assert owner._batch.snapshot.low_floor_streak == 0
        assert owner._batch.snapshot.low_floor_pending_count == 0
        assert len(submitted) == 1 and len(fresh) == 1
        source, audio, elapsed = submitted[0]
        assert source == "mic" and elapsed == 3
        assert np.array_equal(audio, np.concatenate([pending, fresh[0]]))


async def test_mute_mic_discards_pending_low_floor_streak_when_executor_busy():
    """The pending accumulator cannot survive the mute gap with a busy job."""
    async with native_pipeline(with_runtime=True) as owner:
        _pending(owner)
        _feed_raw(owner, 3276, 6)
        entered, release = threading.Event(), threading.Event()

        def rpc(audio, **kwargs):
            entered.set()
            assert release.wait(2)
            return _fake_stt(audio, **kwargs)

        with patch("scarecrow.transcriber.client.stt_pcm", side_effect=rpc):
            try:
                assert owner._batch.submit("mic", np.full(16000, 0.244, np.float32), 4)
                assert entered.wait(1)
                assert owner._batch.snapshot.mic_busy
                assert _mute(owner, "mic", True).ok
                assert owner._batch.snapshot.low_floor_streak == 0
                assert owner._batch.snapshot.low_floor_pending_count == 0
            finally:
                release.set()


async def test_mute_mic_handles_pause_failure():
    async with native_pipeline(with_runtime=True) as owner:
        with patch.object(
            owner.audio_recorder._stream,
            "stop",
            side_effect=RuntimeError("device disconnected"),
        ):
            assert not _mute(owner, "mic", True).ok
        assert owner._mic_muted
        assert owner.capture_controls_snapshot()["mute"]["mic"]["state"] == "failed"


async def test_unmute_mic_handles_resume_failure():
    async with native_pipeline(with_runtime=True) as owner:
        assert _mute(owner, "mic", True).ok
        with patch.object(
            owner.audio_recorder._stream, "start", side_effect=OSError("device gone")
        ):
            assert not _mute(owner, "mic", False).ok
        assert not owner._mic_muted
        assert owner.capture_controls_snapshot()["mute"]["mic"]["state"] == "failed"


async def test_mute_sys_handles_pause_failure():
    """Explicit caller fault injection; this does not qualify sys hardware."""
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        with patch.object(
            owner.sys_capture, "pause", side_effect=RuntimeError("device disconnected")
        ):
            assert not _mute(owner, "sys", True).ok
        assert owner._sys_muted
        assert owner.capture_controls_snapshot()["mute"]["sys"]["state"] == "failed"


async def test_unmute_sys_handles_resume_failure():
    """Explicit caller fault injection; this does not qualify sys hardware."""
    async with native_pipeline(sys_audio=True, with_runtime=True) as owner:
        assert _mute(owner, "sys", True).ok
        with patch.object(
            owner.sys_capture, "resume", side_effect=OSError("device gone")
        ):
            assert not _mute(owner, "sys", False).ok
        assert not owner._sys_muted
        assert owner.capture_controls_snapshot()["mute"]["sys"]["state"] == "failed"
