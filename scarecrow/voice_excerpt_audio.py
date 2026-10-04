"""Pure, explicit source-span decoding for frozen canonical PCM v1.

This module supplies no source resolver or production availability decision.
Source frames are the source sample clock; v1 never resamples.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import soundfile as sf

PCM_SPEC = "scarecrow.canonical_pcm.v1"
PCM_FORMAT = "f32le_interleaved"
ALLOWED_RATES = frozenset({16000, 24000, 44100, 48000})
MAX_SECONDS = 30


class PCMError(ValueError):
    """An explicit source span or canonical PCM violates the v1 contract."""


def require_integer(value: int, name: str, minimum: int = 0) -> None:
    """Reject fractional values and booleans without implicit conversion."""
    if type(value) is not int or value < minimum:
        raise PCMError(f"{name} must be an integer >= {minimum}")


@dataclass(frozen=True)
class PCMMetadata:
    """Immutable identity and dimensions of one canonical source span."""

    source_start_frame: int
    frame_count: int
    sample_rate: int
    channels: int
    total_bytes: int
    sha256: str
    format: str = PCM_FORMAT
    spec: str = PCM_SPEC

    def __post_init__(self) -> None:
        require_integer(self.source_start_frame, "source_start_frame")
        require_integer(self.frame_count, "frame_count", 1)
        require_integer(self.sample_rate, "sample_rate", 1)
        require_integer(self.channels, "channels", 1)
        require_integer(self.total_bytes, "total_bytes", 1)
        if self.sample_rate not in ALLOWED_RATES:
            raise PCMError("unsupported source sample rate; v1 does not resample")
        if self.channels not in (1, 2):
            raise PCMError("v1 requires one or two channels")
        if self.frame_count > MAX_SECONDS * self.sample_rate:
            raise PCMError("source span exceeds 30 seconds")
        if self.total_bytes != self.frame_count * self.bytes_per_frame:
            raise PCMError("PCM length does not match complete source frames")
        if self.format != PCM_FORMAT or self.spec != PCM_SPEC:
            raise PCMError("unsupported PCM format or spec")
        if (
            not isinstance(self.sha256, str)
            or len(self.sha256) != 64
            or any(c not in "0123456789abcdef" for c in self.sha256)
        ):
            raise PCMError("expected a lowercase whole-buffer SHA-256")

    @property
    def bytes_per_frame(self) -> int:
        """Number of interleaved float32 bytes in a complete frame."""
        return 4 * self.channels


@dataclass(frozen=True)
class CanonicalPCM:
    """An immutable bounded PCM buffer with verified metadata and digest."""

    metadata: PCMMetadata
    data: bytes

    def __post_init__(self) -> None:
        if type(self.data) is not bytes:
            raise PCMError("PCM data must be immutable bytes")
        if len(self.data) != self.metadata.total_bytes:
            raise PCMError("wrong PCM buffer length")
        if hashlib.sha256(self.data).hexdigest() != self.metadata.sha256:
            raise PCMError("whole-buffer digest mismatch")


def decode_source_span(
    path: str | Path, *, start_frame: int, frame_count: int, check=None
) -> CanonicalPCM:
    """Decode exactly one integer source span with one bounded read.

    Inspect headers, validate bounds, seek to the explicit source frame, then
    read once. Unsupported rates are rejected before decoding any samples.
    """
    checkpoint = check if check is not None else lambda: None
    checkpoint()
    require_integer(start_frame, "start_frame")
    require_integer(frame_count, "frame_count", 1)
    with sf.SoundFile(path, mode="r") as source:
        rate, channels = source.samplerate, source.channels
        if rate not in ALLOWED_RATES:
            raise PCMError("unsupported source sample rate; v1 does not resample")
        if channels not in (1, 2):
            raise PCMError("v1 requires one or two channels")
        if frame_count > MAX_SECONDS * rate:
            raise PCMError("source span exceeds 30 seconds")
        if start_frame + frame_count > source.frames:
            raise PCMError("source span is outside the source frame range")
        checkpoint()
        source.seek(start_frame)
        samples = source.read(frames=frame_count, dtype="float32", always_2d=True)
        checkpoint()
    if samples.shape != (frame_count, channels):
        raise PCMError("short source decode")
    if not np.isfinite(samples).all():
        raise PCMError("non-finite source samples")
    data = samples.astype("<f4", copy=False).tobytes(order="C")
    metadata = PCMMetadata(
        source_start_frame=start_frame,
        frame_count=frame_count,
        sample_rate=rate,
        channels=channels,
        total_bytes=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
    )
    checkpoint()
    return CanonicalPCM(metadata, data)
