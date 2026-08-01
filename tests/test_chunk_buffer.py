"""Unit tests for scarecrow.audio_util.ChunkBuffer (Stage C extraction).

ChunkBuffer holds the VAD-drain silence-scan logic shared verbatim between
AudioRecorder (int16 input) and EchoCancelledCapture (float32 input, Stage C's
AEC path) -- see audio_util.py's module docstring and the Step 3.2
integration contract. These tests exercise ChunkBuffer directly, over both
input formats; tests/test_recorder.py's existing (unedited) suite is the
behavior-preservation gate for the AudioRecorder delegation itself.
"""

from __future__ import annotations

import numpy as np
import pytest

from scarecrow.audio_util import ChunkBuffer

# ---------------------------------------------------------------------------
# append / drain_buffer
# ---------------------------------------------------------------------------


def test_append_then_drain_buffer_int16() -> None:
    buf = ChunkBuffer(16000, 16000, input_format="int16")
    chunk = np.full((1600, 1), 16384, dtype=np.int16)
    buf.append(chunk, 0.5)

    audio = buf.drain_buffer()
    assert audio is not None
    assert audio.dtype == np.float32
    assert np.allclose(audio, 0.5, atol=1e-4)


def test_append_then_drain_buffer_float32() -> None:
    buf = ChunkBuffer(16000, 16000, input_format="float32")
    chunk = np.full((1600,), 0.25, dtype=np.float32)
    buf.append(chunk, 0.1)

    audio = buf.drain_buffer()
    assert audio is not None
    assert audio.dtype == np.float32
    assert np.allclose(audio, 0.25, atol=1e-6)


def test_drain_buffer_returns_none_when_empty() -> None:
    buf = ChunkBuffer(16000, 16000, input_format="int16")
    assert buf.drain_buffer() is None


def test_drain_buffer_clears_completely() -> None:
    buf = ChunkBuffer(16000, 16000, input_format="int16")
    buf.append(np.ones((1024, 1), dtype=np.int16) * 100, 0.1)

    first = buf.drain_buffer()
    assert first is not None
    second = buf.drain_buffer()
    assert second is None


def test_drain_buffer_resamples_when_rates_differ() -> None:
    buf = ChunkBuffer(48000, 16000, input_format="float32")
    buf.append(np.zeros((48000,), dtype=np.float32), 0.0)

    audio = buf.drain_buffer()
    assert audio is not None
    assert len(audio) == pytest.approx(16000, rel=0.01)


# ---------------------------------------------------------------------------
# drain_buffer_with_energies
# ---------------------------------------------------------------------------


def test_drain_buffer_with_energies_returns_audio_and_one_energy_per_chunk() -> None:
    buf = ChunkBuffer(16000, 16000, input_format="int16")
    chunk = np.full((1600, 1), 16384, dtype=np.int16)
    buf.append(chunk.copy(), 0.5)
    buf.append(chunk.copy(), 0.75)
    buf.append(chunk.copy(), 0.25)

    result = buf.drain_buffer_with_energies()
    assert result is not None
    audio, energies = result
    assert audio.dtype == np.float32
    assert np.allclose(audio, 0.5, atol=1e-4)
    assert len(audio) == 1600 * 3
    assert energies == [0.5, 0.75, 0.25]


def test_drain_buffer_with_energies_returns_none_when_empty() -> None:
    buf = ChunkBuffer(16000, 16000, input_format="int16")
    assert buf.drain_buffer_with_energies() is None


def test_drain_buffer_with_energies_clears_completely() -> None:
    buf = ChunkBuffer(16000, 16000, input_format="int16")
    buf.append(np.ones((1024, 1), dtype=np.int16) * 100, 0.1)

    first = buf.drain_buffer_with_energies()
    assert first is not None
    second = buf.drain_buffer_with_energies()
    assert second is None


def test_drain_buffer_with_energies_float32_input_format() -> None:
    buf = ChunkBuffer(16000, 16000, input_format="float32")
    buf.append(np.full((1600,), 0.25, dtype=np.float32), 0.1)

    result = buf.drain_buffer_with_energies()
    assert result is not None
    audio, energies = result
    assert audio.dtype == np.float32
    assert np.allclose(audio, 0.25, atol=1e-6)
    assert energies == [0.1]


