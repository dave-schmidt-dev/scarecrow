"""Native fast-detect decisions and unchanged shared recorder probe contracts."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
import sounddevice as sd

from scarecrow.capture_lifecycle import OperationKind
from scarecrow.native_runtime import RuntimeState
from scarecrow.recorder import AudioRecorder
from tests.native_pipeline_harness import native_pipeline


async def _observe_native_recovery(
    *, dead=False, received=True, callback_age=0.5, start_age=15.0, elapsed=15
):
    """Observe real poll/reopen effects under synthetic PCM and hardware timing."""
    async with native_pipeline(with_runtime=True) as owner:
        assert owner._runtime.state is RuntimeState.RECORDING
        recorder = owner.audio_recorder
        stream = recorder._stream
        archive, writer = recorder._sound_file, recorder._writer_thread
        if received:
            stream.feed(np.zeros((480, 1), np.int16))
        recorder._start_monotonic = time.monotonic() - start_age
        recorder._last_callback_time = (
            time.monotonic() - callback_age if received else 0.0
        )
        if dead:
            stream.active_error = sd.PortAudioError("synthetic invalid stream pointer")
        with patch.object(
            recorder, "restart_stream", wraps=recorder.restart_stream
        ) as restart:
            owner.poll(elapsed=elapsed)
            handle = getattr(owner, "_raw_restart_pending", None)
            if handle is not None:
                deadline = time.monotonic() + 2.0
                while (
                    not handle.done
                    or owner.operation_token(handle.operation_id) is not None
                ):
                    assert time.monotonic() < deadline, (
                        "Native raw restart did not finish"
                    )
                    await asyncio.sleep(0.005)
                outcome = handle.wait(timeout=0)
                assert outcome.ok and outcome.kind is OperationKind.RAW_DEVICE_RESTART
                assert stream.closed
                assert recorder._stream is not stream and recorder._stream.active
            else:
                assert recorder._stream is stream and not stream.closed
            assert recorder._sound_file is archive and not archive.closed
            assert recorder._writer_thread is writer and writer.is_alive()
        return restart


async def test_check_device_loss_stream_dead_restarts_despite_sub_threshold_staleness():
    """Invalid pointers restart even with a proven callback and healthy gap."""
    restart = await _observe_native_recovery(dead=True, callback_age=0.5)
    restart.assert_called_once()


async def test_check_device_loss_stream_dead_bypasses_cold_start_grace():
    """Invalid pointers restart inside the recorder's never-proven-alive grace."""
    restart = await _observe_native_recovery(dead=True, received=False, start_age=0.0)
    restart.assert_called_once()


async def test_check_device_loss_stream_not_dead_healthy_path_unchanged():
    """A valid pointer and healthy callback gap must not trigger reopen."""
    restart = await _observe_native_recovery(callback_age=0.5)
    restart.assert_not_called()


async def test_check_device_loss_stream_not_dead_staleness_path_preserved():
    """Valid-pointer callback staleness beyond the original threshold recovers."""
    restart = await _observe_native_recovery(callback_age=5.0)
    restart.assert_called_once()


# ---------------------------------------------------------------------------
# #34 fast-detect: AudioRecorder.is_stream_dead property itself
#
# tests/test_recorder.py is AudioRecorder's usual home, but this change's
# file-scope constraint keeps everything in this file instead.
# ---------------------------------------------------------------------------


class _StreamStub:
    """Stand-in for sd.InputStream: controls what .active does on access."""

    def __init__(
        self, *, active: bool = False, raises: Exception | None = None
    ) -> None:
        self._active = active
        self._raises = raises

    @property
    def active(self) -> bool:
        if self._raises is not None:
            raise self._raises
        return self._active


def test_is_stream_dead_false_when_never_started(tmp_path: Path) -> None:
    """No stream yet (_stream is None) is 'not started', not 'invalid' --
    the caller's existing None-handling owns that case."""
    recorder = AudioRecorder(tmp_path / "audio.wav")
    assert recorder.is_stream_dead is False


