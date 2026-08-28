#!/usr/bin/env python3
"""Create the deterministic non-speech members of the checked-in corpus.

The speech member is intentionally produced separately with the local
``speech-tts`` command, because TTS model availability is not part of the
project's hermetic Python environment.  This script creates only synthetic,
non-speech PCM and never reads an existing audio fixture.
"""

from __future__ import annotations

import wave
from pathlib import Path

import numpy as np

SAMPLE_RATE = 16_000
DURATION_SECONDS = 60
OUTPUT_DIR = Path(__file__).resolve().parent


def _write_wav(path: Path, samples: np.ndarray) -> None:
    """Write mono 16-bit PCM samples with a stable WAV header."""
    pcm = np.clip(samples, -1.0, 1.0)
    encoded = np.round(pcm * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(SAMPLE_RATE)
        wav_file.writeframes(encoded.tobytes())


def _steady_non_speech() -> np.ndarray:
    """Return a quiet deterministic two-tone signal with no speech content."""
    sample_count = SAMPLE_RATE * DURATION_SECONDS
    time = np.arange(sample_count, dtype=np.float64) / SAMPLE_RATE
    return 0.0008 * np.sin(2.0 * np.pi * 180.0 * time) + 0.0004 * np.sin(
        2.0 * np.pi * 360.0 * time
    )


def _pulsed_non_speech() -> np.ndarray:
    """Return deterministic quiet tone pulses separated by digital silence."""
    sample_count = SAMPLE_RATE * DURATION_SECONDS
    time = np.arange(sample_count, dtype=np.float64) / SAMPLE_RATE
    phase = np.mod(time, 5.0)
    envelope = np.where(phase < 0.35, 0.0012 * (1.0 - phase / 0.35), 0.0)
    return envelope * np.sin(2.0 * np.pi * 440.0 * time)


def main() -> None:
    """Generate both synthetic EXPECTED_SILENCE fixtures idempotently."""
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    _write_wav(OUTPUT_DIR / "synthetic-silence-steady.wav", _steady_non_speech())
    _write_wav(OUTPUT_DIR / "synthetic-silence-pulsed.wav", _pulsed_non_speech())


if __name__ == "__main__":
    main()
