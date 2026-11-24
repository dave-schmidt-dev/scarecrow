"""Bounded, pause-aware chunks for canonical imported system audio."""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np

from scarecrow.batch_policy.policies import BatchGatePolicy
from scarecrow.config import Config

SAMPLE_RATE = 16_000
READ_BLOCK_FRAMES = SAMPLE_RATE // 10
MAX_CHUNK_SECONDS = 30
MAX_CHUNK_FRAMES = SAMPLE_RATE * MAX_CHUNK_SECONDS


@dataclass(frozen=True, slots=True)
class AudioImportChunk:
    """One contiguous source-file range selected for a daemon call."""

    start_frame: int
    end_frame: int
    pcm: np.ndarray
    energies: tuple[float, ...]


@dataclass(frozen=True, slots=True)
class _ChunkBlock:
    start_frame: int
    pcm: np.ndarray
    energy: float


class PauseAwareAudioChunker:
    """Accumulate bounded PCM and drain at production-style pause boundaries.

    Blocks remain in file order. A detected trailing pause closes the audio
    before the pause and retains the pause for the next chunk. An all-silent
    buffer is discarded without reaching STT. If continuous speech has no
    suitable pause, the 30-second hard limit drains it.
    """

    def __init__(self, cfg: Config) -> None:
        self._cfg = cfg
        self._policy = BatchGatePolicy()
        self._blocks: list[_ChunkBlock] = []
        self._min_buffer_frames = max(
            1, int(float(cfg.SYS_VAD_MIN_BUFFER_SECONDS) * SAMPLE_RATE)
        )
        self._min_silence_frames = max(
            1, math.ceil(float(cfg.SYS_VAD_MIN_SILENCE_MS) * SAMPLE_RATE / 1000)
        )

    def append(self, start_frame: int, pcm16: np.ndarray) -> list[AudioImportChunk]:
        """Add one block and return any pause- or size-bounded chunks."""
        if pcm16.ndim != 1 or pcm16.dtype != np.int16 or len(pcm16) <= 0:
            raise ValueError("audio_import_invalid_pcm_block")
        normalized = pcm16.astype(np.float32) / 32768.0
        energy = float(np.sqrt(np.mean(normalized.astype(np.float64) ** 2)))
        self._blocks.append(_ChunkBlock(start_frame, pcm16.copy(), energy))

        if self._has_trailing_pause():
            silence_start = self._trailing_silence_start()
            if silence_start == 0:
                # This buffer contains only leading/trailing silence.
                self._blocks.clear()
                return []
            return [self._take_prefix(silence_start)]
        if self._buffer_frames() >= MAX_CHUNK_FRAMES:
            return [self._take_prefix(len(self._blocks))]
        return []

    def finish(self) -> list[AudioImportChunk]:
        """Return the final bounded buffer, if any."""
        if not self._blocks:
            return []
        return [self._take_prefix(len(self._blocks))]

    def _buffer_frames(self) -> int:
        return sum(len(block.pcm) for block in self._blocks)

    def _silence_threshold(self) -> float:
        return self._policy.system_threshold(
            [block.energy for block in self._blocks], self._cfg
        )

    def _trailing_silence_start(self) -> int:
        threshold = self._silence_threshold()
        silent_frames = 0
        for index in range(len(self._blocks) - 1, -1, -1):
            block = self._blocks[index]
            if block.energy >= threshold:
                break
            silent_frames += len(block.pcm)
        if silent_frames < self._min_silence_frames:
            return len(self._blocks)
        return len(self._blocks) - math.ceil(silent_frames / READ_BLOCK_FRAMES)

    def _has_trailing_pause(self) -> bool:
        return (
            self._buffer_frames() >= self._min_buffer_frames
            and self._trailing_silence_start() < len(self._blocks)
        )

    def _take_prefix(self, count: int) -> AudioImportChunk:
        selected = self._blocks[:count]
        if not selected:
            raise ValueError("audio_import_empty_chunk")
        del self._blocks[:count]
        start = selected[0].start_frame
        end = selected[-1].start_frame + len(selected[-1].pcm)
        pcm = np.concatenate([block.pcm for block in selected])
        return AudioImportChunk(
            start_frame=start,
            end_frame=end,
            pcm=pcm,
            energies=tuple(block.energy for block in selected),
        )
