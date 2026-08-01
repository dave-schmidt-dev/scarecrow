"""Shared audio finalize helpers.

Extracted from ``AudioRecorder._finalize_audio`` (PM-5) so the signal-level
AEC capture path (``scarecrow/aec_capture.py``, Stage C) can reuse the same
resample logic without depending on ``AudioRecorder``. The two callers differ
only in their input sample format:

- ``AudioRecorder`` buffers raw ``int16`` PortAudio callback data, so its
  chunks need the ``÷32768`` normalization to float32 before resampling.
- The AEC tap path buffers already-float32 cleaned audio (AEC3's
  ``AudioProcessingModule`` output), so it must pass through unscaled —
  applying ``÷32768`` to float32 samples already in ``[-1, 1]`` would nearly
  silence the signal.

``input_format`` makes that distinction explicit at the call site instead of
relying on callers to remember which dtype convention applies.
"""

from __future__ import annotations

import threading

import numpy as np


def finalize_audio(
    chunks: list[np.ndarray],
    src_sr: int,
    dst_sr: int,
    *,
    input_format: str,
) -> np.ndarray:
    """Concatenate buffered audio chunks into one float32 array at ``dst_sr``.

    Args:
        chunks: Audio chunks accumulated since the last drain, in
            chronological order.
        src_sr: Sample rate the chunks were captured at.
        dst_sr: Target sample rate (STT rate). When equal to ``src_sr``, no
            resampling is performed.
        input_format: ``"int16"`` for raw PortAudio callback data (scaled by
            ``÷32768`` to reach float32 ``[-1, 1]`` — what ``AudioRecorder``
            buffers), or ``"float32"`` for data already normalized to
            ``[-1, 1]`` (passthrough, no scaling — what the AEC tap path
            buffers after AEC3 processing).

    Returns:
        A 1-D float32 array, normalized to ``[-1, 1]``, resampled to
        ``dst_sr`` via linear interpolation.

    Raises:
        ValueError: if ``input_format`` is not ``"int16"`` or ``"float32"``.
    """
    if input_format not in ("int16", "float32"):
        raise ValueError(
            f"input_format must be 'int16' or 'float32', got {input_format!r}"
        )

    combined = np.concatenate(chunks, axis=0).squeeze()
    if input_format == "int16":
        audio = combined.astype(np.float32) / 32768.0
    else:
        audio = combined.astype(np.float32)

    if src_sr != dst_sr:
        duration = len(audio) / src_sr
        new_length = int(duration * dst_sr)
        old_times = np.linspace(0, duration, num=len(audio), endpoint=False)
        new_times = np.linspace(0, duration, num=new_length, endpoint=False)
        audio = np.interp(new_times, old_times, audio).astype(np.float32)

    return audio


# Buffers shorter than this are never eligible for a drain_to_silence() call,
# regardless of silence content -- the historical AudioRecorder threshold,
# preserved here as ChunkBuffer's default `min_buffer_seconds`.
_DEFAULT_MIN_BUFFER_SECONDS = 0.5


