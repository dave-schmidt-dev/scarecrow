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

import logging
import queue
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pytest

from scarecrow.aec_capture import (
    APM_SAMPLE_RATE,
    FRAME_SAMPLES,
    EchoCancelledCapture,
    FarFrameSinkHolder,
)
from scarecrow.audio_tap import MicTapHandle
from scarecrow.config import Config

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


def test_start_uses_mic_tap_handle_sample_rate(aec_env) -> None:
    """The stream follows the rate carried by the startup aggregate handle."""
    handle = _fake_handle(sample_rate=48000.0)
    aec_env["handle"] = handle
    aec_env["created"].clear()
    aec_env["fake_sd"].InputStream.reset_mock()
    aec_env["fake_sd"].InputStream.side_effect = lambda **kwargs: FakeInputStream(
        **kwargs
    )
    monkeypatch_handle = handle

    def _create(_mic_uid: str) -> MicTapHandle:
        return monkeypatch_handle

    # Replace the fixture's factory result with the startup handle shape.
    import scarecrow.aec_capture as aec_module

    original = aec_module.create_mic_tap_aggregate
    aec_module.create_mic_tap_aggregate = _create
    try:
        cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
        cap.start()
        _, kwargs = aec_env["fake_sd"].InputStream.call_args
        assert kwargs["samplerate"] == 48000.0
        assert cap._near_resampler._ratio == pytest.approx(48000 / APM_SAMPLE_RATE)
        cap.stop()
    finally:
        aec_module.create_mic_tap_aggregate = original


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
# Preset mic_tap_handle — startup pre-build path (2026-07-22 sys-audio-silence
# fix). ScarecrowApp/__main__ builds the mic+tap aggregate BEFORE any
# sounddevice stream opens and hands it in here, so start() must use it
# as-is rather than calling create_mic_tap_aggregate() itself — that call's
# own PortAudio re-init can silently kill other already-open streams
# (raw mic, system tap) once a session is underway.
# ---------------------------------------------------------------------------


def _preset_handle() -> MicTapHandle:
    return MicTapHandle(
        tap_id=10,
        tap_uuid="preset-tap-uuid",
        aggregate_id=20,
        aggregate_uid="com.scarecrow.mictap-preset",
        aggregate_name="Scarecrow MicTap preset",
        device_index=7,
        mic_uid="BuiltInMicrophoneDevice",
        mic_channels=MIC_CHANNELS,
        tap_channels=TAP_CHANNELS,
    )


def test_start_with_preset_handle_skips_create_mic_tap_aggregate(aec_env) -> None:
    preset = _preset_handle()
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000), mic_tap_handle=preset)

    cap.start()

    assert aec_env["created"] == [], "create_mic_tap_aggregate must not be called"
    assert cap.is_alive
    _, kwargs = aec_env["fake_sd"].InputStream.call_args
    assert kwargs["device"] == preset.device_index
    cap.stop()


def test_start_with_preset_handle_consumes_it_once(aec_env) -> None:
    """The preset handle is one-shot: start() clears it after use so nothing
    downstream can accidentally reuse an already-consumed handle."""
    preset = _preset_handle()
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000), mic_tap_handle=preset)

    cap.start()

    assert cap._preset_handle is None
    cap.stop()


def test_stop_destroys_preset_handle(aec_env) -> None:
    preset = _preset_handle()
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000), mic_tap_handle=preset)
    cap.start()

    cap.stop()

    assert aec_env["destroyed"] == [preset]


def test_detach_transfers_live_handle_without_destroying_aggregate(aec_env) -> None:
    """Tier-2 recovery closes AEC processing but transfers its aggregate."""
    preset = _preset_handle()
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000), mic_tap_handle=preset)

    cap.start()
    transferred = cap.detach_mic_tap_handle()

    assert transferred is preset
    assert cap._handle is None
    assert cap._stream is None
    cap.stop()
    assert aec_env["destroyed"] == []