def test_drain_buffer_with_energies_resamples_when_rates_differ() -> None:
    buf = ChunkBuffer(48000, 16000, input_format="float32")
    buf.append(np.zeros((48000,), dtype=np.float32), 0.0)

    result = buf.drain_buffer_with_energies()
    assert result is not None
    audio, energies = result
    assert len(audio) == pytest.approx(16000, rel=0.01)
    assert energies == [0.0]


def test_drain_buffer_unchanged_after_adding_drain_buffer_with_energies() -> None:
    """Regression guard: drain_buffer() behavior/return-shape is untouched by
    the new drain_buffer_with_energies() method (Option B — new method, not a
    return-shape change to the existing one)."""
    buf = ChunkBuffer(16000, 16000, input_format="int16")
    chunk = np.full((1600, 1), 16384, dtype=np.int16)
    buf.append(chunk.copy(), 0.5)
    buf.append(chunk.copy(), 0.75)

    audio = buf.drain_buffer()
    assert audio is not None
    assert isinstance(audio, np.ndarray)
    assert audio.dtype == np.float32
    assert len(audio) == 1600 * 2
    assert np.allclose(audio, 0.5, atol=1e-4)

    # Fully drained -- no leftover state, same as before this method existed.
    assert buf.drain_buffer() is None
    assert buf.buffer_seconds == 0.0


# ---------------------------------------------------------------------------
# buffer_seconds / clear
# ---------------------------------------------------------------------------


def test_buffer_seconds_reflects_buffered_audio() -> None:
    buf = ChunkBuffer(16000, 16000, input_format="int16")
    assert buf.buffer_seconds == 0.0
    buf.append(np.zeros((1600, 1), dtype=np.int16), 0.0)
    assert buf.buffer_seconds == pytest.approx(0.1)


def test_clear_discards_buffered_audio() -> None:
    buf = ChunkBuffer(16000, 16000, input_format="int16")
    buf.append(np.zeros((1024, 1), dtype=np.int16), 0.0)
    buf.clear()
    assert buf.drain_buffer() is None
    assert buf.buffer_seconds == 0.0


# ---------------------------------------------------------------------------
# drain_to_silence
# ---------------------------------------------------------------------------


def test_drain_to_silence_returns_none_when_empty() -> None:
    buf = ChunkBuffer(16000, 16000, input_format="int16")
    result = buf.drain_to_silence(
        silence_threshold=0.003, min_silence_ms=1250, max_buffer_seconds=30
    )
    assert result is None


def test_drain_to_silence_drains_at_silence_boundary() -> None:
    """Mirrors test_recorder.py's equivalent AudioRecorder case (ported logic)."""
    buf = ChunkBuffer(16000, 16000, input_format="int16")
    loud_chunk = np.full((1600, 1), 16000, dtype=np.int16)
    silent_chunk = np.zeros((1600, 1), dtype=np.int16)

    for _ in range(7):
        buf.append(loud_chunk.copy(), 0.5)
    for _ in range(8):
        buf.append(silent_chunk.copy(), 0.0)

    result = buf.drain_to_silence(
        silence_threshold=0.003, min_silence_ms=750, max_buffer_seconds=30
    )
    assert result is not None
    audio, energies = result
    assert len(audio) > 0
    assert isinstance(energies, list)


def test_leading_silence_trimmed_trailing_speech_preserved() -> None:
    """Leading silent chunks are trimmed; speech that follows is NOT discarded."""
    buf = ChunkBuffer(16000, 16000, input_format="int16")
    loud_chunk = np.full((1600, 1), 16000, dtype=np.int16)
    silent_chunk = np.zeros((1600, 1), dtype=np.int16)
    n_silent, n_loud = 8, 2

    for _ in range(n_silent):
        buf.append(silent_chunk.copy(), 0.0)
    for _ in range(n_loud):
        buf.append(loud_chunk.copy(), 0.5)

    result = buf.drain_to_silence(
        silence_threshold=0.003, min_silence_ms=750, max_buffer_seconds=30
    )

    assert result is None, "should return None when silence is at start"
    assert len(buf._chunks) == n_loud, "loud chunks after leading silence must remain"
    assert len(buf._energies) == n_loud


