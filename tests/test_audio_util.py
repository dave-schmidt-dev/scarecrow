"""Unit tests for scarecrow.audio_util.finalize_audio (PM-5 shared finalize).

Covers both input formats the shared function supports: ``int16`` (what
``AudioRecorder`` buffers from the raw PortAudio callback — needs the
``÷32768`` normalization) and ``float32`` (what the AEC tap capture path will
buffer — already normalized, passthrough only). See the module docstring in
``scarecrow/audio_util.py`` for the full rationale.
"""

from __future__ import annotations

import numpy as np
import pytest

from scarecrow.audio_util import ResidualEchoReference, finalize_audio, frame_rms

# ---------------------------------------------------------------------------
# int16 input — the AudioRecorder path (÷32768 scaling)
# ---------------------------------------------------------------------------


def test_int16_scales_by_32768() -> None:
    chunks = [np.full((1024, 1), 16384, dtype=np.int16)]
    audio = finalize_audio(chunks, src_sr=16000, dst_sr=16000, input_format="int16")
    assert audio.dtype == np.float32
    assert np.allclose(audio, 0.5, atol=1e-4)


def test_int16_negative_full_scale() -> None:
    chunks = [np.full((512, 1), -32768, dtype=np.int16)]
    audio = finalize_audio(chunks, src_sr=16000, dst_sr=16000, input_format="int16")
    assert np.allclose(audio, -1.0, atol=1e-4)


def test_int16_no_resample_when_rates_match() -> None:
    chunks = [np.zeros((1024, 1), dtype=np.int16)]
    audio = finalize_audio(chunks, src_sr=16000, dst_sr=16000, input_format="int16")
    assert len(audio) == 1024


def test_int16_resamples_when_rates_differ() -> None:
    # 1 second @ 48kHz -> ~1 second @ 16kHz.
    chunks = [np.zeros((48000, 1), dtype=np.int16)]
    audio = finalize_audio(chunks, src_sr=48000, dst_sr=16000, input_format="int16")
    assert len(audio) == pytest.approx(16000, rel=0.01)


def test_int16_multiple_chunks_concatenated() -> None:
    chunks = [
        np.zeros((512, 1), dtype=np.int16),
        np.zeros((512, 1), dtype=np.int16),
    ]
    audio = finalize_audio(chunks, src_sr=16000, dst_sr=16000, input_format="int16")
    assert len(audio) == 1024


# ---------------------------------------------------------------------------
# float32 input — the AEC tap path (passthrough, no scaling)
# ---------------------------------------------------------------------------


def test_float32_passthrough_no_scaling() -> None:
    chunks = [np.full((1024,), 0.5, dtype=np.float32)]
    audio = finalize_audio(chunks, src_sr=16000, dst_sr=16000, input_format="float32")
    assert audio.dtype == np.float32
    assert np.allclose(audio, 0.5, atol=1e-6)


def test_float32_full_scale_unchanged() -> None:
    chunks = [np.full((256,), -1.0, dtype=np.float32)]
    audio = finalize_audio(chunks, src_sr=16000, dst_sr=16000, input_format="float32")
    assert np.allclose(audio, -1.0, atol=1e-6)


def test_float32_no_resample_when_rates_match() -> None:
    chunks = [np.zeros((2048,), dtype=np.float32)]
    audio = finalize_audio(chunks, src_sr=16000, dst_sr=16000, input_format="float32")
    assert len(audio) == 2048


def test_float32_resamples_when_rates_differ() -> None:
    chunks = [np.zeros((48000,), dtype=np.float32)]
    audio = finalize_audio(chunks, src_sr=48000, dst_sr=16000, input_format="float32")
    assert len(audio) == pytest.approx(16000, rel=0.01)


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def test_invalid_input_format_raises_value_error() -> None:
    with pytest.raises(ValueError, match="input_format must be 'int16' or 'float32'"):
        finalize_audio(
            [np.zeros((10,), dtype=np.int16)], 16000, 16000, input_format="int8"
        )


# ---------------------------------------------------------------------------
# ResidualEchoReference (TASKS.md row 0t)
# ---------------------------------------------------------------------------


def _ref(leak: float = 0.5, tail: int = 20) -> ResidualEchoReference:
    return ResidualEchoReference(leak_ratio=leak, tail_chunks=tail)


def test_residual_reference_is_identity_when_far_end_is_silent() -> None:
    """No system audio: the stored energy is exactly the cleaned RMS, so the
    non-echo case is the pre-0t behaviour byte for byte."""
    ref = _ref()
    for energy in (0.0, 0.0015, 0.003, 0.05, 0.4):
        assert ref.near_energy(energy, 0.0) == energy


def test_residual_reference_leak_zero_is_the_disable_override() -> None:
    ref = _ref(leak=0.0)
    assert ref.near_energy(0.01, 1.0) == 0.01
    assert ref.near_energy(0.0, 1.0) == 0.0


def test_residual_reference_discounts_by_leak_times_far() -> None:
    ref = _ref(leak=0.5, tail=1)
    assert ref.near_energy(0.05, 0.02) == pytest.approx(0.05 - 0.5 * 0.02)


def test_residual_reference_clamps_at_zero() -> None:
    """Residual bleed weaker than the discount scores as pure silence, never
    a negative energy the silence scan would treat as below any threshold
    in surprising ways."""
    ref = _ref(leak=0.5, tail=1)
    assert ref.near_energy(0.004, 0.1) == 0.0


def test_residual_reference_trailing_max_holds_for_tail_then_expires() -> None:
    """A loud far frame keeps discounting for ``tail_chunks`` frames (echo
    arrives after the reference that caused it), then drops out."""
    ref = _ref(leak=1.0, tail=3)
    assert ref.near_energy(0.5, 0.2) == pytest.approx(0.3)  # history: [0.2]
    assert ref.near_energy(0.5, 0.0) == pytest.approx(0.3)  # [0.2, 0.0]
    assert ref.near_energy(0.5, 0.0) == pytest.approx(0.3)  # [0.2, 0.0, 0.0]
    assert ref.near_energy(0.5, 0.0) == pytest.approx(0.5)  # 0.2 aged out
    assert ref.far_envelope() == 0.0


def test_residual_reference_uses_the_maximum_not_the_latest_far_frame() -> None:
    ref = _ref(leak=1.0, tail=4)
    ref.near_energy(0.0, 0.1)
    ref.near_energy(0.0, 0.3)
    assert ref.near_energy(1.0, 0.05) == pytest.approx(0.7)


@pytest.mark.parametrize("leak", [-0.1, float("inf"), float("nan")])
def test_residual_reference_rejects_bad_leak_ratio(leak: float) -> None:
    with pytest.raises(ValueError, match="leak_ratio"):
        ResidualEchoReference(leak_ratio=leak, tail_chunks=1)


def test_residual_reference_rejects_empty_tail() -> None:
    with pytest.raises(ValueError, match="tail_chunks"):
        ResidualEchoReference(leak_ratio=0.5, tail_chunks=0)


def test_frame_rms_matches_float64_convention() -> None:
    frame = np.full(160, 0.25, dtype=np.float32)
    assert frame_rms(frame) == pytest.approx(0.25)
    assert frame_rms(np.zeros(160, dtype=np.float32)) == 0.0
