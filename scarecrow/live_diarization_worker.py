"""In-child adaptation of live speaker jobs onto the shared 3.2 inference worker.

This module owns no process, adapter or model. ``voice_inference_worker`` calls
``embed_live`` for a ``live_speaker_embed`` job with the adapter it already
loaded from the pinned artifact, so excerpt and live jobs share one inference
owner. A live window is the bounded centre of the turn: the newest evidence is
cheap to embed and a long monologue cannot hold the child past its deadline.
"""

from __future__ import annotations

import numpy as np

from scarecrow.live_diarization_ipc import LIVE_MAX_SECONDS


def centre_window(samples: np.ndarray, rate: int, channels: int) -> np.ndarray:
    """Return at most ``LIVE_MAX_SECONDS`` of interleaved samples, centred."""
    frames = samples.size // channels
    keep = min(frames, LIVE_MAX_SECONDS * rate)
    start = (frames - keep) // 2
    return samples[start * channels : (start + keep) * channels]


def embed_live(adapter, samples, rate: int, channels: int, checkpoint) -> list[float]:
    """Embed the bounded live window with the already-loaded pinned adapter."""
    window = centre_window(samples, rate, channels)
    if window.size == 0:
        raise ValueError("empty live window")
    return adapter.embed(window, rate, channels, checkpoint)