def test_hard_drain_at_max_buffer_seconds() -> None:
    """Continuous 'speech' (no silence) past max_buffer_seconds hard-drains."""
    buf = ChunkBuffer(16000, 16000, input_format="int16")
    loud_chunk = np.full((1600, 1), 16000, dtype=np.int16)  # 0.1s per chunk

    for _ in range(10):  # 1.0s continuous loud audio
        buf.append(loud_chunk.copy(), 0.5)

    result = buf.drain_to_silence(
        silence_threshold=0.003, min_silence_ms=1250, max_buffer_seconds=0.5
    )
    assert result is not None
    _audio, energies = result
    assert len(energies) == 10
    assert buf.buffer_seconds == 0.0  # fully drained


def test_drain_to_silence_uses_ceil_for_silence_chunks() -> None:
    """Regression parity with AudioRecorder's ceil-division fix.

    With 1700-sample chunks at 16kHz, 600ms silence requires
    ceil(9600/1700)=6 chunks, not floor(9600/1700)=5.
    """
    buf = ChunkBuffer(16000, 16000, input_format="int16")
    loud_chunk = np.full((1700, 1), 16000, dtype=np.int16)
    silent_chunk = np.zeros((1700, 1), dtype=np.int16)

    for _ in range(7):
        buf.append(loud_chunk.copy(), 0.5)
    for _ in range(5):
        buf.append(silent_chunk.copy(), 0.0)

    result = buf.drain_to_silence(
        silence_threshold=0.003, min_silence_ms=600, max_buffer_seconds=30
    )
    assert result is None, "5 silent 1700-sample chunks < ceil(9600/1700)=6 required"

    buf.append(silent_chunk.copy(), 0.0)
    result = buf.drain_to_silence(
        silence_threshold=0.003, min_silence_ms=600, max_buffer_seconds=30
    )
    assert result is not None


def test_min_buffer_seconds_default_floor() -> None:
    """With no min_buffer_seconds override, drains require >=0.5s buffered."""
    buf = ChunkBuffer(16000, 16000, input_format="int16")
    buf.append(np.zeros((1600, 1), dtype=np.int16), 0.0)  # 0.1s < 0.5s default

    result = buf.drain_to_silence(
        silence_threshold=0.003, min_silence_ms=100, max_buffer_seconds=30
    )
    assert result is None


def test_min_buffer_seconds_explicit_override() -> None:
    """A lowered min_buffer_seconds lets a short, all-silent buffer drain."""
    buf = ChunkBuffer(16000, 16000, input_format="int16")
    silent_chunk = np.zeros((1600, 1), dtype=np.int16)
    for _ in range(2):
        buf.append(silent_chunk.copy(), 0.0)  # 0.2s, all silent

    result = buf.drain_to_silence(
        silence_threshold=0.003,
        min_silence_ms=100,
        max_buffer_seconds=0.1,
        min_buffer_seconds=0.05,
    )
    assert result is not None


def test_drain_to_silence_float32_input_format() -> None:
    """Same silence-scan behavior when input_format is float32 (AEC path)."""
    buf = ChunkBuffer(16000, 16000, input_format="float32")
    loud_chunk = np.full((1600,), 0.5, dtype=np.float32)
    silent_chunk = np.zeros((1600,), dtype=np.float32)

    for _ in range(7):
        buf.append(loud_chunk.copy(), 0.5)
    for _ in range(8):
        buf.append(silent_chunk.copy(), 0.0)

    result = buf.drain_to_silence(
        silence_threshold=0.003, min_silence_ms=750, max_buffer_seconds=30
    )
    assert result is not None
    audio, energies = result
    assert audio.dtype == np.float32
    assert len(energies) > 0
