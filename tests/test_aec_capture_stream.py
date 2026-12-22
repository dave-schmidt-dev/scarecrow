"""
restart_stream() tier-1 recovery, 10ms frame contract, ChunkBuffer drain contract, and
pause/resume (PM-6).
"""

from __future__ import annotations

import numpy as np
import pytest

from scarecrow.aec_capture import (
    FRAME_SAMPLES,
    EchoCancelledCapture,
    FarFrameSinkHolder,
)
from scarecrow.config import Config
from tests._aec_capture_support import (
    TOTAL_CHANNELS,
    FakeInputStream,
    _drain_queue,
    _get_callback,
    _push_random_block,
)
from tests._aec_capture_support import aec_env as aec_env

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
# The aggregate must always have an open stream across a restart or a transfer:
# once its last stream closes it delivers only silence (hardware, 2026-12-21).
# ---------------------------------------------------------------------------


@pytest.fixture()
def open_streams(aec_env):
    """Track open streams; ``lows`` records the count left by each close."""
    live: list[FakeInputStream] = []
    lows: list[int] = []

    class Tracked(FakeInputStream):
        def __init__(self, **kwargs) -> None:
            super().__init__(**kwargs)
            live.append(self)

        def close(self) -> None:
            super().close()
            live.remove(self)
            lows.append(len(live))

    aec_env["fake_sd"].InputStream.side_effect = lambda **kwargs: Tracked(**kwargs)
    return live, lows


def test_restart_stream_never_leaves_the_aggregate_without_a_stream(
    aec_env, open_streams
) -> None:
    live, lows = open_streams
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()

    for _ in range(3):
        cap.restart_stream()

    assert lows == [1, 1, 1]
    assert live == [cap._stream]
    cap.stop()
    assert live == []


def test_restart_open_failure_keeps_the_old_stream_for_the_rebuild(
    aec_env, open_streams
) -> None:
    live, lows = open_streams
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    old = cap._stream
    aec_env["fake_sd"].InputStream.side_effect = RuntimeError("device busy")

    with pytest.raises(RuntimeError, match="device busy"):
        cap.restart_stream()

    assert cap._stream is old
    assert live == [old]
    assert lows == []
    cap.stop()


def test_transferred_aggregate_always_has_an_open_stream(aec_env, open_streams) -> None:
    live, lows = open_streams
    old = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    old.start()
    old_stream = old._stream

    handle = old.detach_mic_tap_handle()

    assert handle is aec_env["handle"]
    assert live == [old_stream]
    assert old_stream.started is False
    fresh = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000), mic_tap_handle=handle)
    fresh.start()
    assert handle.held_stream is None
    assert live == [fresh._stream]
    assert lows == [1]
    assert aec_env["destroyed"] == []
    fresh.stop()
    assert live == []


def test_failed_transfer_closes_the_stream_and_the_aggregate(
    aec_env, open_streams
) -> None:
    from scarecrow.aec_capture.components import AECTerminalError

    live, _lows = open_streams
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    cap.start()
    cap._callback_errors.append("synthetic callback failure")

    with pytest.raises(AECTerminalError):
        cap.detach_mic_tap_handle()

    assert live == []
    assert aec_env["destroyed"] == [aec_env["handle"]]


def test_held_stream_that_will_not_close_is_tried_once_and_does_not_raise() -> None:
    from scarecrow.audio_tap import release_held_stream
    from tests._aec_capture_support import _fake_handle

    calls = []

    class Stuck:
        def close(self) -> None:
            calls.append(True)
            raise OSError("synthetic close failure")

    handle = _fake_handle()
    handle.held_stream = Stuck()

    release_held_stream(handle)
    release_held_stream(handle)

    assert calls == [True]


def test_held_stream_is_released_once() -> None:
    from scarecrow.audio_tap import release_held_stream
    from tests._aec_capture_support import _fake_handle

    handle = _fake_handle()
    held = handle.held_stream = FakeInputStream()

    release_held_stream(handle)
    release_held_stream(handle)

    assert held.close_count == 1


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
