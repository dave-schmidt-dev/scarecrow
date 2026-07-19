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

from scarecrow.audio_util import finalize_audio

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
