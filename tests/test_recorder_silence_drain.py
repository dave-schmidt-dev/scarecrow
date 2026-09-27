"""
peak_level and drain_to_silence: silence-boundary detection, chunking, and
leading/trailing-speech trimming.
"""

from pathlib import Path

import numpy as np
import pytest

from scarecrow.recorder import AudioRecorder
from tests._recorder_support import mock_sd as mock_sd
from tests._recorder_support import mock_sf as mock_sf
from tests._recorder_support import output_path as output_path


def test_peak_level_returns_correct_value(output_path: Path, mock_sd, mock_sf) -> None:
    """peak_level property returns the value set by the callback, under lock."""
    recorder = AudioRecorder(output_path)
    recorder.start()

    indata = np.full((1024, 1), 32767, dtype="int16")
    recorder._callback(indata, 1024, None, None)

    assert recorder.peak_level == pytest.approx(32767 / 32768.0)
    recorder.stop()


def test_drain_to_silence_returns_none_when_empty(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """drain_to_silence must return None when the audio buffer is empty."""
    recorder = AudioRecorder(output_path)
    recorder.start()

    result = recorder.drain_to_silence()

    assert result is None
    recorder.stop()


def test_drain_to_silence_drains_at_silence_boundary(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """drain_to_silence must return audio up to the silence boundary."""
    from scarecrow.config import Config

    cfg = Config(
        SAMPLE_RATE=16000,
        RECORDING_SAMPLE_RATE=16000,
        VAD_MIN_SILENCE_MS=750,
    )
    recorder = AudioRecorder(output_path, sample_rate=16000, cfg=cfg)
    recorder.start()

    # Inject loud chunks followed by silent ones.
    # VAD_MIN_SILENCE_MS=750ms; at 16000 Hz with 1600-sample chunks (0.1s each),
    # min_silent_chunks = ceil(750ms / 100ms) = 8.  We need 7 loud + 8 silent
    # so the silence boundary is found mid-buffer (silence_end > 0).
    loud_chunk = np.full((1600, 1), 16000, dtype="int16")
    silent_chunk = np.zeros((1600, 1), dtype="int16")

    with recorder._buffer_lock:
        for _ in range(7):
            recorder._audio_chunks.append(loud_chunk.copy())
            recorder._chunk_energies.append(0.5)  # loud — well above threshold
        for _ in range(8):
            recorder._audio_chunks.append(silent_chunk.copy())
            recorder._chunk_energies.append(0.0)  # silent — below threshold

    result = recorder.drain_to_silence()

    # Should have drained something (loud portion up to or through silence)
    assert result is not None
    audio, energies = result
    assert len(audio) > 0
    assert isinstance(energies, list)
    recorder.stop()


def test_buffer_seconds_reflects_buffered_audio(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """buffer_seconds must return the correct duration based on buffered audio."""
    from scarecrow.config import Config

    cfg = Config(SAMPLE_RATE=16000, RECORDING_SAMPLE_RATE=16000)
    recorder = AudioRecorder(output_path, sample_rate=16000, cfg=cfg)
    recorder.start()

    # Inject 1600 samples at 16000 Hz = 0.1 seconds
    chunk = np.zeros((1600, 1), dtype="int16")
    with recorder._buffer_lock:
        recorder._audio_chunks.append(chunk)
        recorder._chunk_energies.append(0.0)

    assert recorder.buffer_seconds == pytest.approx(0.1)
    recorder.stop()


def test_drain_to_silence_uses_ceil_for_silence_chunks(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """drain_to_silence must use ceiling division for min_silent_chunks.

    Regression: BUG floor division underestimates required silence with
    non-even chunk sizes. With 1700-sample chunks at 16kHz, 600ms silence
    requires ceil(9600/1700)=6 chunks, not floor(9600/1700)=5.
    """
    from scarecrow.config import Config

    cfg = Config(SAMPLE_RATE=16000, RECORDING_SAMPLE_RATE=16000)
    recorder = AudioRecorder(output_path, sample_rate=16000, cfg=cfg)
    recorder.start()

    # Use 1700-sample chunks (non-even division with 600ms silence at 16kHz)
    # min_silence_samples = 16000 * 600 / 1000 = 9600
    # floor(9600 / 1700) = 5 chunks = 531ms (WRONG - less than 600ms)
    # ceil(9600 / 1700) = 6 chunks = 637ms (CORRECT - at least 600ms)
    loud_chunk = np.full((1700, 1), 16000, dtype="int16")
    silent_chunk = np.zeros((1700, 1), dtype="int16")

    # 7 loud chunks + exactly 5 silent chunks
    # With floor division (bug): 5 >= 5, would drain
    # With ceil division (fix): 5 < 6, should NOT drain (not enough silence)
    with recorder._buffer_lock:
        for _ in range(7):
            recorder._audio_chunks.append(loud_chunk.copy())
            recorder._chunk_energies.append(0.5)
        for _ in range(5):
            recorder._audio_chunks.append(silent_chunk.copy())
            recorder._chunk_energies.append(0.0)

    # Total audio: 12 * 1700 / 16000 = 1.275s (above 0.5s minimum)
    # But only 5 silent chunks = 531ms < 600ms required
    # With the ceil fix, this should NOT drain (returns None or hard-drain if > max)
    # Since 1.275s < 30s max, it should return None
    result = recorder.drain_to_silence(min_silence_ms=600)
    assert result is None, (
        "drain_to_silence with 5 silent chunks at 1700 samples should NOT drain "
        "(ceil(9600/1700)=6 chunks required, only 5 provided)"
    )

    # Now add the 6th silent chunk — should drain
    with recorder._buffer_lock:
        recorder._audio_chunks.append(silent_chunk.copy())
        recorder._chunk_energies.append(0.0)

    result = recorder.drain_to_silence(min_silence_ms=600)
    assert result is not None, (
        "drain_to_silence with 6 silent chunks at 1700 samples SHOULD drain "
        "(ceil(9600/1700)=6 chunks required, 6 provided)"
    )
    recorder.stop()


def test_leading_silence_trimmed_trailing_speech_preserved(
    output_path: Path, mock_sd, mock_sf
) -> None:
    """Leading silent chunks are trimmed; speech that follows is NOT discarded.

    Regression: the old silence_end==0 branch called .clear() on both buffers,
    dropping any loud chunks that came AFTER the leading silence run.
    """
    from scarecrow.config import Config

    cfg = Config(
        SAMPLE_RATE=16000,
        RECORDING_SAMPLE_RATE=16000,
        VAD_MIN_SILENCE_MS=750,
    )
    recorder = AudioRecorder(output_path, sample_rate=16000, cfg=cfg)
    recorder.start()

    # At 16000 Hz with 1600-sample chunks (0.1 s each):
    # min_silent_chunks = ceil(750 ms / 100 ms) = 8.
    # Buffer layout: 8 silent chunks then 2 loud chunks (total 1.0 s).
    # Scanning backward hits loud chunks first (resets consecutive count),
    # then 8 silent chunks → silence_end = 0, consecutive_silent = 8.
    loud_chunk = np.full((1600, 1), 16000, dtype="int16")
    silent_chunk = np.zeros((1600, 1), dtype="int16")
    n_silent = 8
    n_loud = 2

    with recorder._buffer_lock:
        for _ in range(n_silent):
            recorder._audio_chunks.append(silent_chunk.copy())
            recorder._chunk_energies.append(0.0)
        for _ in range(n_loud):
            recorder._audio_chunks.append(loud_chunk.copy())
            recorder._chunk_energies.append(0.5)

    result = recorder.drain_to_silence()

    # Must return None (the silence boundary is at the start — no segment to emit)
    assert result is None, (
        "drain_to_silence should return None when silence is at start"
    )
    # The loud chunks that followed the silence MUST still be in the buffer
    assert len(recorder._audio_chunks) == n_loud, (
        f"Expected {n_loud} loud chunks remaining, got {len(recorder._audio_chunks)}"
    )
    assert len(recorder._chunk_energies) == n_loud
    recorder.stop()
