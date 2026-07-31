"""Unit tests for the corpus replay injection seam (Task C.3).

Hermetic: no daemon, no STT model load, no CoreAudio. Exercises
``CorpusReplayMic`` from ``scripts/corpus_replay.py`` against a synthetic
float32 array (built directly, never via a WAV round-trip) to verify the
seam pushes audio through the REAL ``scarecrow.audio_util.ChunkBuffer``
drain logic faithfully: no resampling artifacts, and the drained buffers
concatenate back to the original input.
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest

# Mirror the import mechanism from tests/test_cleanup.py /
# tests/test_efficacy_corpus_schema.py.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from corpus_replay import CorpusReplayMic  # noqa: E402

from scarecrow.aec_capture import APM_SAMPLE_RATE, FRAME_SAMPLES  # noqa: E402
from scarecrow.config import Config  # noqa: E402

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _sine_burst_plus_silence(
    *,
    burst_seconds: float = 1.0,
    silence_seconds: float = 2.0,
    amplitude: float = 0.5,
    freq_hz: float = 440.0,
) -> np.ndarray:
    """A speech-loud sine burst followed by true digital silence.

    Lengths are chosen as exact multiples of FRAME_SAMPLES (160) so no
    trailing partial frame is dropped by CorpusReplayMic's frame-splitting
    -- see its ``_split_frames`` docstring -- which would otherwise make an
    exact concatenation comparison against the original input impossible.
    """
    burst_samples = int(burst_seconds * APM_SAMPLE_RATE)
    silence_samples = int(silence_seconds * APM_SAMPLE_RATE)
    assert burst_samples % FRAME_SAMPLES == 0
    assert silence_samples % FRAME_SAMPLES == 0

    t = np.arange(burst_samples, dtype=np.float64) / APM_SAMPLE_RATE
    burst = (amplitude * np.sin(2 * np.pi * freq_hz * t)).astype(np.float32)
    silence = np.zeros(silence_samples, dtype=np.float32)
    return np.concatenate([burst, silence])


# ---------------------------------------------------------------------------
# Construction / basic surface
# ---------------------------------------------------------------------------


def _feed_everything(mic: CorpusReplayMic) -> None:
    """Drive a CorpusReplayMic's incremental feed to exhaustion.

    ``CorpusReplayMic`` no longer appends the whole clip at construction
    time (see ``scripts/corpus_replay.py``'s module docstring "DEVIATION"
    section) -- frames only enter the owned ChunkBuffer via
    ``feed_next_interval()``, one VAD_POLL_INTERVAL_MS batch at a time.
    Tests that want the full clip sitting in the buffer (as opposed to
    exercising ``iter_drained_buffers()``'s interleaved feed+drain
    behavior) must drive the feed to exhaustion first.
    """
    while mic.feed_next_interval():
        pass


def test_construct_from_numpy_array_no_resample() -> None:
    """A CorpusReplayMic built from an array must not alter sample values."""
    audio = _sine_burst_plus_silence()
    cfg = Config()
    mic = CorpusReplayMic(audio, cfg=cfg)

    # cfg.SAMPLE_RATE defaults to APM_SAMPLE_RATE (16000) -- the internal
    # ChunkBuffer is constructed at src_sr == dst_sr, so a drain never hits
    # the resample branch in finalize_audio.
    assert cfg.SAMPLE_RATE == APM_SAMPLE_RATE

    _feed_everything(mic)
    drained = mic.drain_buffer()
    # Nothing has been drained yet via drain_to_silence, so a bare
    # drain_buffer() after feeding everything in must return the whole
    # clip, unchanged.
    assert drained is not None
    assert len(drained) == len(audio)
    assert np.allclose(drained, audio, atol=1e-6)


def test_drain_to_silence_returns_tuple_shape() -> None:
    audio = _sine_burst_plus_silence()
    mic = CorpusReplayMic(audio, cfg=Config())

    _feed_everything(mic)
    result = mic.drain_to_silence()
    assert result is not None
    drained_audio, chunk_energies = result
    assert isinstance(drained_audio, np.ndarray)
    assert isinstance(chunk_energies, list)
    assert all(isinstance(e, float) for e in chunk_energies)
    # The burst is followed by >= min_silence_ms of true silence, so a
    # drain point must be found once the whole clip has been fed in.
    assert len(drained_audio) > 0


def test_drain_buffer_none_when_empty() -> None:
    mic = CorpusReplayMic(np.zeros(0, dtype=np.float32), cfg=Config())
    assert mic.feed_next_interval() is False
    assert mic.drain_buffer() is None
    assert mic.drain_to_silence() is None


def test_feed_next_interval_matches_poll_cadence() -> None:
    """Each feed_next_interval() call must append exactly one
    VAD_POLL_INTERVAL_MS batch worth of audio -- the whole point of the
    incremental-feed redesign (see corpus_replay.py's "DEVIATION" section):
    replay must reproduce the live app's poll cadence, not preload
    everything at once."""
    audio = _sine_burst_plus_silence(burst_seconds=1.0, silence_seconds=2.0)
    cfg = Config()
    mic = CorpusReplayMic(audio, cfg=cfg)

    assert mic.buffer_seconds == 0.0
    assert mic.feed_next_interval() is True
    assert mic.buffer_seconds == pytest.approx(cfg.VAD_POLL_INTERVAL_MS / 1000)


def test_buffer_seconds_reflects_loaded_clip() -> None:
    audio = _sine_burst_plus_silence(burst_seconds=1.0, silence_seconds=2.0)
    mic = CorpusReplayMic(audio, cfg=Config())
    _feed_everything(mic)
    assert mic.buffer_seconds == len(audio) / APM_SAMPLE_RATE


# ---------------------------------------------------------------------------
# iter_drained_buffers -- full-clip reconstruction
# ---------------------------------------------------------------------------


def test_iter_drained_buffers_reconstructs_full_clip() -> None:
    """Concatenating every drained buffer must equal the original input,
    exactly (no resampling artifacts -- construction already asserts
    src_sr == dst_sr for this Config)."""
    audio = _sine_burst_plus_silence(burst_seconds=1.0, silence_seconds=2.0)
    mic = CorpusReplayMic(audio, cfg=Config())

    pieces = [chunk for chunk, _energies in mic.iter_drained_buffers()]
    assert len(pieces) > 0
    reconstructed = np.concatenate(pieces)

    assert len(reconstructed) == len(audio)
    assert np.allclose(reconstructed, audio, atol=1e-6)


def test_iter_drained_buffers_exhausts_buffer() -> None:
    """After iterating all drained buffers, nothing is left to drain."""
    audio = _sine_burst_plus_silence(burst_seconds=1.0, silence_seconds=2.0)
    mic = CorpusReplayMic(audio, cfg=Config())

    list(mic.iter_drained_buffers())

    assert mic.buffer_seconds == 0.0
    assert mic.drain_buffer() is None


def test_iter_drained_buffers_yields_final_tail_without_silence_boundary() -> None:
    """A clip with no trailing silence boundary must still surface its
    audio via the final drain_buffer() fallback, not be silently dropped."""
    # All speech, no silence -- never reaches a silence-boundary drain
    # point, and (being short) never crosses VAD_MAX_BUFFER_SECONDS either.
    burst_samples = FRAME_SAMPLES * 100  # short: well under any hard-drain floor
    t = np.arange(burst_samples, dtype=np.float64) / APM_SAMPLE_RATE
    audio = (0.5 * np.sin(2 * np.pi * 440.0 * t)).astype(np.float32)

    mic = CorpusReplayMic(audio, cfg=Config())
    pieces = [chunk for chunk, _energies in mic.iter_drained_buffers()]

    assert len(pieces) == 1
    reconstructed = np.concatenate(pieces)
    assert len(reconstructed) == len(audio)
    assert np.allclose(reconstructed, audio, atol=1e-6)


def test_iter_drained_buffers_yields_many_short_windows_for_quiet_clip() -> None:
    """Regression test for the preload-everything bug this module was
    reworked to fix (see corpus_replay.py's "DEVIATION" section).

    A long, homogeneously-quiet clip fed to the live poll cadence must
    come out as a STREAM of short (~1.3s-ish) drained buffers -- one per
    VAD_MIN_SILENCE_MS-ish worth of accumulated backlog -- never as one
    giant buffer covering the whole clip. Preloading the entire clip into
    the ChunkBuffer before any drain call collapses this into a single
    buffer instead (proven against the real ~62s EXPECTED_SILENCE corpus
    clip: 1 buffer / 0 hallucinations before the fix, 46 short buffers
    after).
    """
    ten_seconds = (10 * APM_SAMPLE_RATE // FRAME_SAMPLES) * FRAME_SAMPLES
    audio = np.zeros(ten_seconds, dtype=np.float32)

    mic = CorpusReplayMic(audio, cfg=Config())
    pieces = [chunk for chunk, _energies in mic.iter_drained_buffers()]

    # A single preloaded drain would yield exactly 1 buffer; the live poll
    # cadence must instead yield several short ones.
    assert len(pieces) > 3
    for chunk in pieces:
        assert len(chunk) / APM_SAMPLE_RATE < 2.0

    reconstructed = np.concatenate(pieces)
    assert len(reconstructed) == len(audio)
