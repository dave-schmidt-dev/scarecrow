"""
Real AEC3 echo-cancellation efficacy (livekit APM) and residual-echo energy discount on
stored chunks.
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

from scarecrow.aec_capture import (
    APM_SAMPLE_RATE,
    FRAME_SAMPLES,
    EchoCancelledCapture,
)
from scarecrow.config import Config
from tests._aec_capture_support import aec_env as aec_env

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