def test_detach_keeps_handle_owned_when_stream_close_fails(aec_env) -> None:
    """A failed handoff cannot leave two owners on one live aggregate."""
    preset = _preset_handle()
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000), mic_tap_handle=preset)
    cap.start()
    stream = cap._stream
    assert stream is not None

    def _fail_stop() -> None:
        raise RuntimeError("stream stop failed")

    stream.stop = _fail_stop

    with pytest.raises(RuntimeError, match="stream stop failed"):
        cap.detach_mic_tap_handle()

    assert cap._handle is preset
    assert cap._stream is stream
    assert aec_env["destroyed"] == []
    cap.stop()


def test_no_preset_handle_falls_back_to_create_mic_tap_aggregate(aec_env) -> None:
    """No preset given (direct/test construction) — start() builds its own
    aggregate."""
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))

    cap.start()

    assert aec_env["created"] == [cap._mic_uid]
    cap.stop()


# ---------------------------------------------------------------------------
# has_received_callback — cold-start / masked-liveness primitive
# ---------------------------------------------------------------------------


def test_has_received_callback_false_until_first_callback(aec_env) -> None:
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()

    assert cap.has_received_callback is False

    callback = _get_callback(aec_env["fake_sd"])
    _push_random_block(callback, 4096, seed=1)

    assert cap.has_received_callback is True
    cap.stop()


def test_has_received_callback_false_before_start() -> None:
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    assert cap.has_received_callback is False


# ---------------------------------------------------------------------------
# restart_stream() — lightweight in-place recovery (tier 1)
#
# Root-cause regression guard for the 2026-07-22 mid-session AEC recovery
# postmortem: the first fix attempt (8ea48bd, reverted c1b65b3) always did a
# full aggregate rebuild (destroy_mic_tap_aggregate -> create_mic_tap_aggregate)
# to recover a dead capture, which churned the SAME physical mic sub-device
# the raw AudioRecorder has open on its own stream and triggered a
# self-sustaining recovery feedback loop between the two watchdogs.
# restart_stream() must reopen ONLY this capture's own audio stream against
# the aggregate that already exists -- never touching
# create_mic_tap_aggregate/destroy_mic_tap_aggregate.
# ---------------------------------------------------------------------------


def test_restart_stream_never_touches_the_aggregate(aec_env) -> None:
    """The critical negative control: restart_stream() must NOT rebuild the
    CoreAudio aggregate.

    Without a correct restart_stream() (e.g. if it fell back to
    destroy_mic_tap_aggregate + create_mic_tap_aggregate like the reverted
    fix's full rebuild did), ``destroyed`` and ``created`` would each show a
    second entry here -- that churn is exactly the confirmed feedback-loop
    trigger this fix exists to avoid.
    """
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    assert len(aec_env["created"]) == 1

    cap.restart_stream()

    assert aec_env["created"] == [cap._mic_uid], "aggregate was recreated"
    assert aec_env["destroyed"] == [], "aggregate was torn down"
    cap.stop()


def test_restart_stream_opens_a_new_stream_on_same_device(aec_env) -> None:
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    old_stream = cap._stream

    cap.restart_stream()

    assert aec_env["fake_sd"].InputStream.call_count == 2
    _, kwargs = aec_env["fake_sd"].InputStream.call_args
    assert kwargs["device"] == aec_env["handle"].device_index
    assert old_stream.started is False
    assert old_stream.closed is True
    assert cap._stream is not old_stream
    assert cap._stream.started is True
    cap.stop()


def test_restart_stream_resets_first_callback_received(aec_env) -> None:
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    callback = _get_callback(aec_env["fake_sd"])
    _push_random_block(callback, 4096, seed=2)
    assert cap.has_received_callback is True

    cap.restart_stream()

    assert cap.has_received_callback is False
    new_callback = _get_callback(aec_env["fake_sd"])
    _push_random_block(new_callback, 4096, seed=3)
    assert cap.has_received_callback is True
    cap.stop()


