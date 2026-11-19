"""Tests for stream suspend and resume on EchoCancelledCapture (Task 1.1)."""

from __future__ import annotations

import time
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from scarecrow.aec_capture import (
    STALENESS_THRESHOLD_SECONDS,
    EchoCancelledCapture,
)
from scarecrow.config import Config
from tests._aec_capture_support import (
    TOTAL_CHANNELS,
    _get_callback,
)
from tests._aec_capture_support import (
    aec_env as aec_env,
)


def test_done_when_suspend_stream_stop_1_close_0_and_resume_start_2(
    aec_env,
) -> None:
    """Done-when: After suspend_stream(), fake stream stop count equals 1, close

    count equals 0, is_suspended returns true; after resume_stream(), start count
    equals 2, is_suspended returns false.
    """
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    stream = cap._stream
    assert stream is not None
    assert stream.start_count == 1
    assert stream.stop_count == 0
    assert stream.close_count == 0
    assert cap.is_suspended is False

    assert cap.suspend_stream() is True
    assert stream.stop_count == 1
    assert stream.close_count == 0
    assert cap.is_suspended is True

    assert cap.resume_stream() is True
    assert cap._stream is stream
    assert stream.start_count == 2
    assert cap.is_suspended is False
    cap.stop()


def test_done_when_suspended_longer_than_staleness_threshold_alive_and_zero_seconds(
    aec_env,
) -> None:
    """Done-when: A capture suspended for longer than STALENESS_THRESHOLD_SECONDS

    reports is_alive true and seconds_since_last_callback equals 0.0.
    """
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    callback = _get_callback(aec_env["fake_sd"])
    block = np.zeros((480, TOTAL_CHANNELS), dtype=np.float32)
    callback(block, 480, None, None)
    assert cap.is_alive is True

    assert cap.suspend_stream() is True
    now = time.monotonic()
    with patch(
        "time.monotonic",
        return_value=now + STALENESS_THRESHOLD_SECONDS + 10.0,
    ):
        assert cap.seconds_since_last_callback == 0.0
        assert cap.is_alive is True
    cap.stop()


def test_resume_without_callback_reads_as_fresh_start_until_first_callback(
    aec_env,
) -> None:
    """A resumed stream reports no callback yet and stays alive until one lands.

    Measured on hardware 2026-11-19: after stop and start the aggregate
    delivers no callbacks until system audio plays. The capture must then read
    like a cold start (alive, no callback) so the owner uses the raw
    microphone, not like a warmed-up capture that stalled.
    """
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    callback = _get_callback(aec_env["fake_sd"])
    block = np.zeros((480, TOTAL_CHANNELS), dtype=np.float32)
    callback(block, 480, None, None)
    assert cap.has_received_callback is True

    assert cap.suspend_stream() is True
    assert cap.resume_stream() is True

    assert cap.has_received_callback is False
    assert cap.is_alive is True
    now = time.monotonic()
    with patch(
        "time.monotonic",
        return_value=now + STALENESS_THRESHOLD_SECONDS + 60.0,
    ):
        assert cap.seconds_since_last_callback == 0.0
        assert cap.is_alive is True

    callback(block, 480, None, None)
    assert cap.has_received_callback is True
    assert cap.is_alive is True
    with patch(
        "time.monotonic",
        return_value=time.monotonic() + STALENESS_THRESHOLD_SECONDS + 0.1,
    ):
        assert cap.is_alive is False
    cap.stop()


def test_done_when_stream_stop_raising_and_stopped_variations(
    aec_env,
) -> None:
    """Done-when: With the stream's stop() raising and stopped false,

    suspend_stream() returns false and is_suspended returns false; with stopped
    true it returns true; with the stopped read raising it returns false.
    """
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    stream = cap._stream
    assert stream is not None

    stream.stop = MagicMock(side_effect=RuntimeError("stop error"))

    # stopped is false
    stream.stopped = False
    assert cap.suspend_stream() is False
    assert cap.is_suspended is False

    # stopped is true
    stream.stopped = True
    assert cap.suspend_stream() is True
    assert cap.is_suspended is True

    # stopped read raises
    cap._is_suspended = False

    def _raise_stopped():
        raise RuntimeError("cannot read stopped")

    stream.stopped = _raise_stopped
    assert cap.suspend_stream() is False
    assert cap.is_suspended is False

    stream.stop = MagicMock()
    cap.stop()


