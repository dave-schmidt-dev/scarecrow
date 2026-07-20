"""Unit tests for scarecrow.aec_capture.EchoCancelledCapture (Stage C, 3.2).

No real hardware/livekit -- everything is faked:
- ``create_mic_tap_aggregate`` -> a fake ``MicTapHandle``.
- ``sounddevice.InputStream`` -> a fake stream that lets the test invoke the
  captured callback directly with synthetic blocks (mirrors
  tests/test_recorder.py's ``mock_sd`` fixture pattern).
- ``livekit.rtc`` -> a fake ``AudioProcessingModule``/``AudioFrame`` that
  records what it's given instead of running real AEC3.

Covers the 10ms-frame guard, far-before-near call ordering, the ChunkBuffer
drain contract, pause/resume liveness (PM-6), and the INV-4 graceful-degrade
paths (missing livekit, aggregate construction failure).
"""

from __future__ import annotations

import sys
import types
from unittest.mock import MagicMock

import numpy as np
import pytest

from scarecrow.aec_capture import FRAME_SAMPLES, EchoCancelledCapture
from scarecrow.audio_tap import MicTapHandle
from scarecrow.config import Config

MIC_CHANNELS = 1
TAP_CHANNELS = 2
TOTAL_CHANNELS = MIC_CHANNELS + TAP_CHANNELS


def _fake_handle() -> MicTapHandle:
    return MicTapHandle(
        tap_id=1,
        tap_uuid="fake-tap-uuid",
        aggregate_id=2,
        aggregate_uid="com.scarecrow.mictap-fake",
        aggregate_name="Scarecrow MicTap fake",
        device_index=99,
        mic_uid="BuiltInMicrophoneDevice",
        mic_channels=MIC_CHANNELS,
        tap_channels=TAP_CHANNELS,
    )


class FakeAudioFrame:
    """Fake livekit.rtc.AudioFrame -- mutable .data, records shape params."""

    def __init__(
        self, data: bytes, sample_rate: int, num_channels: int, samples_per_channel: int
    ) -> None:
        self.data = data
        self.sample_rate = sample_rate
        self.num_channels = num_channels
        self.samples_per_channel = samples_per_channel


class FakeAPM:
    """Fake livekit.rtc.AudioProcessingModule.

    Records call order (far reverse-stream vs near stream) and every
    frame's sample count, for the far-before-near and 10ms-guard
    assertions. process_stream leaves near_frame.data unchanged -- a
    pass-through "cleaned" signal exercises the drain/ChunkBuffer path
    without needing a real AEC3 transform.
    """

    def __init__(self, *, echo_cancellation: bool = True) -> None:
        self.echo_cancellation = echo_cancellation
        self.calls: list[str] = []
        self.frame_sample_counts: list[int] = []

    def process_reverse_stream(self, frame: FakeAudioFrame) -> None:
        self.calls.append("reverse")
        self.frame_sample_counts.append(frame.samples_per_channel)

    def process_stream(self, frame: FakeAudioFrame) -> None:
        self.calls.append("stream")
        self.frame_sample_counts.append(frame.samples_per_channel)


class FakeInputStream:
    """Fake sounddevice.InputStream -- records kwargs, no real device I/O."""

    def __init__(self, **kwargs) -> None:
        self.kwargs = kwargs
        self.started = False
        self.closed = False

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.started = False

    def close(self) -> None:
        self.closed = True