def test_restart_stream_is_alive_immediately_after(aec_env) -> None:
    """A fresh restart must read alive right away (a real, non-zero
    timestamp), not stale -- mirrors AudioRecorder.restart_stream()."""
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()

    cap.restart_stream()

    assert cap.is_alive is True
    cap.stop()


def test_restart_stream_without_prior_start_raises(aec_env) -> None:
    """No aggregate to reopen against -- the caller must fall back to a full
    rebuild instead (see ScarecrowApp._recover_aec_if_dead tier 2)."""
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))

    with pytest.raises(RuntimeError):
        cap.restart_stream()

    assert aec_env["fake_sd"].InputStream.call_count == 0


def test_restart_stream_after_stop_raises(aec_env) -> None:
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    cap.stop()

    with pytest.raises(RuntimeError):
        cap.restart_stream()


def test_restart_stream_start_failure_leaves_stream_assigned_for_cleanup(
    aec_env,
) -> None:
    """A ``stream.start()`` failure must not orphan the constructed stream.

    Regression guard: ``self._stream`` must be assigned BEFORE ``start()`` is
    called so a raise there still leaves a reference a later ``stop()`` can
    close -- without this ordering, the constructed (unstarted) PortAudio
    stream would be lost in a local variable with nothing to close it.
    """

    class ExplodingOnStart(FakeInputStream):
        def start(self) -> None:
            raise RuntimeError("device gone")

    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()

    aec_env["fake_sd"].InputStream.side_effect = lambda **kwargs: ExplodingOnStart(
        **kwargs
    )
    with pytest.raises(RuntimeError):
        cap.restart_stream()

    assert cap._stream is not None, "constructed stream was not retained"
    # is_alive itself is masked True here (seconds_since_last_callback's 0.0
    # sentinel, no callback ever received) -- has_received_callback is the
    # primitive that tells the real story, exactly why
    # ScarecrowApp._recover_aec_if_dead consults it too.
    assert cap.has_received_callback is False

    cap.stop()  # must not raise, and must actually close the orphaned stream

    assert cap._stream is None
    assert aec_env["destroyed"] == [aec_env["handle"]]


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


def test_mic_pause_keeps_far_tee_active(aec_env) -> None:
    holder = FarFrameSinkHolder()
    far_frames: list[np.ndarray] = []
    holder.target = far_frames.append
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000), far_sink_holder=holder)
    cap.start()
    callback = _get_callback(aec_env["fake_sd"])

    cap.pause(mic=True, far=False)
    _push_random_block(callback, 4096, seed=50)
    _drain_queue(cap)

    assert cap._mic_paused is True
    assert cap._far_paused is False
    assert len(far_frames) == 1
    assert cap.buffer_seconds == 0.0
    cap.stop()


def test_mic_pause_preserves_aec_alignment_without_buffering_muted_audio(
    aec_env,
) -> None:
    """Muted near frames consume live far frames without reaching STT."""
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    callback = _get_callback(aec_env["fake_sd"])

    _push_random_block(callback, 4096, seed=52)
    _drain_queue(cap)
    buffered_before_mute = cap.buffer_seconds

    cap.pause(mic=True, far=False)
    _push_random_block(callback, 4096, seed=53)
    _drain_queue(cap)

    # A muted near stream must not let the far carry run ahead while the
    # processing thread still consumes both streams for AEC alignment.
    assert len(cap._near_carry) == len(cap._far_carry)
    assert cap.buffer_seconds == pytest.approx(buffered_before_mute)

    cap.resume(mic=True, far=False)
    _push_random_block(callback, 4096, seed=54)
    _drain_queue(cap)

    assert cap.buffer_seconds > buffered_before_mute
    cap.stop()


def test_far_pause_keeps_mic_processing_active(aec_env) -> None:
    holder = FarFrameSinkHolder()
    far_frames: list[np.ndarray] = []
    holder.target = far_frames.append
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000), far_sink_holder=holder)
    cap.start()
    callback = _get_callback(aec_env["fake_sd"])

    cap.pause(mic=False, far=True)
    _push_random_block(callback, 4096, seed=51)
    _drain_queue(cap)

    assert cap._mic_paused is False
    assert cap._far_paused is True
    assert far_frames == []
    assert cap.buffer_seconds > 0.0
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
        "scarecrow.aec_capture.capture.create_mic_tap_aggregate", lambda mic_uid: None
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


