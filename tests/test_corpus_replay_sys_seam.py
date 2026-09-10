"""Unit tests for the sys-side corpus replay seam (Task B3.1).

Hermetic: no daemon, no STT model load, no CoreAudio, no sounddevice/
soundfile import required (``CorpusReplaySysCapture`` never calls
``SystemAudioCapture.__init__``). Exercises ``CorpusReplaySysCapture``
from ``scripts/corpus_replay.py`` against a synthetic float32 array to
verify the seam pushes audio through the REAL
``scarecrow.sys_audio.SystemAudioCapture`` drain algorithms (inherited,
never reimplemented) faithfully: no resampling artifacts (beyond int16
quantization), the ``min_buffer_seconds`` guard is preserved, and the
class genuinely duck-types (via subclassing) the ``SystemAudioCapture``
surface ``scarecrow.batching`` drives.

See ``tests/test_efficacy_boundary_drain_driver.py`` for the companion
gate test: a REAL ``CorpusReplaySysCapture`` (not a mock) driven through
the Task A0.6 event driver, reproducing a known sys drain/submit sequence
at each of the four non-poll call sites.
"""

from __future__ import annotations

import sys
import wave
from pathlib import Path

import numpy as np
import pytest

# Mirror the import mechanism from tests/test_corpus_replay_seam.py.
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from corpus_replay import CorpusReplaySysCapture  # noqa: E402

from scarecrow.aec_capture import APM_SAMPLE_RATE  # noqa: E402
from scarecrow.audio_util import ChunkBuffer  # noqa: E402
from scarecrow.config import Config  # noqa: E402
from scarecrow.sys_audio import SystemAudioCapture  # noqa: E402

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _loud_clip(
    seconds: float,
    *,
    amplitude: float = 0.5,
    freq_hz: float = 440.0,
    sr: int = APM_SAMPLE_RATE,
) -> np.ndarray:
    """A continuous (no-silence-boundary) sine wave, RMS well above
    ``Config.SYS_VAD_SILENCE_THRESHOLD`` -- mirrors
    ``test_efficacy_boundary_drain_driver.py``'s ``_loud_clip`` fixture."""
    n = int(seconds * sr)
    t = np.arange(n, dtype=np.float64) / sr
    return (amplitude * np.sin(2 * np.pi * freq_hz * t)).astype(np.float32)


def _write_wav(path: Path, audio: np.ndarray, sample_rate: int) -> None:
    pcm16 = np.clip(audio * 32767.0, -32768, 32767).astype(np.int16)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm16.tobytes())


# ---------------------------------------------------------------------------
# Duck-typing / construction
# ---------------------------------------------------------------------------


def test_is_a_real_system_audio_capture() -> None:
    """CorpusReplaySysCapture subclasses SystemAudioCapture -- a stronger
    guarantee than duck-typing: it literally IS one, so batching.py's
    ``sys_cap: SystemAudioCapture | None`` type hints are satisfied for
    real, and every drain method is SystemAudioCapture's own bound method,
    never a reimplementation."""
    cap = CorpusReplaySysCapture(_loud_clip(0.5), cfg=Config())
    assert isinstance(cap, SystemAudioCapture)
    assert isinstance(cap._transcription_buffer, ChunkBuffer)
    assert not hasattr(cap, "_audio_chunks")
    assert not hasattr(cap, "_chunk_energies")
    assert not hasattr(cap, "_buffer_lock")


def test_construction_does_not_touch_hardware() -> None:
    """Constructing (and importing the module) must never require
    sounddevice/soundfile -- SystemAudioCapture.__init__ is deliberately
    never called. If construction required real hardware modules, this
    test's own collection/import would already have failed with an
    ImportError/OSError before reaching the assertion below (neither
    package is installed in the hermetic test environment)."""
    cap = CorpusReplaySysCapture(_loud_clip(0.2), cfg=Config())
    assert cap.buffer_seconds > 0.0
    assert not hasattr(cap, "_stream") or cap._stream is None


def test_preload_true_default_loads_entire_clip_immediately() -> None:
    """preload=True (the default) must append the whole clip at
    construction time -- no feed_next_interval() call required -- since
    the Task A0.6 event driver never feeds a sys_cap incrementally (see
    the class docstring)."""
    audio = _loud_clip(3.0)
    cap = CorpusReplaySysCapture(audio, cfg=Config())
    assert cap.buffer_seconds == pytest.approx(len(audio) / APM_SAMPLE_RATE)