@pytest.fixture()
def aec_env(monkeypatch: pytest.MonkeyPatch):
    """Install fake livekit + sounddevice, and a fake aggregate builder."""
    apm_holder: list[FakeAPM] = []

    fake_rtc = types.ModuleType("livekit.rtc")
    fake_rtc.AudioFrame = FakeAudioFrame

    def _make_apm(*, echo_cancellation: bool = True) -> FakeAPM:
        apm = FakeAPM(echo_cancellation=echo_cancellation)
        apm_holder.append(apm)
        return apm

    fake_rtc.AudioProcessingModule = _make_apm
    fake_livekit = types.ModuleType("livekit")
    fake_livekit.rtc = fake_rtc
    monkeypatch.setitem(sys.modules, "livekit", fake_livekit)
    monkeypatch.setitem(sys.modules, "livekit.rtc", fake_rtc)

    fake_sd = MagicMock()
    fake_sd.InputStream.side_effect = lambda **kwargs: FakeInputStream(**kwargs)
    monkeypatch.setitem(sys.modules, "sounddevice", fake_sd)

    handle = _fake_handle()
    monkeypatch.setattr(
        "scarecrow.aec_capture.create_mic_tap_aggregate", lambda mic_uid: handle
    )
    destroyed: list[MicTapHandle] = []
    monkeypatch.setattr(
        "scarecrow.aec_capture.destroy_mic_tap_aggregate",
        lambda h: destroyed.append(h),
    )

    return {
        "handle": handle,
        "fake_sd": fake_sd,
        "apm_holder": apm_holder,
        "destroyed": destroyed,
    }


def _get_callback(fake_sd: MagicMock):
    _, kwargs = fake_sd.InputStream.call_args
    return kwargs["callback"]


def _drain_queue(cap: EchoCancelledCapture) -> None:
    """Block until every queued (mic, far) pair has been processed."""
    if cap._queue is not None:
        cap._queue.join()


def _push_random_block(callback, n_samples: int, seed: int) -> None:
    rng = np.random.default_rng(seed)
    indata = rng.uniform(-0.1, 0.1, size=(n_samples, TOTAL_CHANNELS)).astype(np.float32)
    callback(indata, n_samples, None, None)


# ---------------------------------------------------------------------------
# start() / stop() lifecycle
# ---------------------------------------------------------------------------


def test_start_builds_apm_and_opens_stream(aec_env) -> None:
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()

    assert cap.is_alive
    assert len(aec_env["apm_holder"]) == 1
    aec_env["fake_sd"].InputStream.assert_called_once()
    cap.stop()


def test_stop_destroys_aggregate(aec_env) -> None:
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    cap.stop()

    assert aec_env["destroyed"] == [aec_env["handle"]]
    assert cap.is_alive is False


def test_start_is_idempotent(aec_env) -> None:
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    cap.start()

    assert aec_env["fake_sd"].InputStream.call_count == 1
    cap.stop()


def test_stop_without_start_is_safe() -> None:
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.stop()  # must not raise


# ---------------------------------------------------------------------------
# 10ms-frame guard + far-before-near ordering
# ---------------------------------------------------------------------------


def test_frames_are_always_exactly_10ms(aec_env) -> None:
    """1024-sample @48k blocks don't divide evenly into 160-sample @16k
    frames -- assert every frame reaching the fake APM is exactly 160."""
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    callback = _get_callback(aec_env["fake_sd"])

    for i in range(30):
        _push_random_block(callback, 1024, seed=i)
    _drain_queue(cap)

    apm = aec_env["apm_holder"][0]
    assert apm.frame_sample_counts, "no frames reached the fake APM"
    assert all(n == FRAME_SAMPLES for n in apm.frame_sample_counts)
    cap.stop()


def test_reverse_stream_called_before_stream_each_frame(aec_env) -> None:
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    callback = _get_callback(aec_env["fake_sd"])

    _push_random_block(callback, 4096, seed=1)
    _drain_queue(cap)

    apm = aec_env["apm_holder"][0]
    assert apm.calls, "no frames processed"
    assert len(apm.calls) % 2 == 0
    for i in range(0, len(apm.calls), 2):
        assert apm.calls[i] == "reverse"
        assert apm.calls[i + 1] == "stream"
    cap.stop()


# ---------------------------------------------------------------------------
# drain contract (ChunkBuffer)
# ---------------------------------------------------------------------------


def test_drained_audio_is_float32_at_stt_rate(aec_env) -> None:
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    callback = _get_callback(aec_env["fake_sd"])

    rng = np.random.default_rng(2)
    full = rng.uniform(-0.2, 0.2, size=(48000, TOTAL_CHANNELS)).astype(np.float32)
    for start in range(0, 48000, 1024):
        block = full[start : start + 1024]
        callback(block, len(block), None, None)
    _drain_queue(cap)

    audio = cap.drain_buffer()
    assert audio is not None
    assert audio.dtype == np.float32
    assert len(audio) == pytest.approx(16000, rel=0.05)
    cap.stop()