# ---------------------------------------------------------------------------
# Opt-in post-AEC corpus capture hook (Config.AEC_CAPTURE_CORPUS, task A.2)
# ---------------------------------------------------------------------------


def test_capture_hook_noop_when_disabled(aec_env, tmp_path, monkeypatch) -> None:
    """Flag off (default): no corpus thread/queue, nothing written."""
    monkeypatch.setattr(
        "scarecrow.aec_capture.corpus._corpus_sink_dir", lambda: tmp_path
    )
    cfg = Config(SAMPLE_RATE=16000)
    assert cfg.AEC_CAPTURE_CORPUS is False
    cap = EchoCancelledCapture(cfg=cfg)

    cap.start()

    assert cap._corpus_queue is None
    assert cap._corpus_thread is None

    callback = _get_callback(aec_env["fake_sd"])
    _push_random_block(callback, 4096, seed=7)
    _drain_queue(cap)

    assert cap._corpus_queue is None
    assert list(tmp_path.iterdir()) == []
    cap.stop()


def test_capture_hook_writer_on_own_thread_when_enabled(
    aec_env, tmp_path, monkeypatch
) -> None:
    """Flag on: writer runs on its own thread and a frame reaches the sink."""
    monkeypatch.setattr(
        "scarecrow.aec_capture.corpus._corpus_sink_dir", lambda: tmp_path
    )
    cfg = Config(SAMPLE_RATE=16000, AEC_CAPTURE_CORPUS=True)
    cap = EchoCancelledCapture(cfg=cfg)

    cap.start()

    assert cap._corpus_queue is not None
    assert cap._corpus_thread is not None
    assert cap._corpus_thread.name == "aec-corpus-writer"
    assert cap._corpus_thread.name != cap._processing_thread.name

    callback = _get_callback(aec_env["fake_sd"])
    _push_random_block(callback, 4096, seed=8)
    _drain_queue(cap)
    cap._corpus_queue.join()

    cap.stop()

    assert cap._corpus_queue is None
    assert cap._corpus_thread is None

    sink_files = list(tmp_path.iterdir())
    assert len(sink_files) == 1
    assert sink_files[0].suffix == ".wav"
    assert sink_files[0].stat().st_size > 0


# ---------------------------------------------------------------------------
# Durable .tmp-rename close + start-failure resource release (task A.3)
# ---------------------------------------------------------------------------


def test_capture_hook_writer_closes_durably_before_read(tmp_path) -> None:
    """Clean stop (None sentinel) closes the wave file and renames the
    .tmp to a final *.wav; a writer that dies mid-session WITHOUT the
    sentinel (e.g. killed) leaves only an orphaned .tmp that the final-name
    glob never sees/counts.

    Drives ``_corpus_writer_loop`` directly against a controlled queue
    (bypassing the real thread/``_start_corpus_writer``) so the crash is
    deterministic -- no thread races.
    """
    frame = np.zeros(FRAME_SAMPLES, dtype=np.float32)

    # -- crash case: queue.get() raises on its 2nd call, after one real
    # frame has already been written -- simulates the writer thread dying
    # mid-session without ever receiving the clean None sentinel.
    crash_dir = tmp_path / "crash"
    crash_dir.mkdir()
    cap_crash = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap_crash._corpus_queue = queue.Queue()
    cap_crash._corpus_queue.put(frame)
    real_get = cap_crash._corpus_queue.get
    calls = {"n": 0}

    def _get_then_die(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] > 1:
            raise RuntimeError("simulated writer crash")
        return real_get(*args, **kwargs)

    cap_crash._corpus_queue.get = _get_then_die

    cap_crash._corpus_writer_loop(crash_dir)  # must not raise (caught + logged)

    tmp_files = list(crash_dir.glob("*.wav.tmp"))
    final_files = list(crash_dir.glob("*.wav"))
    assert len(tmp_files) == 1, "orphaned .tmp must remain after a non-clean exit"
    assert final_files == [], "final *.wav glob must never see the orphaned .tmp"

    # -- happy path: clean stop (None sentinel) produces a final *.wav with
    # no lingering .tmp --
    happy_dir = tmp_path / "happy"
    happy_dir.mkdir()
    cap_clean = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap_clean._corpus_queue = queue.Queue()
    cap_clean._corpus_queue.put(frame)
    cap_clean._corpus_queue.put(None)

    cap_clean._corpus_writer_loop(happy_dir)

    final_files = list(happy_dir.glob("*.wav"))
    tmp_files = list(happy_dir.glob("*.wav.tmp"))
    assert len(final_files) == 1, "clean stop must produce a final *.wav"
    assert tmp_files == [], "clean stop must leave no lingering .tmp"
    assert final_files[0].stat().st_size > 0