class ChunkBuffer:
    """Thread-safe VAD-drain buffer shared by ``AudioRecorder`` and
    ``EchoCancelledCapture`` (Stage C, ``scarecrow/aec_capture.py``).

    Holds raw audio chunks plus their per-chunk RMS energies and implements
    the silence-boundary drain scan used to slice buffered audio into
    STT-sized batches. Extracted verbatim from ``AudioRecorder`` (PM-...,
    Stage C Step 3.2) so the ~80-line silence-scan/leading-trim/hard-drain
    logic cannot drift between the raw mic recorder and the AEC-cleaned
    capture path — a bug fix in one used to require a matching manual port
    to the other.

    This class owns no ``Config`` — callers (``AudioRecorder`` reads its
    ``VAD_*`` fields off its own ``Config``; ``EchoCancelledCapture`` does
    the same) pass threshold values explicitly to ``drain_to_silence``.
    """

    def __init__(self, src_sr: int, dst_sr: int, *, input_format: str) -> None:
        self._src_sr = src_sr
        self._dst_sr = dst_sr
        self._input_format = input_format
        self._chunks: list[np.ndarray] = []
        self._energies: list[float] = []
        self._lock = threading.Lock()

    def append(self, chunk: np.ndarray, energy: float) -> None:
        """Append one audio chunk and its RMS energy. Thread-safe."""
        with self._lock:
            self._chunks.append(chunk)
            self._energies.append(energy)

    def clear(self) -> None:
        """Discard all buffered audio. Thread-safe."""
        with self._lock:
            self._chunks.clear()
            self._energies.clear()

    def _finalize(self, chunks: list[np.ndarray]) -> np.ndarray:
        return finalize_audio(
            chunks, self._src_sr, self._dst_sr, input_format=self._input_format
        )

    def drain_buffer(self) -> np.ndarray | None:
        """Return accumulated audio since the last drain, or None if empty."""
        with self._lock:
            if not self._chunks:
                return None
            chunks = self._chunks.copy()
            self._chunks.clear()
            self._energies.clear()

        return self._finalize(chunks)

    def drain_buffer_with_energies(self) -> tuple[np.ndarray, list[float]] | None:
        """Flush-all drain, same as ``drain_buffer``, but also returns the
        per-chunk RMS energies that ``drain_buffer`` discards.

        Returns ``(audio, chunk_energies)`` — one energy value per input
        chunk, in order — or ``None`` if the buffer is empty. Audio matches
        ``drain_buffer``'s format/rate contract (mirrors
        ``SystemAudioCapture.drain_buffer_with_energies`` — same sibling
        convention: a new method, not a return-shape change to
        ``drain_buffer``, so no existing caller needs to change).
        """
        with self._lock:
            if not self._chunks:
                return None
            chunks = self._chunks.copy()
            energies = list(self._energies)
            self._chunks.clear()
            self._energies.clear()

        return self._finalize(chunks), energies

    def drain_to_silence(
        self,
        silence_threshold: float,
        min_silence_ms: int,
        max_buffer_seconds: float,
        min_buffer_seconds: float | None = None,
    ) -> tuple[np.ndarray, list[float]] | None:
        """Drain audio up to the most recent silence boundary.

        Scans chunk energies from the end to find a run of consecutive
        silent blocks >= min_silence_ms. If found, drains up to the start
        of that silence. If no silence is found and the buffer exceeds
        max_buffer_seconds, does a hard drain of everything.

        Args:
            silence_threshold: RMS below this counts as silence.
            min_silence_ms: consecutive silence duration before a boundary
                counts as a drain point.
            max_buffer_seconds: hard-drain threshold when no silence is found.
            min_buffer_seconds: buffers shorter than this are never drained,
                regardless of silence content. Defaults to 0.5s (the
                historical ``AudioRecorder`` constant) when omitted.

        Returns:
            ``(audio, chunk_energies)`` where *chunk_energies* are the
            per-chunk RMS values for the drained audio, or ``None`` if the
            buffer is empty, too short, or has no drain point yet.
        """
        if min_buffer_seconds is None:
            min_buffer_seconds = _DEFAULT_MIN_BUFFER_SECONDS

        with self._lock:
            if not self._chunks:
                return None

            n_chunks = len(self._chunks)
            # Estimate samples per chunk from first chunk
            samples_per_chunk = len(self._chunks[0])
            total_samples = sum(len(c) for c in self._chunks)
            total_seconds = total_samples / self._src_sr

            # Need at least min_buffer_seconds of audio before we bother looking
            if total_seconds < min_buffer_seconds:
                return None

            # How many consecutive silent chunks needed
            min_silence_samples = int(self._src_sr * min_silence_ms / 1000)
            _denom = max(samples_per_chunk, 1)
            min_silent_chunks = max(1, -(-min_silence_samples // _denom))

            # Scan from end backward for a silence run
            silence_end = None
            consecutive_silent = 0
            for i in range(n_chunks - 1, -1, -1):
                if self._energies[i] < silence_threshold:
                    consecutive_silent += 1
                    if consecutive_silent >= min_silent_chunks:
                        # Drain up to the start of this silence run
                        silence_start = i
                        silence_end = silence_start
                        break
                else:
                    consecutive_silent = 0

            if silence_end is not None:
                if silence_end == 0:
                    # The silence run reaches the start of the buffer.
                    # Trim only the leading silent chunks; keep any speech
                    # that follows so we don't drop the user's first words.
                    drain_end = min(consecutive_silent, n_chunks)
                    self._chunks = self._chunks[drain_end:]
                    self._energies = self._energies[drain_end:]
                    return None
                # Drain through the silence (include silent chunks so
                # we don't clip words that fade into the silence gap)
                drain_end = min(silence_end + consecutive_silent, n_chunks)
                chunks = self._chunks[:drain_end]
                energies = list(self._energies[:drain_end])
                self._chunks = self._chunks[drain_end:]
                self._energies = self._energies[drain_end:]
            elif total_seconds >= max_buffer_seconds:
                # Hard drain — continuous speech exceeded max
                chunks = self._chunks.copy()
                energies = list(self._energies)
                self._chunks.clear()
                self._energies.clear()
            else:
                # Not enough silence yet, keep accumulating
                return None

        return self._finalize(chunks), energies

    @property
    def buffer_seconds(self) -> float:
        """Current buffer duration in seconds."""
        with self._lock:
            if not self._chunks:
                return 0.0
            return sum(len(c) for c in self._chunks) / self._src_sr
