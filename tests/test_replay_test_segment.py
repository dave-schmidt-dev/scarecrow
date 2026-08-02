"""Tests for scripts/replay_test.py's shared segment-build helper.

Covers ``_build_segment()`` — the helper extracted (P9.9.7) from what used
to be two byte-for-byte-duplicated blocks in ``replay()``: the in-loop
VAD-drain segment build and the final-drain (trailing audio) segment build.
Also exercises the final-drain path end-to-end via ``replay()`` itself,
since nothing previously covered it directly.
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf  # import the REAL soundfile before replay_test mocks it

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT / "scripts"))

from replay_test import _build_segment, replay  # noqa: E402

from scarecrow.config import Config  # noqa: E402

# ---------------------------------------------------------------------------
# _build_segment — unit tests
# ---------------------------------------------------------------------------


def test_build_segment_vad_only_computes_offset_and_appends() -> None:
    cfg = Config()
    audio = np.zeros(cfg.SAMPLE_RATE, dtype=np.float32)  # 1s of audio
    segments = []

    _build_segment(audio, 5.0, cfg, "mic", True, None, segments)

    assert len(segments) == 1
    seg = segments[0]
    assert seg["duration_s"] == 1.0
    assert seg["offset_s"] == 4.0
    assert seg["text"] == ""
    assert seg["words"] == 0


def test_build_segment_transcribes_when_not_vad_only() -> None:
    cfg = Config()
    audio = np.zeros(cfg.SAMPLE_RATE, dtype=np.float32)
    segments = []

    class FakeTranscriber:
        def transcribe_batch(self, audio, *, batch_elapsed, source, emit_callback):
            return "hello world"

    _build_segment(audio, 1.0, cfg, "mic", False, FakeTranscriber(), segments)

    assert segments[0]["text"] == "hello world"
    assert segments[0]["words"] == 2


def test_build_segment_skips_transcription_when_transcriber_none() -> None:
    """not vad_only but no transcriber wired up (e.g. Parakeet unavailable)."""
    cfg = Config()
    audio = np.zeros(cfg.SAMPLE_RATE, dtype=np.float32)
    segments = []

    _build_segment(audio, 1.0, cfg, "mic", False, None, segments)

    assert segments[0]["text"] == ""
    assert segments[0]["words"] == 0


def test_build_segment_appends_to_existing_segments_and_indexes_correctly() -> None:
    cfg = Config()
    audio = np.zeros(cfg.SAMPLE_RATE, dtype=np.float32)
    segments = [{"offset_s": 0.0, "duration_s": 1.0, "text": "", "words": 0}]

    _build_segment(audio, 3.0, cfg, "mic", True, None, segments)

    assert len(segments) == 2
    assert segments[1]["offset_s"] == 2.0


# ---------------------------------------------------------------------------
# Final-drain path — integration test via replay()
# ---------------------------------------------------------------------------


def _write_continuous_wav(path: Path, seconds: float, sr: int) -> None:
    """Write a WAV with continuous non-silent tone and no silence gaps.

    With no silence boundary and a duration well under
    ``Config.VAD_MAX_BUFFER_SECONDS`` (30s), ``drain_to_silence()`` never
    fires during replay()'s feed loop — the only segment produced comes
    from the final ``drain_buffer()`` call, exercising the code path that
    used to be a separate, untested duplicate of the in-loop block.
    """
    t = np.arange(int(seconds * sr), dtype=np.float64) / sr
    tone = (0.5 * np.sin(2 * np.pi * 220.0 * t)).astype(np.float32)
    sf.write(str(path), tone, sr)


def test_replay_final_drain_picks_up_trailing_audio(tmp_path: Path) -> None:
    cfg = Config()
    wav_path = tmp_path / "continuous.wav"
    _write_continuous_wav(wav_path, seconds=2.0, sr=cfg.RECORDING_SAMPLE_RATE)

    segments = replay(wav_path=wav_path, source="mic", cfg=cfg, vad_only=True)

    # Continuous tone, no silence: the in-loop VAD drain never fires, so
    # exactly one segment should surface — from the final drain_buffer().
    assert len(segments) == 1
    seg = segments[0]
    assert seg["duration_s"] == pytest.approx(2.0, abs=0.05)
    assert seg["offset_s"] == pytest.approx(0.0, abs=0.05)
    assert seg["text"] == ""
    assert seg["words"] == 0