def test_capture_hook_start_failure_releases_resources(
    aec_env, tmp_path, monkeypatch
) -> None:
    """A forced start failure must release _corpus_queue/_corpus_thread back
    to None AND leave primary AEC processing unaffected."""

    def _unwritable_sink_dir() -> Path:
        # A path under a file (not a directory) so mkdir(parents=True) raises
        # NotADirectoryError -- deterministic, no permissions gymnastics.
        blocker = tmp_path / "blocker"
        blocker.write_text("not a directory")
        return blocker / "aec-corpus"

    monkeypatch.setattr(
        "scarecrow.aec_capture.corpus._corpus_sink_dir", _unwritable_sink_dir
    )
    cfg = Config(SAMPLE_RATE=16000, AEC_CAPTURE_CORPUS=True)
    cap = EchoCancelledCapture(cfg=cfg)

    cap.start()

    assert cap._corpus_queue is None, "queue must be released on start failure"
    assert cap._corpus_thread is None, "thread must be released on start failure"

    # Primary AEC processing must still run normally without the hook.
    assert cap.is_alive
    callback = _get_callback(aec_env["fake_sd"])
    _push_random_block(callback, 4096, seed=11)
    _drain_queue(cap)

    audio = cap.drain_buffer()
    assert audio is not None, "primary AEC path must be unaffected by hook failure"

    cap.stop()


# ---------------------------------------------------------------------------
# INV-6 surfacing on the hook's own failure paths (task A.4)
# ---------------------------------------------------------------------------


def test_capture_hook_write_failure_is_surfaced_and_non_fatal(
    aec_env, tmp_path, monkeypatch, caplog
) -> None:
    """A genuine write failure (disk full, permission error, ...) must log a
    WARNING and disable ONLY the corpus hook -- never raise into AEC
    processing (INV-6).
    """
    monkeypatch.setattr(
        "scarecrow.aec_capture.corpus._corpus_sink_dir", lambda: tmp_path
    )

    class _FailingWaveFile:
        """Minimal ``wave.open()`` stand-in whose ``writeframes`` always
        raises -- simulates a disk-full/permission write failure without
        needing real filesystem gymnastics."""

        def setnchannels(self, _n: int) -> None: ...
        def setsampwidth(self, _n: int) -> None: ...
        def setframerate(self, _n: int) -> None: ...

        def writeframes(self, _data: bytes) -> None:
            raise OSError("simulated disk-full write failure")

        def __enter__(self) -> _FailingWaveFile:
            return self

        def __exit__(self, *exc_info: object) -> bool:
            return False

    monkeypatch.setattr(
        "scarecrow.aec_capture.corpus.wave.open", lambda *a, **k: _FailingWaveFile()
    )

    cfg = Config(SAMPLE_RATE=16000, AEC_CAPTURE_CORPUS=True)
    cap = EchoCancelledCapture(cfg=cfg)
    cap.start()

    corpus_queue = cap._corpus_queue
    assert corpus_queue is not None

    frame = np.full(FRAME_SAMPLES, 0.1, dtype=np.float32)
    with caplog.at_level(logging.WARNING, logger="scarecrow.aec_capture"):
        cap._process_frame(frame, frame)  # exactly one corpus hand-off
        # Blocks until the writer's finally-block task_done() fires for
        # this item -- true whether the write succeeds or fails, and the
        # writer nulls self._corpus_queue strictly BEFORE that task_done()
        # (same except block), so once this returns the hook is already
        # disabled. Deterministic -- no thread-join/sleep race needed.
        corpus_queue.join()

    assert cap._corpus_queue is None, "write failure must disable the hook"

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any(
        "disabl" in r.message.lower() and "corpus" in r.message.lower()
        for r in warnings
    ), "expected a WARNING naming the write failure and the hook disabling"

    # AEC processing keeps running: a subsequent frame still reaches the
    # primary buffer even though corpus capture is now off.
    frame2 = np.full(FRAME_SAMPLES, 0.2, dtype=np.float32)
    cap._process_frame(frame2, frame2)
    audio = cap.drain_buffer()
    assert audio is not None, "primary AEC path must be unaffected (INV-6)"

    cap.stop()  # must not raise or hang (no writer self-join)


