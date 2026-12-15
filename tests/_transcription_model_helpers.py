"""Shared fixtures for the transcription model selection tests."""

from __future__ import annotations

import wave
from pathlib import Path

import numpy as np

from scarecrow.audio_import_chunking import SAMPLE_RATE
from scarecrow.config import Config
from scarecrow.transcription_models import COHERE_MODEL_ID


def write_pcm16_wav(path: Path, samples: np.ndarray, rate: int = SAMPLE_RATE) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    clipped = np.clip(samples, -1.0, 1.0)
    pcm = (clipped * 32767.0).astype("<i2")
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(pcm.tobytes())


def speech_like_wave(seconds: float) -> np.ndarray:
    frames = round(seconds * SAMPLE_RATE)
    axis = np.arange(frames, dtype=np.float64) / SAMPLE_RATE
    envelope = np.choose(
        (np.arange(frames) // (SAMPLE_RATE // 10)) % 3, [0.45, 0.8, 1.0]
    )
    return (np.sin(2 * np.pi * 220 * axis) * 0.08 * envelope).astype(np.float32)


def component_cmd(gen: int, **extra: object) -> dict[str, object]:
    return {
        "command": "component_settings",
        "request_id": f"tx-{gen}",
        "payload": {"generation": gen, "deadline": 5.0, **extra},
    }


def ready_caps(
    *,
    runtime_ready: bool = True,
    asset_state: str = "installed",
) -> dict[str, object]:
    return {
        "schema": 1,
        "stt_models": [Config.PARAKEET_MODEL, COHERE_MODEL_ID],
        "cohere": {
            "runtime_ready": runtime_ready,
            "runtime_python": "/ synthetic/python" if runtime_ready else None,
            "assets": {COHERE_MODEL_ID: asset_state},
        },
    }
