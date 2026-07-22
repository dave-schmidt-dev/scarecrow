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
import math
import sys
import types
from unittest.mock import MagicMock

import numpy as np
import pytest

from scarecrow.aec_capture import (
    _STAT_LOG_FRAMES,
    APM_SAMPLE_RATE,
    FRAME_SAMPLES,
    EchoCancelledCapture,
)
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


# ---------------------------------------------------------------------------
# _log_aec_health — AEC health telemetry accumulator/cadence (regression)
#
# No aec_env fixture needed: _log_aec_health only touches self._stat_*
# accumulators and the logger, so it's called directly on a plain (never
# start()'d) instance -- same pattern as test_stop_without_start_is_safe.
# ---------------------------------------------------------------------------


def test_log_aec_health_logs_once_per_window_and_resets_accumulators(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Cadence + accumulator-reset regression guard for ``_log_aec_health``.

    Three real negative controls, each an assertion pinned to a value that
    only holds if the corresponding statement in ``_log_aec_health`` is
    present:

    1. 299 calls -> 0 log records, the 300th -> exactly 1. Would instead log
       on every call (300 records, not 1) if the
       ``if self._stat_frames < _STAT_LOG_FRAMES: return`` cadence guard
       were removed.
    2. 5 more calls right after that first log -> still exactly 1 record
       total. Without the ``self._stat_frames = 0`` reset at the end of
       ``_log_aec_health``, ``_stat_frames`` stays at >= 300 and the cadence
       check re-fires on the very next call instead of waiting out a fresh
       300-frame window -- this would show up as 2 records here already.
    3. Finishing that second window with SILENCE (all-zero near/far arrays)
       logs a far_rms/near_in_rms ~= 0.0 second record. Without resetting
       ``_stat_far_sq``/``_stat_near_in_sq``/``_stat_near_out_sq`` to 0.0,
       window 1's loud energy (far_rms ~= 1.0) would still dominate the
       running average (n=300 window-2 frames still summed against the
       leftover window-1 totals), so far_rms would come out ~= 1.0, not ~= 0.
    """
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))

    loud = np.full(FRAME_SAMPLES, 1.0, dtype=np.float32)
    silent = np.zeros(FRAME_SAMPLES, dtype=np.float32)

    with caplog.at_level(logging.INFO, logger="scarecrow.aec_capture"):
        for _ in range(_STAT_LOG_FRAMES - 1):
            cap._log_aec_health(loud, loud, 1.0)
        assert len(caplog.records) == 0, "logged before the cadence threshold"

        cap._log_aec_health(loud, loud, 1.0)
        assert len(caplog.records) == 1
        far_rms_1 = caplog.records[0].args[0]
        assert far_rms_1 == pytest.approx(1.0, abs=1e-6)

        # A few calls into the new window -- must NOT re-fire immediately.
        for _ in range(5):
            cap._log_aec_health(silent, silent, 0.0)
        assert len(caplog.records) == 1, (
            "_stat_frames was not reset after logging -- cadence guard "
            "refired on the very next call"
        )

        for _ in range(_STAT_LOG_FRAMES - 5):
            cap._log_aec_health(silent, silent, 0.0)
        assert len(caplog.records) == 2

        far_rms_2, near_in_rms_2, _near_out_rms_2, _cancel_ratio_2 = caplog.records[
            1
        ].args
        assert far_rms_2 == pytest.approx(0.0, abs=1e-6), (
            "sum accumulators were not reset -- window 1's loud energy "
            "leaked into window 2's average"
        )
        assert near_in_rms_2 == pytest.approx(0.0, abs=1e-6)


def test_log_aec_health_fresh_zero_state_logs_without_crashing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A fresh capture's first window is plausibly all-silence (no far
    reference yet, no near speech) -- must not crash and must log a finite
    (non-NaN/inf) cancel_ratio.

    Real negative control: without the ``+ 1e-9`` epsilon in
    ``near_out_rms_avg / (near_in_rms + 1e-9)``, an all-silent window makes
    ``near_in_rms == 0.0``, so that division is a literal ``0.0 / 0.0`` --
    Python raises ``ZeroDivisionError`` for float division by zero (not
    NaN). ``_process_frame`` calls ``_log_aec_health`` after computing
    ``rms`` but BEFORE ``self._buffer.append(...)``, so that exception would
    drop the whole 10ms frame's cleaned audio every time a silent window
    completes -- caught by ``_processing_loop``'s blanket except (so it
    doesn't kill the processing thread), but silently dropping audio is
    exactly the kind of gap this fix's telemetry exists to diagnose.
    """
    cap = EchoCancelledCapture(cfg=Config(SAMPLE_RATE=16000))
    silent = np.zeros(FRAME_SAMPLES, dtype=np.float32)

    with caplog.at_level(logging.INFO, logger="scarecrow.aec_capture"):
        for _ in range(_STAT_LOG_FRAMES):
            cap._log_aec_health(silent, silent, 0.0)  # must not raise

    assert len(caplog.records) == 1
    far_rms, near_in_rms, near_out_rms, cancel_ratio = caplog.records[0].args
    assert far_rms == pytest.approx(0.0, abs=1e-9)
    assert near_in_rms == pytest.approx(0.0, abs=1e-9)
    assert near_out_rms == pytest.approx(0.0, abs=1e-9)
    assert math.isfinite(cancel_ratio)
    assert cancel_ratio == pytest.approx(0.0, abs=1e-6)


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