def test_preload_false_starts_empty_and_feeds_incrementally() -> None:
    audio = _loud_clip(3.0)
    cap = CorpusReplaySysCapture(audio, cfg=Config(), preload=False)
    assert cap.buffer_seconds == 0.0

    assert cap.feed_next_interval() is True
    assert cap.buffer_seconds > 0.0
    assert cap.buffer_seconds < len(audio) / APM_SAMPLE_RATE


def test_feed_next_interval_matches_poll_cadence() -> None:
    """Mirrors CorpusReplayMic's own cadence test -- the SAME
    VAD_POLL_INTERVAL_MS drives both sys and mic ticks in the live app
    (scarecrow.batching.poll_drain drains sys then mic every tick)."""
    cfg = Config()
    audio = _loud_clip(3.0)
    cap = CorpusReplaySysCapture(audio, cfg=cfg, preload=False)

    assert cap.feed_next_interval() is True
    # Rounds to the nearest whole chunk (100ms chunks by default), so this
    # is approximate rather than exact -- unlike CorpusReplayMic's 10ms
    # FRAME_SAMPLES granularity, which divides VAD_POLL_INTERVAL_MS (150ms)
    # evenly.
    assert cap.buffer_seconds == pytest.approx(
        cfg.VAD_POLL_INTERVAL_MS / 1000, abs=0.06
    )


def test_feed_next_interval_false_once_exhausted() -> None:
    audio = _loud_clip(0.1)
    cap = CorpusReplaySysCapture(audio, cfg=Config(), preload=False)
    fed_any = False
    while cap.feed_next_interval():
        fed_any = True
    assert fed_any is True
    assert cap.feed_next_interval() is False


def test_empty_clip_never_appends_anything() -> None:
    cap = CorpusReplaySysCapture(np.zeros(0, dtype=np.float32), cfg=Config())
    assert cap.buffer_seconds == 0.0
    assert cap.drain_buffer() is None
    assert cap.drain_buffer_with_energies() is None
    assert cap.drain_to_silence() is None


# ---------------------------------------------------------------------------
# drain_buffer / drain_buffer_with_energies -- inherited verbatim
# ---------------------------------------------------------------------------


def test_drain_buffer_returns_whole_preloaded_clip() -> None:
    audio = _loud_clip(1.0)
    cap = CorpusReplaySysCapture(audio, cfg=Config())

    drained = cap.drain_buffer()
    assert drained is not None
    # Chunking is int16-quantized (100ms chunks by default) and a trailing
    # partial chunk is dropped, so length may be very slightly shorter --
    # never longer, and never off by more than one chunk.
    assert len(drained) <= len(audio)
    assert len(audio) - len(drained) < int(0.1 * APM_SAMPLE_RATE)
    # Values match up to int16 quantization noise (1/32768 per sample).
    n = len(drained)
    assert np.allclose(drained, audio[:n], atol=2.0 / 32768.0)

    # A second drain finds nothing left.
    assert cap.drain_buffer() is None


def test_drain_buffer_with_energies_shape_and_clears_buffer() -> None:
    audio = _loud_clip(1.0)
    cap = CorpusReplaySysCapture(audio, cfg=Config())

    result = cap.drain_buffer_with_energies()
    assert result is not None
    drained_audio, chunk_energies = result
    assert isinstance(drained_audio, np.ndarray)
    assert isinstance(chunk_energies, list)
    assert all(isinstance(e, float) for e in chunk_energies)
    assert len(chunk_energies) == len(cap._frames)  # every preloaded chunk
    assert len(drained_audio) > 0

    assert cap.buffer_seconds == 0.0
    assert cap.drain_buffer_with_energies() is None


def test_drain_buffer_with_energies_matches_real_callback_rms_formula() -> None:
    """Energies must be computed the same way sys_audio.py's
    ``_callback_inner`` computes them: RMS of int16-quantized samples
    normalized to [-1, 1], not the raw float32 clip's own RMS."""
    amplitude = 0.5
    audio = _loud_clip(0.5, amplitude=amplitude)
    cap = CorpusReplaySysCapture(audio, cfg=Config())

    _, chunk_energies = cap.drain_buffer_with_energies()
    # A steady-amplitude sine's per-chunk RMS should cluster tightly
    # around amplitude/sqrt(2), regardless of chunk phase.
    expected = amplitude / np.sqrt(2)
    for e in chunk_energies:
        assert e == pytest.approx(expected, abs=0.02)


