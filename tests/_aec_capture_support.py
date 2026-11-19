"""Shared helpers and fixtures for the test_aec_capture_* test modules."""

from __future__ import annotations

import sys
import types
from unittest.mock import MagicMock

import numpy as np
import pytest

from scarecrow.aec_capture import (
    EchoCancelledCapture,
)
from scarecrow.audio_tap import MicTapHandle

MIC_CHANNELS = 1
TAP_CHANNELS = 2
TOTAL_CHANNELS = MIC_CHANNELS + TAP_CHANNELS


def _fake_handle(*, sample_rate: float = 48000.0) -> MicTapHandle:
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
        sample_rate=sample_rate,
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
        self.start_count = 0
        self.stop_count = 0
        self.close_count = 0
        self._active: bool | None = None
        self._stopped: bool | None = None

    @property
    def active(self) -> bool:
        if callable(self._active):
            return self._active()
        if self._active is not None:
            return self._active
        return self.started and not self.closed

    @active.setter
    def active(self, value) -> None:
        self._active = value

    @property
    def stopped(self) -> bool:
        if callable(self._stopped):
            return self._stopped()
        if self._stopped is not None:
            return self._stopped
        return not self.started

    @stopped.setter
    def stopped(self, value) -> None:
        self._stopped = value

    def start(self) -> None:
        self.started = True
        self.start_count += 1

    def stop(self, ignore_errors: bool = True) -> None:
        self.started = False
        self.stop_count += 1

    def close(self) -> None:
        self.closed = True
        self.close_count += 1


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
    created: list[str] = []

    def _create(mic_uid: str) -> MicTapHandle:
        created.append(mic_uid)
        return handle

    monkeypatch.setattr(
        "scarecrow.aec_capture.capture.create_mic_tap_aggregate", _create
    )
    destroyed: list[MicTapHandle] = []
    monkeypatch.setattr(
        "scarecrow.aec_capture.capture.destroy_mic_tap_aggregate",
        lambda h: destroyed.append(h),
    )
    monkeypatch.setattr(
        "scarecrow.aec_capture.suspend.mic_is_bluetooth", lambda _uid: False
    )

    return {
        "handle": handle,
        "fake_sd": fake_sd,
        "apm_holder": apm_holder,
        "destroyed": destroyed,
        "created": created,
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