def test_done_when_stream_start_raising_or_active_false_resume_false_and_dead(
    aec_env,
) -> None:
    """Done-when: With the stream's start() raising, resume_stream() returns false

    and is_alive returns false at once; with start() returning and active false,
    resume_stream() returns false.
    """
    # Case A: start() raises
    cap1 = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap1.start()
    assert cap1.suspend_stream() is True
    stream1 = cap1._stream
    assert stream1 is not None
    stream1.start = MagicMock(side_effect=RuntimeError("start error"))
    assert cap1.resume_stream() is False
    assert cap1.is_alive is False
    stream1.start = MagicMock()
    cap1.stop()

    # Case B: start() returns and active false
    cap2 = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap2.start()
    assert cap2.suspend_stream() is True
    stream2 = cap2._stream
    assert stream2 is not None
    stream2.active = False
    assert cap2.resume_stream() is False
    assert cap2.is_alive is False
    cap2.stop()


def test_done_when_resume_failed_blocks_restart_stream_and_stop_start_recovers(
    aec_env,
) -> None:
    """Done-when: With the resume-failed mark set, restart_stream() raises

    RuntimeError and the stream's close count equals 0; after stop() and a
    following start(), is_alive returns true.
    """
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    callback = _get_callback(aec_env["fake_sd"])
    block = np.zeros((480, TOTAL_CHANNELS), dtype=np.float32)
    callback(block, 480, None, None)
    assert cap.is_alive is True

    assert cap.suspend_stream() is True
    stream = cap._stream
    assert stream is not None
    stream.active = False
    assert cap.resume_stream() is False
    assert cap._resume_failed is True

    close_count_before = stream.close_count
    with pytest.raises(RuntimeError, match="resume failed"):
        cap.restart_stream()
    assert stream.close_count == close_count_before == 0

    outcome = cap.stop()
    assert outcome.ok is True
    cap.start()
    assert cap.is_alive is True
    cap.stop()


def test_done_when_stale_before_suspend_stays_dead_while_suspended_and_after_resume(
    aec_env,
) -> None:
    """Done-when: For a capture whose is_alive returned false before

    suspend_stream(), is_alive returns false while suspended and returns false
    after resume_stream().
    """
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    callback = _get_callback(aec_env["fake_sd"])
    block = np.zeros((480, TOTAL_CHANNELS), dtype=np.float32)
    callback(block, 480, None, None)

    cap._last_callback_time = time.monotonic() - (STALENESS_THRESHOLD_SECONDS + 5.0)
    assert cap.is_alive is False

    assert cap.suspend_stream() is True
    assert cap.is_alive is False

    assert cap.resume_stream() is True
    assert cap.is_alive is False
    cap.stop()


def test_done_when_mic_is_bluetooth_suspend_returns_false_and_stop_count_zero(
    aec_env,
    monkeypatch,
) -> None:
    """Done-when: With mic_is_bluetooth returning true, suspend_stream() returns

    false and the fake stream's stop count equals 0.
    """
    monkeypatch.setattr(
        "scarecrow.aec_capture.suspend.mic_is_bluetooth", lambda _uid: True
    )
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    stream = cap._stream
    assert stream is not None

    assert cap.suspend_stream() is False
    assert stream.stop_count == 0
    assert cap.is_suspended is False
    cap.stop()


def test_done_when_fake_stream_stop_invoking_callback_suspend_returns_true(
    aec_env,
) -> None:
    """Done-when: With a fake stream whose stop() invokes the capture callback

    before returning, suspend_stream() returns true.
    """
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    stream = cap._stream
    assert stream is not None
    orig_stop = stream.stop
    callback = _get_callback(aec_env["fake_sd"])

    def _stop_with_callback(ignore_errors: bool = True) -> None:
        block = np.zeros((480, TOTAL_CHANNELS), dtype=np.float32)
        callback(block, 480, None, None)
        orig_stop(ignore_errors=ignore_errors)

    stream.stop = _stop_with_callback
    assert cap.suspend_stream() is True
    assert cap.is_suspended is True
    assert cap._last_callback_time == 0.0
    cap.stop()