def test_capture_hook_queue_overflow_drops_with_warning(aec_env, caplog) -> None:
    """A full corpus queue must drop the OLDEST pending frame (not the
    newest) and log a WARNING naming the drop -- AEC processing must keep
    running unaffected (INV-6).
    """
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    assert cap._corpus_queue is None  # flag off -- no writer thread draining

    # Attach a small queue directly (no consumer thread attached) so
    # fill/overflow is fully deterministic -- nothing races to drain it out
    # from under the test.
    maxsize = 3
    cap._corpus_queue = queue.Queue(maxsize=maxsize)

    def _frame(value: float) -> np.ndarray:
        return np.full(FRAME_SAMPLES, value, dtype=np.float32)

    zero = _frame(0.0)
    with caplog.at_level(logging.WARNING, logger="scarecrow.aec_capture"):
        cap._process_frame(_frame(0.1), zero)
        cap._process_frame(_frame(0.2), zero)
        cap._process_frame(_frame(0.3), zero)  # queue now full at maxsize=3
        cap._process_frame(_frame(0.4), zero)  # must drop OLDEST (0.1)

    # Oldest-drop semantics: remaining contents are [0.2, 0.3, 0.4] in FIFO
    # order -- NOT [0.1, 0.2, 0.3], which would mean the newest was dropped
    # instead of the oldest.
    remaining = []
    while True:
        try:
            remaining.append(cap._corpus_queue.get_nowait())
        except queue.Empty:
            break
    assert len(remaining) == maxsize
    remaining_values = [round(float(item[0]), 1) for item in remaining]
    assert remaining_values == [0.2, 0.3, 0.4], (
        f"expected oldest-frame dropped, remaining {remaining_values}"
    )

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any(
        "drop" in r.message.lower() and "queue" in r.message.lower() for r in warnings
    ), "expected a WARNING naming the queue-overflow drop"

    # AEC keeps running: all 4 frames' audio reached the primary buffer
    # regardless of the corpus-queue overflow (INV-6).
    audio = cap.drain_buffer()
    assert audio is not None

    cap.stop()


# ---------------------------------------------------------------------------
# Real AEC3 efficacy — the FakeAPM above proves the WIRING (far-before-near
# ordering, exact 10ms framing, drain contract); this proves the ENGINE
# actually cancels. Drives the real livekit AudioProcessingModule at
# scarecrow's exact frame contract (APM_SAMPLE_RATE / FRAME_SAMPLES / int16 /
# reverse-then-stream, mirroring EchoCancelledCapture._process_frame) with a
# synthetic system-audio reference and a pure echo of it in the mic — no near
# speech, no real audio (CR-1 safe). Full acoustic efficacy is additionally
# owner-hardware-validated (HISTORY 2026-07-19); this locks in that a future
# change can't silently turn AEC3 into a pass-through (e.g. a dropped
# reverse-stream feed) without the gate catching it.
# ---------------------------------------------------------------------------