def test_corpus_replay_has_identical_shared_chunk_buffer_bytes_and_energies() -> None:
    audio = _loud_clip(1.0)
    cap = CorpusReplaySysCapture(audio, cfg=Config())
    expected = ChunkBuffer(APM_SAMPLE_RATE, APM_SAMPLE_RATE, input_format="int16")
    for chunk, rms in cap._frames:
        expected.append(chunk, rms)

    actual = cap.drain_buffer_with_energies()
    expected_result = expected.drain_buffer_with_energies()
    assert actual is not None
    assert expected_result is not None
    actual_audio, actual_energies = actual
    expected_audio, expected_energies = expected_result
    assert np.array_equal(actual_audio, expected_audio)
    assert actual_energies == expected_energies


# ---------------------------------------------------------------------------
# drain_to_silence -- 4-param signature + min_buffer_seconds guard
# ---------------------------------------------------------------------------


def test_drain_to_silence_min_buffer_seconds_guard_preserved() -> None:
    """A buffer shorter than min_buffer_seconds must never drain,
    regardless of silence content -- the exact guard B3.1's task brief
    calls out by name."""
    tiny = _loud_clip(0.2)  # well under the 0.5s default guard
    cap = CorpusReplaySysCapture(tiny, cfg=Config())

    assert (
        cap.drain_to_silence(
            silence_threshold=0.01,
            min_silence_ms=750,
            max_buffer_seconds=30,
            min_buffer_seconds=0.5,
        )
        is None
    )
    # Audio must still be sitting in the buffer -- the guard blocks the
    # drain, it does not discard anything.
    assert cap.buffer_seconds > 0.0


def test_drain_to_silence_custom_min_buffer_seconds_lets_a_short_buffer_through() -> (
    None
):
    """Forwarding is faithful in both directions: lowering
    min_buffer_seconds below the clip's length must let an otherwise-too
    -short buffer hard-drain once it also clears max_buffer_seconds."""
    audio = _loud_clip(0.2)
    cap = CorpusReplaySysCapture(audio, cfg=Config())

    result = cap.drain_to_silence(
        silence_threshold=0.01,
        min_silence_ms=750,
        max_buffer_seconds=0.1,  # clip already exceeds this -> hard drain
        min_buffer_seconds=0.05,  # clip clears this too
    )
    assert result is not None
    drained_audio, _energies = result
    assert len(drained_audio) > 0


def test_drain_to_silence_finds_boundary() -> None:
    """Mirrors tests/test_sys_audio.py's own
    test_drain_to_silence_finds_boundary, driven through the replay seam's
    shared ChunkBuffer."""
    speech = _loud_clip(1.5)  # well above SYS_VAD_MIN_BUFFER_SECONDS
    silence = np.zeros(int(1.0 * APM_SAMPLE_RATE), dtype=np.float32)
    audio = np.concatenate([speech, silence])

    cap = CorpusReplaySysCapture(audio, cfg=Config())
    result = cap.drain_to_silence(
        silence_threshold=0.01,
        min_silence_ms=400,
        max_buffer_seconds=30,
        min_buffer_seconds=0.5,
    )
    assert result is not None
    drained_audio, chunk_energies = result
    assert len(drained_audio) > 0
    assert len(chunk_energies) > 0


def test_drain_to_silence_uses_real_signature_defaults_when_omitted() -> None:
    """Calling with no args at all must use SystemAudioCapture's own
    hardcoded defaults (silence_threshold=0.01, min_silence_ms=750,
    max_buffer_seconds=30, min_buffer_seconds=0.5) -- proving the 4-param
    signature is inherited verbatim, not reimplemented with different
    defaults here."""
    tiny = _loud_clip(0.2)
    cap = CorpusReplaySysCapture(tiny, cfg=Config())
    # Under the real 0.5s default min_buffer_seconds -> None.
    assert cap.drain_to_silence() is None


# ---------------------------------------------------------------------------
# WAV path construction
# ---------------------------------------------------------------------------


def test_construct_from_wav_path(tmp_path: Path) -> None:
    audio = _loud_clip(0.5)
    wav_path = tmp_path / "sys_clip.wav"
    _write_wav(wav_path, audio, APM_SAMPLE_RATE)

    cap = CorpusReplaySysCapture(wav_path, cfg=Config())
    assert cap.buffer_seconds == pytest.approx(0.5, abs=0.01)


def test_construct_from_wav_path_rejects_mismatched_sample_rate(
    tmp_path: Path,
) -> None:
    audio = _loud_clip(0.5, sr=48000)
    wav_path = tmp_path / "sys_clip_48k.wav"
    _write_wav(wav_path, audio, 48000)

    with pytest.raises(ValueError, match="48000"):
        CorpusReplaySysCapture(wav_path, cfg=Config(), sample_rate=APM_SAMPLE_RATE)
