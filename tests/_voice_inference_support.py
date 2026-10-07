"""Synthetic PCM and pin helpers shared by the voice inference tests."""

import hashlib

import numpy as np

from scarecrow.voice_excerpt_audio import CanonicalPCM, PCMMetadata
from scarecrow.voice_inference_protocol import AdapterPin

SYNTH = "scarecrow.voice_inference_worker:synthetic_adapter"
SOURCE_DIGEST = hashlib.sha256(b"synthetic-source").hexdigest()


def make_pcm(frames=1600, start=100, rate=16000, channels=1, seed=1) -> CanonicalPCM:
    """Deterministic float32le interleaved canonical PCM."""
    rng = np.random.default_rng(seed)
    data = rng.uniform(-0.5, 0.5, (frames, channels)).astype("<f4").tobytes()
    meta = PCMMetadata(
        source_start_frame=start,
        frame_count=frames,
        sample_rate=rate,
        channels=channels,
        total_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
    )
    return CanonicalPCM(meta, data)


def make_pin(**params) -> AdapterPin:
    """Pin for the in-repo synthetic adapter."""
    return AdapterPin(SYNTH, "synthetic-model", "rev-1", "cfg-1", params=params)
