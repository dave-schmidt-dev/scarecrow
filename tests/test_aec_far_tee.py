"""Real AEC callback to aggregate-fed system-audio writer tests."""

from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import ClassVar
from unittest.mock import patch

import numpy as np
import pytest
import soundfile as sf

from scarecrow.aec_capture import EchoCancelledCapture, FarFrameSinkHolder
from scarecrow.audio_tap import MicTapHandle
from scarecrow.config import Config
from scarecrow.sys_audio import SystemAudioCapture
from tests.native_pipeline_harness import native_pipeline

SAMPLE_RATE = 48000.0
MIC_CHANNELS = 1
TAP_CHANNELS = 2
CALLBACK_SAMPLES = 480


class _AudioFrame:
    def __init__(
        self, data: bytes, sample_rate: int, num_channels: int, samples_per_channel: int
    ) -> None:
        self.data = data
        self.sample_rate = sample_rate
        self.num_channels = num_channels
        self.samples_per_channel = samples_per_channel


class _PassThroughAPM:
    def __init__(self, *, echo_cancellation: bool) -> None:
        self.echo_cancellation = echo_cancellation

    def process_reverse_stream(self, _frame: _AudioFrame) -> None:
        return None

    def process_stream(self, _frame: _AudioFrame) -> None:
        return None


class _FakeInputStream:
    instances: ClassVar[list[_FakeInputStream]] = []

    def __init__(self, **kwargs) -> None:
        self.callback = kwargs["callback"]
        self.kwargs = kwargs
        self.started = False
        self.closed = False
        self.instances.append(self)

    def start(self) -> None:
        self.started = True

    def stop(self) -> None:
        self.started = False

    def close(self) -> None:
        self.closed = True


def _handle() -> MicTapHandle:
    return MicTapHandle(
        tap_id=1,
        tap_uuid="test-tap",
        aggregate_id=2,
        aggregate_uid="com.scarecrow.test-aggregate",
        aggregate_name="Scarecrow test aggregate",
        device_index=7,
        mic_uid="test-mic",
        mic_channels=MIC_CHANNELS,
        tap_channels=TAP_CHANNELS,
        sample_rate=SAMPLE_RATE,
    )


@pytest.fixture()
def real_capture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Use real capture/writer classes with only the device boundary faked."""
    _FakeInputStream.instances.clear()
    fake_sd = types.ModuleType("sounddevice")
    fake_sd.InputStream = _FakeInputStream
    monkeypatch.setitem(sys.modules, "sounddevice", fake_sd)

    fake_rtc = types.ModuleType("livekit.rtc")
    fake_rtc.AudioFrame = _AudioFrame
    fake_rtc.AudioProcessingModule = _PassThroughAPM
    fake_livekit = types.ModuleType("livekit")
    fake_livekit.rtc = fake_rtc
    monkeypatch.setitem(sys.modules, "livekit", fake_livekit)
    monkeypatch.setitem(sys.modules, "livekit.rtc", fake_rtc)

    handle = _handle()
    monkeypatch.setattr(
        "scarecrow.aec_capture.capture.create_mic_tap_aggregate", lambda _uid: handle
    )
    monkeypatch.setattr(
        "scarecrow.aec_capture.capture.destroy_mic_tap_aggregate", lambda _handle: None
    )

    output_path = tmp_path / "audio_sys.flac"
    sys_capture = SystemAudioCapture(output_path, sample_rate=int(SAMPLE_RATE))
    sys_capture.start()
    holder = FarFrameSinkHolder(required=True)
    holder.target = sys_capture.ingest_frames
    aec = EchoCancelledCapture(
        cfg=Config(SAMPLE_RATE=16000),
        mic_tap_handle=handle,
        far_sink_holder=holder,
    )
    aec.start()

    try:
        yield {
            "aec": aec,
            "sys": sys_capture,
            "path": output_path,
            "stream": _FakeInputStream.instances[-1],
        }
    finally:
        aec.stop()
        sys_capture.stop()


def _block(seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return rng.uniform(-0.25, 0.25, (CALLBACK_SAMPLES, 3)).astype(np.float32)


def _push(harness, seed: int) -> None:
    harness["stream"].callback(_block(seed), CALLBACK_SAMPLES, None, None)
    harness["aec"]._queue.join()


def _finish(harness) -> tuple[np.ndarray, np.ndarray]:
    harness["aec"].stop()
    harness["sys"].stop()
    mic = harness["aec"].drain_buffer()
    far, _ = sf.read(harness["path"], dtype="float32")
    return np.asarray(mic if mic is not None else [], dtype=np.float32), np.asarray(
        far, dtype=np.float32
    )


def test_mic_mute_still_writes_far(real_capture) -> None:
    real_capture["aec"].pause(mic=True, far=False)
    _push(real_capture, 1)

    mic, far = _finish(real_capture)

    assert mic.size == 0
    assert far.size == CALLBACK_SAMPLES
    assert np.max(np.abs(far)) > 0.01


def test_sys_mute_stops_far_only(real_capture) -> None:
    _push(real_capture, 2)
    real_capture["aec"].pause(mic=False, far=True)
    _push(real_capture, 3)

    mic, far = _finish(real_capture)

    assert mic.size > 0
    assert far.size == CALLBACK_SAMPLES


def test_global_pause_stops_both(real_capture) -> None:
    _push(real_capture, 4)
    real_capture["aec"].pause()
    _push(real_capture, 5)

    mic, far = _finish(real_capture)

    assert mic.size > 0
    assert far.size == CALLBACK_SAMPLES


def test_resume_after_pause_with_mic_muted_keeps_far_open(real_capture) -> None:
    _push(real_capture, 6)
    real_capture["aec"].pause()
    real_capture["aec"].resume(mic=False, far=True)
    _push(real_capture, 7)

    mic, far = _finish(real_capture)

    assert mic.size == CALLBACK_SAMPLES * 16000 // int(SAMPLE_RATE)
    assert far.size == CALLBACK_SAMPLES * 2


async def test_native_holder_target_is_mutated_for_fresh_aec() -> None:
    async with native_pipeline(sys_audio=True) as owner:
        holder = owner.resource_view.aggregate
        first = owner.sys_capture
        assert holder.target == first.ingest_frames

        # Production rotation must retarget the existing holder, not replace it.
        owner._rotate_segment_transaction(elapsed=30)
        second = owner.sys_capture
        assert second is not None and second is not first
        assert owner.resource_view.aggregate is holder
        assert holder.target == second.ingest_frames
        assert first.is_durably_closed

        # Observe the native constructor without replacing its implementation.
        with patch.object(owner, "_aec_factory", wraps=owner._aec_factory) as aec_cls:
            fresh = owner._make_aec(owner.aec_capture._handle)
            try:
                assert aec_cls.call_args.kwargs["far_sink_holder"] is holder
                assert fresh._far_sink_holder is holder
            finally:
                fresh.stop()