def test_is_stream_dead_false_when_active_answers_without_raising(
    tmp_path: Path,
) -> None:
    """A healthy (or merely slow-but-alive) stream's .active answers True
    without raising -- not dead."""
    recorder = AudioRecorder(tmp_path / "audio.wav")
    recorder._stream = _StreamStub(active=True)
    assert recorder.is_stream_dead is False


def test_is_stream_dead_true_when_active_raises_portaudioerror(
    tmp_path: Path,
) -> None:
    """The fast-detect signal itself: a PortAudio reinit leaves the stream
    pointer invalid, so probing .active raises PortAudioError."""
    recorder = AudioRecorder(tmp_path / "audio.wav")
    recorder._stream = _StreamStub(
        raises=sd.PortAudioError("[PaErrorCode -9988] Invalid stream pointer")
    )
    assert recorder.is_stream_dead is True


def test_is_stream_dead_does_not_swallow_other_exceptions(tmp_path: Path) -> None:
    """Only sd.PortAudioError is caught -- any other exception from .active
    is a real bug and must propagate, not be silently treated as 'dead'."""
    recorder = AudioRecorder(tmp_path / "audio.wav")
    recorder._stream = _StreamStub(raises=RuntimeError("boom"))
    with pytest.raises(RuntimeError):
        _ = recorder.is_stream_dead


# ---------------------------------------------------------------------------
# #37 fast-detect: AudioRecorder.is_stream_active property itself
#
# Complement of is_stream_dead above -- covers the VALID-pointer case
# (.active answers without raising) rather than the invalid-pointer/raise
# case. Same _StreamStub, same file-scope constraint as #34's property tests.
# ---------------------------------------------------------------------------


def test_is_stream_active_false_when_never_started(tmp_path: Path) -> None:
    """No stream yet (_stream is None) reports not-active, not 'dead'."""
    recorder = AudioRecorder(tmp_path / "audio.wav")
    assert recorder.is_stream_active is False


def test_is_stream_active_true_on_a_mock_active_stream(tmp_path: Path) -> None:
    """A stream whose .active answers True without raising is active."""
    recorder = AudioRecorder(tmp_path / "audio.wav")
    recorder._stream = _StreamStub(active=True)
    assert recorder.is_stream_active is True


def test_is_stream_active_false_when_active_answers_false(tmp_path: Path) -> None:
    """.active answering False without raising is reported verbatim."""
    recorder = AudioRecorder(tmp_path / "audio.wav")
    recorder._stream = _StreamStub(active=False)
    assert recorder.is_stream_active is False


def test_is_stream_active_false_when_active_raises_portaudioerror(
    tmp_path: Path,
) -> None:
    """The raise case is is_stream_dead's job to report, not this one's --
    is_stream_active swallows the same PortAudioError and reports False."""
    recorder = AudioRecorder(tmp_path / "audio.wav")
    recorder._stream = _StreamStub(
        raises=sd.PortAudioError("[PaErrorCode -9988] Invalid stream pointer")
    )
    assert recorder.is_stream_active is False


# #37: valid-pointer callback stalls remain distinct from invalid-pointer loss.


async def test_check_device_loss_callback_stalled_restarts_past_stall_threshold():
    """An active stream with a 1.5s callback gap recovers before slow staleness."""
    restart = await _observe_native_recovery(callback_age=1.5)
    restart.assert_called_once()


async def test_check_device_loss_callback_stalled_not_misclassified_below_threshold():
    """A healthy callback gap below 1.0s must not be misclassified."""
    restart = await _observe_native_recovery(callback_age=0.5)
    restart.assert_not_called()


async def test_check_device_loss_callback_stalled_suppressed_during_warm_up():
    """Recorder age, independent of session elapsed, fences callback stalls."""
    restart = await _observe_native_recovery(callback_age=5.0, start_age=9.0, elapsed=5)
    restart.assert_not_called()


async def test_check_device_loss_stream_dead_still_restarts_alongside_callback_stalled():  # noqa: E501
    """Typed invalid pointers recover independently of callback-stall evidence."""
    restart = await _observe_native_recovery(dead=True, callback_age=0.1)
    restart.assert_called_once()
