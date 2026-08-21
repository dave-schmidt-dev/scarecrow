"""Hardware-free near/far processing primitives.

This module deliberately knows nothing about capture devices.  A caller owns
the audio adapter and injects a frame transform (for example, an AEC engine)
through :class:`NearFarFrameProcessor`.  The same frame pairing and VAD math
can therefore be driven by live capture, a native bridge, or a replay.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

import numpy as np

APM_SAMPLE_RATE = 16_000
FRAME_MS = 10.0
FRAME_SAMPLES = int(APM_SAMPLE_RATE * FRAME_MS / 1000)


class StreamResampler:
    """Continuous linear resampler that preserves phase across pushes."""

    def __init__(self, src_sr: int, dst_sr: int) -> None:
        if src_sr <= 0 or dst_sr <= 0:
            raise ValueError("sample rates must be positive")
        self._src_sr = src_sr
        self._dst_sr = dst_sr
        self._ratio = src_sr / dst_sr
        self._carry_sample: float | None = None
        self._total_in = 0
        self._next_out_idx = 0

    def reset(self) -> None:
        self._carry_sample = None
        self._total_in = 0
        self._next_out_idx = 0

    def push(self, block: np.ndarray) -> np.ndarray:
        """Feed one mono block and return any newly available samples."""
        if len(block) == 0:
            return np.zeros(0, dtype=np.float32)

        block64 = np.asarray(block, dtype=np.float32).reshape(-1).astype(np.float64)
        if self._carry_sample is None:
            xp = np.arange(
                self._total_in, self._total_in + len(block64), dtype=np.float64
            )
            fp = block64
        else:
            xp = np.arange(
                self._total_in - 1,
                self._total_in + len(block64),
                dtype=np.float64,
            )
            fp = np.concatenate(([self._carry_sample], block64))

        last_abs = self._total_in + len(block64) - 1
        max_out_idx = int(last_abs / self._ratio)
        if max_out_idx >= self._next_out_idx:
            out_idx = np.arange(self._next_out_idx, max_out_idx + 1)
            out = np.interp(out_idx * self._ratio, xp, fp).astype(np.float32)
            self._next_out_idx = max_out_idx + 1
        else:
            out = np.zeros(0, dtype=np.float32)

        self._carry_sample = float(block64[-1])
        self._total_in += len(block64)
        return out


FrameTransform = Callable[[np.ndarray, np.ndarray], np.ndarray | None]
DiscontinuityCallback = Callable[[int | None, int], None]


class NearFarFrameProcessor:
    """Pair resampled near/far audio into exact processing frames.

    ``on_frame`` is called in chronological order with far and near data
    represented as a single ``(near, far)`` pair.  A sequence gap resets both
    resampler carries before accepting the next pair, preventing audio from
    different epochs from being joined.  The class is safe to construct in a
    process with no audio libraries installed.
    """

    def __init__(
        self,
        source_sample_rate: int = APM_SAMPLE_RATE,
        *,
        frame_samples: int = FRAME_SAMPLES,
        on_frame: FrameTransform | None = None,
        on_discontinuity: DiscontinuityCallback | None = None,
    ) -> None:
        if frame_samples <= 0:
            raise ValueError("frame_samples must be positive")
        self.frame_samples = frame_samples
        self._target_sample_rate = APM_SAMPLE_RATE
        self._on_frame = on_frame
        self._on_discontinuity = on_discontinuity
        self._near_resampler = StreamResampler(source_sample_rate, APM_SAMPLE_RATE)
        self._far_resampler = StreamResampler(source_sample_rate, APM_SAMPLE_RATE)
        self._near_carry = np.zeros(0, dtype=np.float32)
        self._far_carry = np.zeros(0, dtype=np.float32)
        self._expected_sequence: int | None = None
        self.discontinuities = 0

    def set_source_sample_rate(self, source_sample_rate: int) -> None:
        """Change the input rate at an adapter lifecycle boundary."""
        self._near_resampler = StreamResampler(
            source_sample_rate, self._target_sample_rate
        )
        self._far_resampler = StreamResampler(
            source_sample_rate, self._target_sample_rate
        )
        self.reset()

    def reset(self) -> None:
        """Clear pending samples and start a new aligned processing epoch."""
        self._near_resampler.reset()
        self._far_resampler.reset()
        self._near_carry = np.zeros(0, dtype=np.float32)
        self._far_carry = np.zeros(0, dtype=np.float32)
        self._expected_sequence = None

    def push(
        self,
        near_block: np.ndarray,
        far_block: np.ndarray,
        *,
        sequence: int | None = None,
    ) -> list[np.ndarray]:
        """Consume one near/far block and return transformed frame outputs.

        Blocks must be paired and mono.  ``sequence`` is optional for the
        existing callback adapter; when supplied it must advance by one.
        """
        if len(near_block) != len(far_block):
            raise ValueError("near and far blocks must have equal length")
        if sequence is not None:
            if (
                self._expected_sequence is not None
                and sequence != self._expected_sequence
            ):
                previous = self._expected_sequence - 1
                self.discontinuities += 1
                self.reset()
                if self._on_discontinuity is not None:
                    self._on_discontinuity(previous, sequence)
            self._expected_sequence = sequence + 1

        near_16k = self._near_resampler.push(near_block)
        far_16k = self._far_resampler.push(far_block)
        self._near_carry = np.concatenate([self._near_carry, near_16k])
        self._far_carry = np.concatenate([self._far_carry, far_16k])

        n_frames = (
            min(len(self._near_carry), len(self._far_carry)) // self.frame_samples
        )
        outputs: list[np.ndarray] = []
        for index in range(n_frames):
            start = index * self.frame_samples
            end = start + self.frame_samples
            near_frame = self._near_carry[start:end]
            far_frame = self._far_carry[start:end]
            if self._on_frame is None:
                outputs.append(near_frame.copy())
            else:
                cleaned = self._on_frame(near_frame, far_frame)
                if cleaned is not None:
                    outputs.append(np.asarray(cleaned, dtype=np.float32))

        used = n_frames * self.frame_samples
        self._near_carry = self._near_carry[used:]
        self._far_carry = self._far_carry[used:]
        return outputs

    process_pair = push
    feed = push


@dataclass(frozen=True, slots=True)
class VADDecision:
    """Stable speech-ratio result shared by live and replay callers."""

    speech_ratio: float
    accepted: bool


def vad_decision(
    chunk_energies: Sequence[float],
    *,
    silence_threshold: float,
    min_speech_ratio: float,
) -> VADDecision:
    """Apply the recorder's half-threshold speech-ratio gate."""
    if not chunk_energies:
        return VADDecision(1.0, True)
    floor = silence_threshold * 0.5
    ratio = sum(energy >= floor for energy in chunk_energies) / len(chunk_energies)
    return VADDecision(ratio, ratio >= min_speech_ratio)


__all__ = [
    "APM_SAMPLE_RATE",
    "FRAME_MS",
    "FRAME_SAMPLES",
    "NearFarFrameProcessor",
    "StreamResampler",
    "VADDecision",
    "vad_decision",
]