def test_drain_buffer_empties_after_drain(aec_env) -> None:
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    callback = _get_callback(aec_env["fake_sd"])

    _push_random_block(callback, 4096, seed=3)
    _drain_queue(cap)

    first = cap.drain_buffer()
    assert first is not None
    second = cap.drain_buffer()
    assert second is None
    cap.stop()


def test_drain_to_silence_uses_cfg_defaults(aec_env) -> None:
    """drain_to_silence with no overrides should not raise and should honor
    the VAD_MAX_BUFFER_SECONDS hard-drain when fed enough continuous audio."""
    cfg = Config(SAMPLE_RATE=16000, VAD_MAX_BUFFER_SECONDS=1)
    cap = EchoCancelledCapture(cfg=cfg)
    cap.start()
    callback = _get_callback(aec_env["fake_sd"])

    rng = np.random.default_rng(4)
    # Loud (non-silent) content fed continuously past the 1s hard-drain cap.
    full = (rng.uniform(-1.0, 1.0, size=(96000, TOTAL_CHANNELS)) * 0.5).astype(
        np.float32
    )
    for start in range(0, 96000, 1024):
        block = full[start : start + 1024]
        callback(block, len(block), None, None)
    _drain_queue(cap)

    result = cap.drain_to_silence()
    assert result is not None
    audio, energies = result
    assert len(audio) > 0
    assert isinstance(energies, list)
    cap.stop()


# ---------------------------------------------------------------------------
# pause/resume (PM-6)
# ---------------------------------------------------------------------------


def test_pause_stops_buffering_but_stays_alive(aec_env) -> None:
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    callback = _get_callback(aec_env["fake_sd"])

    cap.pause()
    _push_random_block(callback, 4096, seed=5)
    _drain_queue(cap)

    assert cap.buffer_seconds == 0.0
    assert cap.is_alive is True  # stream/aggregate untouched
    cap.stop()


def test_resume_after_pause_buffers_again(aec_env) -> None:
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    callback = _get_callback(aec_env["fake_sd"])

    cap.pause()
    cap.resume()
    _push_random_block(callback, 4096, seed=6)
    _drain_queue(cap)

    assert cap.buffer_seconds > 0.0
    cap.stop()


def test_pause_does_not_stop_or_close_stream(aec_env) -> None:
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    stream = cap._stream

    cap.pause()

    assert stream.started is True
    assert stream.closed is False
    cap.stop()


# ---------------------------------------------------------------------------
# INV-4: graceful degrade
# ---------------------------------------------------------------------------


def test_livekit_import_error_degrades_gracefully(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "livekit", None)  # forces ImportError
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))

    cap.start()  # must not raise

    assert cap.is_alive is False
    assert cap.drain_buffer() is None
    assert cap.drain_to_silence() is None
    cap.stop()  # must not raise either


def test_aggregate_none_degrades_gracefully(
    aec_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "scarecrow.aec_capture.create_mic_tap_aggregate", lambda mic_uid: None
    )
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))

    cap.start()

    assert cap.is_alive is False
    assert cap.drain_buffer() is None
    assert cap.drain_to_silence() is None
    assert aec_env["fake_sd"].InputStream.call_count == 0
    cap.stop()


def test_stream_start_failure_falls_back(aec_env) -> None:
    """A stream-open failure must tear down the aggregate + processing
    thread and leave the capture dead, without raising."""

    class ExplodingStream(FakeInputStream):
        def start(self) -> None:
            raise RuntimeError("device gone")

    aec_env["fake_sd"].InputStream.side_effect = lambda **kwargs: ExplodingStream(
        **kwargs
    )
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))

    cap.start()  # must not raise

    assert cap.is_alive is False
    assert cap.drain_buffer() is None
    assert aec_env["destroyed"] == [aec_env["handle"]]