def test_done_when_resume_pause_flags_clear_callback_enqueues_dsp_and_far_tee(
    aec_env,
) -> None:
    """Done-when: After resume_stream() with the pause flags clear, one

    delivered callback leaves one item in the DSP queue and the far-tee list
    contains one entry.
    """
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    teed: list = []
    cap._tee_far_frames = teed.append

    assert cap.suspend_stream() is True
    assert cap.resume_stream() is True
    assert cap._mic_paused is False
    assert cap._far_paused is False

    assert cap._queue is not None
    while not cap._queue.empty():
        cap._queue.get_nowait()
    teed.clear()

    callback = _get_callback(aec_env["fake_sd"])
    block = np.full((480, TOTAL_CHANNELS), 0.1, dtype=np.float32)
    callback(block, 480, None, None)

    assert cap._queue.qsize() == 1
    assert len(teed) == 1
    cap.stop()


def test_done_when_stop_on_suspended_capture_ok_and_following_start_unsuspends(
    aec_env,
) -> None:
    """Done-when: stop() on a suspended capture returns an outcome with ok true,

    and after a following start(), is_suspended returns false.
    """
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    assert cap.suspend_stream() is True
    assert cap.is_suspended is True

    outcome = cap.stop()
    assert outcome.ok is True

    cap.start()
    assert cap.is_suspended is False
    cap.stop()


def test_done_when_both_pause_flags_set_leaves_queue_empty_and_far_tee_empty(
    aec_env,
) -> None:
    """Done-when: With both pause flags set, a delivered callback leaves the DSP

    queue empty and the far-tee list equals [].
    """
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    teed: list = []
    cap._tee_far_frames = teed.append

    assert cap._queue is not None
    while not cap._queue.empty():
        cap._queue.get_nowait()

    cap.pause(mic=True, far=True)

    callback = _get_callback(aec_env["fake_sd"])
    block = np.full((480, TOTAL_CHANNELS), 0.1, dtype=np.float32)
    callback(block, 480, None, None)

    assert cap._queue.empty() is True
    assert teed == []
    cap.stop()


def test_mic_is_bluetooth_transport_types(monkeypatch) -> None:
    """Test mic_is_bluetooth helper in _coreaudio."""
    from scarecrow import _coreaudio

    assert _coreaudio.mic_is_bluetooth(None) is False
    assert _coreaudio.mic_is_bluetooth("") is False

    # Device not found
    monkeypatch.setattr(
        _coreaudio, "devices_with_string_property", lambda *args: iter([])
    )
    assert _coreaudio.mic_is_bluetooth("UnknownMic") is False

    # Found device, Bluetooth
    monkeypatch.setattr(
        _coreaudio, "devices_with_string_property", lambda *args: iter([42])
    )
    monkeypatch.setattr(
        _coreaudio,
        "get_uint32_property",
        lambda dev, sel: _coreaudio.TRANSPORT_BLUETOOTH,
    )
    assert _coreaudio.mic_is_bluetooth("BTMic") is True

    # Found device, Bluetooth LE
    monkeypatch.setattr(
        _coreaudio,
        "get_uint32_property",
        lambda dev, sel: _coreaudio.TRANSPORT_BLUETOOTH_LE,
    )
    assert _coreaudio.mic_is_bluetooth("BLEMic") is True

    # Found device, other transport
    monkeypatch.setattr(
        _coreaudio,
        "get_uint32_property",
        lambda dev, sel: int.from_bytes(b"usb ", "big"),
    )
    assert _coreaudio.mic_is_bluetooth("USBMic") is False

    # Unreadable / None property
    monkeypatch.setattr(_coreaudio, "get_uint32_property", lambda dev, sel: None)
    assert _coreaudio.mic_is_bluetooth("FailedMic") is False
