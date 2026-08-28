#!/usr/bin/env python3
"""Generate deterministic enrichment clips from synthetic base fixtures.

This generator never reads a hardware capture. The three inputs are the
synthetic files in the sibling ``aec-corpus`` directory. The speech base was
created once with the local offline ``speech-tts`` command; its provenance is
recorded in ``scripts/fixtures/audio-provenance.json``.
"""

from __future__ import annotations

import wave
from pathlib import Path

import numpy as np

_THIS_DIR = Path(__file__).resolve().parent
_SRC_DIR = _THIS_DIR.parent / "aec-corpus"
_EXPECTED_SAMPLE_RATE = 16_000


def _read_wav_int16(path: Path) -> tuple[np.ndarray, int]:
    """Read a mono 16-bit PCM WAV as float samples."""
    with wave.open(str(path), "rb") as wav_file:
        if wav_file.getnchannels() != 1 or wav_file.getsampwidth() != 2:
            raise ValueError(f"{path}: expected mono 16-bit PCM")
        sample_rate = wav_file.getframerate()
        samples = np.frombuffer(
            wav_file.readframes(wav_file.getnframes()), "<i2"
        ).astype(np.float64)
    return samples, sample_rate


def _write_wav_int16(path: Path, samples: np.ndarray, sample_rate: int) -> None:
    """Write clipped mono 16-bit PCM with a stable WAV header."""
    encoded = np.clip(np.round(samples), -32768, 32767).astype("<i2")
    with wave.open(str(path), "wb") as wav_file:
        wav_file.setnchannels(1)
        wav_file.setsampwidth(2)
        wav_file.setframerate(sample_rate)
        wav_file.writeframes(encoded.tobytes())


def _gain(samples: np.ndarray, factor: float) -> np.ndarray:
    return samples * factor


def _trim_seconds(
    samples: np.ndarray, sample_rate: int, start_s: float, end_s: float
) -> np.ndarray:
    return samples[int(start_s * sample_rate) : int(end_s * sample_rate)]


def main() -> None:
    """Regenerate five synthetic enrichment clips idempotently."""
    steady, sr_steady = _read_wav_int16(
        _SRC_DIR / "synthetic-silence-steady.wav"
    )
    pulsed, sr_pulsed = _read_wav_int16(
        _SRC_DIR / "synthetic-silence-pulsed.wav"
    )
    speech, sr_speech = _read_wav_int16(
        _SRC_DIR / "synthetic-speech-neutral.wav"
    )
    if {sr_steady, sr_pulsed, sr_speech} != {_EXPECTED_SAMPLE_RATE}:
        raise ValueError("all synthetic base fixtures must be 16 kHz mono PCM")

    outputs = {
        "synthetic-enrichment-silence-steady-gain.wav": _gain(steady, 1.2),
        "synthetic-enrichment-silence-pulsed-segment.wav": _gain(
            _trim_seconds(pulsed, _EXPECTED_SAMPLE_RATE, 10.0, 40.0), 0.6
        ),
        "synthetic-enrichment-speech-quiet.wav": _gain(speech, 0.15),
        "synthetic-enrichment-speech-segment.wav": _trim_seconds(
            speech, _EXPECTED_SAMPLE_RATE, 2.0, 7.0
        ),
        "synthetic-enrichment-speech-quieter.wav": _gain(speech, 0.10),
    }
    for name, samples in outputs.items():
        _write_wav_int16(_THIS_DIR / name, samples, _EXPECTED_SAMPLE_RATE)
        duration = len(samples) / _EXPECTED_SAMPLE_RATE
        print(f"{name}: duration={duration:.2f}s")


if __name__ == "__main__":
    main()