def test_real_aec3_attenuates_synthetic_echo() -> None:
    """The real WebRTC AEC3 must strongly attenuate a synthetic reference echo.

    Observed ERLE on this contract is ~45 dB across seeds/echo-paths; the
    assertion floor is 20 dB (a ~25 dB margin) so it proves cancellation
    without flaking. A regression that disconnected the far reference would
    collapse ERLE toward 0 dB and trip this immediately.
    """
    rtc = pytest.importorskip("livekit.rtc", reason="livekit not installed")

    seconds = 3.0
    n = int(APM_SAMPLE_RATE * seconds)
    rng = np.random.default_rng(20260719)

    # far-end reference (system-audio stand-in): broadband noise, ~half scale
    far = rng.standard_normal(n).astype(np.float32)
    far /= np.max(np.abs(far)) + 1e-9
    far *= 0.5
    # near-end mic = pure echo of far (delayed 3 frames ~30ms, 0.6 gain); the
    # canceller has the far reference, so ideal output is near-silence.
    delay = 3 * FRAME_SAMPLES
    near = np.zeros(n, dtype=np.float32)
    near[delay:] = 0.6 * far[: n - delay]

    apm = rtc.AudioProcessingModule(echo_cancellation=True)

    cleaned = np.zeros(n, dtype=np.float32)
    for i in range(n // FRAME_SAMPLES):
        s = i * FRAME_SAMPLES
        e = s + FRAME_SAMPLES
        far_i16 = np.clip(far[s:e] * 32767.0, -32768, 32767).astype(np.int16)
        near_i16 = np.clip(near[s:e] * 32767.0, -32768, 32767).astype(np.int16)
        far_frame = rtc.AudioFrame(far_i16.tobytes(), APM_SAMPLE_RATE, 1, FRAME_SAMPLES)
        near_frame = rtc.AudioFrame(
            near_i16.tobytes(), APM_SAMPLE_RATE, 1, FRAME_SAMPLES
        )
        # far (reverse/reference) BEFORE near — the order production uses.
        apm.process_reverse_stream(far_frame)
        apm.process_stream(near_frame)
        cleaned[s:e] = np.frombuffer(near_frame.data, dtype=np.int16) / 32768.0

    # Measure over the final second (post-convergence for the adaptive filter).
    tail = APM_SAMPLE_RATE
    near_rms = float(np.sqrt(np.mean(near[-tail:] ** 2)))
    cleaned_rms = float(np.sqrt(np.mean(cleaned[-tail:] ** 2)))

    # Guard against a trivial pass: the near-end must actually carry echo.
    assert near_rms > 0.02, f"test setup: near-end echo too weak ({near_rms:.4f})"

    erle_db = 20.0 * np.log10((near_rms + 1e-12) / (cleaned_rms + 1e-12))
    assert erle_db >= 20.0, (
        f"AEC3 failed to cancel the reference echo: ERLE={erle_db:.1f} dB "
        f"(near_rms={near_rms:.4f}, cleaned_rms={cleaned_rms:.5f}); "
        "expected >= 20 dB — a collapse toward 0 dB means the far reference "
        "is no longer reaching the canceller."
    )


# ---------------------------------------------------------------------------
# Residual-echo discount on the stored chunk energy (TASKS.md row 0t)
# ---------------------------------------------------------------------------


def _rms(frame: np.ndarray) -> float:
    return float(np.sqrt(np.mean(frame.astype(np.float64) ** 2)))


def test_process_frame_stores_far_discounted_energy(aec_env) -> None:
    """The energy appended alongside each cleaned chunk is
    ``max(0, cleaned_rms - LEAK * trailing_max(far_rms))``, not the raw
    cleaned RMS. FakeAPM passes the near frame through unchanged, so
    cleaned == near here (to int16 rounding)."""
    cfg = Config(SAMPLE_RATE=16000, AEC_RESIDUAL_LEAK_RATIO=0.5)
    cap = EchoCancelledCapture(cfg=cfg)
    cap.start()

    near = np.full(FRAME_SAMPLES, 0.10, dtype=np.float32)
    far = np.full(FRAME_SAMPLES, 0.04, dtype=np.float32)
    cap._process_frame(near, far)
    # Far goes quiet, but the 200 ms trailing max still holds 0.04.
    cap._process_frame(near, np.zeros(FRAME_SAMPLES, dtype=np.float32))
    # Bleed weaker than the discount clamps to zero energy.
    cap._process_frame(np.full(FRAME_SAMPLES, 0.01, dtype=np.float32), far)

    result = cap.drain_buffer_with_energies()
    assert result is not None
    audio, energies = result
    assert len(audio) == 3 * FRAME_SAMPLES, "audio samples are never modified"
    assert energies[0] == pytest.approx(_rms(near) - 0.5 * _rms(far), abs=1e-4)
    assert energies[1] == pytest.approx(_rms(near) - 0.5 * _rms(far), abs=1e-4)
    assert energies[2] == 0.0
    cap.stop()


def test_process_frame_energy_is_unchanged_without_far_signal(aec_env) -> None:
    """Regression guard for every non-echo session: with a silent far end
    the stored energy is exactly the cleaned RMS the pre-0t code stored."""
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    rng = np.random.default_rng(7)
    silent_far = np.zeros(FRAME_SAMPLES, dtype=np.float32)
    frames = [
        (rng.uniform(-0.3, 0.3, size=FRAME_SAMPLES)).astype(np.float32)
        for _ in range(5)
    ]
    for near in frames:
        cap._process_frame(near, silent_far)
    result = cap.drain_buffer_with_energies()
    assert result is not None
    _audio, energies = result
    for stored, near in zip(energies, frames, strict=True):
        assert stored == pytest.approx(_rms(near), abs=1e-4)
    cap.stop()


def test_process_frame_leak_zero_disables_the_discount(aec_env) -> None:
    cap = EchoCancelledCapture(
        cfg=Config(SAMPLE_RATE=16000, AEC_RESIDUAL_LEAK_RATIO=0.0)
    )
    cap.start()
    near = np.full(FRAME_SAMPLES, 0.05, dtype=np.float32)
    far = np.full(FRAME_SAMPLES, 0.5, dtype=np.float32)
    cap._process_frame(near, far)
    result = cap.drain_buffer_with_energies()
    assert result is not None
    assert result[1][0] == pytest.approx(_rms(near), abs=1e-4)
    cap.stop()


def test_force_flush_paths_accept_a_live_aec_capture(aec_env) -> None:
    """``BatchCoordinator.pause_drain`` / ``boundary_drain`` call
    ``drain_buffer_with_energies()`` on the STT mic source, which is this
    class whenever AEC is live. Regression: the method did not exist here
    (only on AudioRecorder), so pausing with AEC live raised AttributeError
    (found 2026-09-05; the app-level tests stub the capture with a
    MagicMock, which silently grows any attribute)."""
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    from efficacy_hallucination_corpus import _build_gated_coordinator

    cfg = Config(SAMPLE_RATE=16000)
    cap = EchoCancelledCapture(cfg=cfg)
    cap.start()
    loud = np.full(FRAME_SAMPLES, 0.3, dtype=np.float32)
    silent_far = np.zeros(FRAME_SAMPLES, dtype=np.float32)
    for _ in range(100):  # 1 s of clear speech-level audio
        cap._process_frame(loud, silent_far)

    coordinator, submissions = _build_gated_coordinator(cfg)
    coordinator.pause_drain(cap, None, 1000)
    assert len(submissions) == 1, "the paused buffer must be flushed and submitted"
    assert cap.drain_buffer_with_energies() is None, "flush empties the buffer"

    for _ in range(100):
        cap._process_frame(loud, silent_far)
    coordinator.boundary_drain(cap, None, 2000)
    assert len(submissions) == 2
    cap.stop()
