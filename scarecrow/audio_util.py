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

import logging
import math
import threading
import time
from collections import deque
from itertools import pairwise

import numpy as np

from scarecrow.source_span_buffer import (
    SourceDrain,
    SourceSpan,
    source_drain,
    unknown_span,
)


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


def frame_rms(samples: np.ndarray) -> float:
    """RMS of one float32 frame, computed in float64 (the convention every
    per-chunk energy in this codebase follows: ``AudioRecorder``'s callback,
    ``EchoCancelledCapture._process_frame``, ``CorpusReplayMic``)."""
    return float(np.sqrt(np.mean(samples.astype(np.float64) ** 2)))


class ResidualEchoReference:
    """Convert a post-AEC chunk energy into the energy attributable to the
    near end (the person at the mic), by discounting the part explained by
    what the speakers were playing.

    Why (TASKS.md row 0t, 2026-09-05): AEC3 does not cancel speaker
    playback completely. Measured on a real session (offline AEC3 replay
    of ``2026-09-04_12-51-29``, drift-corrected), the cleaned mic's 200 ms
    envelope still correlates 0.72 with the system-audio envelope, and the
    residual sits at 3-37% of the far-end level (p10-p90 of the
    cleaned/far ratio while playback is loud). That residual is far above
    the 0.003 mic silence threshold, so while a podcast plays the mic VAD
    never finds a 1250 ms pause, falls through to the 30 s hard drain, and
    hands Whisper 30 s of echo residue, which it transcribes as "mm",
    "yeah", "yes". When playback pauses the same mic sits at about
    -56 dBFS: the room itself is quiet. An ambient noise-floor estimator
    would therefore land at the existing threshold and change nothing.

    The far-end signal is available in ``_process_frame`` at the moment
    the energy is computed, so the fix is to score each chunk by
    ``max(0, cleaned_rms - leak_ratio * far_env)`` where ``far_env`` is a
    causal trailing maximum of the far-end RMS over the last
    ``tail_chunks`` frames. The trailing max covers the acoustic path
    delay plus reverberant tail (117 ms bulk delay measured on the same
    session), so an echo that arrives after the far-end frame that caused
    it is still discounted. Every downstream consumer (``ChunkBuffer``'s
    silence scan, the speech-ratio gate, the low-floor rescue, the
    absolute-energy floor) keeps working unchanged on the adjusted energy;
    the audio samples themselves are never modified.

    A ``leak_ratio`` of ``0.0`` is the disable override: the cleaned
    energy passes through untouched, which is also what happens whenever
    the far end is silent (no system audio, or a quiet passage) -- so the
    non-echo case is byte-for-byte the pre-0t behaviour.

    Not thread-safe by design: exactly one caller (the aec-processing
    thread) feeds it, in frame order.
    """

    def __init__(self, *, leak_ratio: float, tail_chunks: int) -> None:
        if not math.isfinite(leak_ratio) or leak_ratio < 0:
            raise ValueError(
                f"leak_ratio must be a non-negative, finite number, got {leak_ratio!r}"
            )
        if tail_chunks < 1:
            raise ValueError(f"tail_chunks must be >= 1, got {tail_chunks!r}")
        self._leak_ratio = float(leak_ratio)
        self._far_history: deque[float] = deque(maxlen=int(tail_chunks))

    @property
    def leak_ratio(self) -> float:
        return self._leak_ratio

    @property
    def tail_chunks(self) -> int:
        return self._far_history.maxlen or 1

    def far_envelope(self) -> float:
        """Trailing maximum of the far-end energies seen so far (0.0 before
        the first frame)."""
        return max(self._far_history) if self._far_history else 0.0

    def near_energy(self, cleaned_energy: float, far_energy: float) -> float:
        """Record *far_energy* for this frame and return the near-end
        attributable energy for *cleaned_energy*.

        Args:
            cleaned_energy: RMS of the post-AEC near-end frame.
            far_energy: RMS of the far-end (speaker reference) frame that
                was fed to the AEC alongside it.
        """
        self._far_history.append(float(far_energy))
        if self._leak_ratio == 0.0:
            return float(cleaned_energy)
        discounted = float(cleaned_energy) - self._leak_ratio * self.far_envelope()
        return discounted if discounted > 0.0 else 0.0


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

    def __init__(
        self,
        src_sr: int,
        dst_sr: int,
        *,
        input_format: str,
        drain_logger: logging.Logger | None = None,
    ) -> None:
        self._src_sr = src_sr
        self._dst_sr = dst_sr
        self._input_format = input_format
        self._drain_logger = drain_logger
        self._chunks: list[np.ndarray] = []
        self._energies: list[float] = []
        self._spans: list[SourceSpan] = []
        self._callback_entry_ns: list[int | None] = []
        self._lock = threading.Lock()

    def append(
        self,
        chunk: np.ndarray,
        energy: float,
        *,
        callback_entry_ns: int | None = None,
    ) -> None:
        """Append legacy PCM with explicit unknown source metadata. Thread-safe."""
        self.append_with_spans(chunk, energy, callback_entry_ns=callback_entry_ns)

    def append_with_spans(
        self,
        chunk: np.ndarray,
        energy: float,
        spans: SourceSpan | None = None,
        *,
        callback_entry_ns: int | None = None,
    ) -> None:
        """Append detached PCM with source and optional host callback timing."""
        chunk = np.array(chunk, copy=True)
        if chunk.ndim not in (1, 2) or len(chunk) == 0:
            raise ValueError("chunk must contain positive frame-axis extent")
        channels = 1 if chunk.ndim == 1 else chunk.shape[1]
        if spans is None:
            spans = unknown_span(len(chunk), self._src_sr, channels)
        if not isinstance(spans, SourceSpan) or spans.frame_count != len(chunk):
            raise ValueError("source span/chunk frame mismatch")
        if any(
            e.context.sample_rate != self._src_sr
            or len(e.context.channel_layout) != channels
            for e in spans.envelopes
        ):
            raise ValueError("source span/chunk format mismatch")
        with self._lock:
            # Validate prospective order before mutating any of the parallel lists.
            from scarecrow.source_span_buffer import FrozenSpanMap, normalize_legacy

            envelopes = tuple(
                e for span in (*self._spans, spans) for e in span.envelopes
            )
            FrozenSpanMap(normalize_legacy(envelopes))
            self._chunks.append(chunk)
            self._energies.append(energy)
            self._spans.append(spans)
            stamp = callback_entry_ns
            self._callback_entry_ns.append(
                stamp if type(stamp) is int and stamp > 0 else None
            )

    def drain_before_callback(self, boundary_ns: int):
        """Drain chunks with callback-entry stamps strictly before a boundary.

        The proof uses only the shared monotonic clock. Missing or unordered
        stamps leave the buffer untouched so callers can retain raw capture.
        """
        if type(boundary_ns) is not int or boundary_ns <= 0:
            return None, "invalid-boundary"
        with self._lock:
            if not self._chunks:
                return None, "proven"
            stamps = self._callback_entry_ns
            if len(stamps) != len(self._chunks) or any(
                type(stamp) is not int or stamp <= 0 for stamp in stamps
            ):
                return None, "untimed"
            if any(left > right for left, right in pairwise(stamps)):
                return None, "unordered"
            prefix_count = next(
                (index for index, stamp in enumerate(stamps) if stamp >= boundary_ns),
                len(stamps),
            )
            if prefix_count == 0:
                return None, "proven"
            chunks = self._chunks[:prefix_count]
            energies = list(self._energies[:prefix_count])
            spans = list(self._spans[:prefix_count])
            del self._chunks[:prefix_count]
            del self._energies[:prefix_count]
            del self._spans[:prefix_count]
            del self._callback_entry_ns[:prefix_count]
        audio = self._finalize(chunks)
        return (
            source_drain(audio, energies, spans, self._src_sr, self._dst_sr),
            "proven",
        )

    def callback_relation(self, boundary_ns: int) -> str:
        """Classify buffered callbacks against a shared monotonic boundary."""
        if type(boundary_ns) is not int or boundary_ns <= 0:
            return "invalid-boundary"
        with self._lock:
            if not self._chunks:
                return "empty"
            stamps = self._callback_entry_ns
            if len(stamps) != len(self._chunks) or any(
                type(stamp) is not int or stamp <= 0 for stamp in stamps
            ):
                return "untimed"
            if any(left > right for left, right in pairwise(stamps)):
                return "unordered"
            if any(stamp < boundary_ns for stamp in stamps):
                return "older"
            if all(stamp > boundary_ns for stamp in stamps):
                return "newer"
            return "boundary"

    def discard_at_or_after_callback(self, boundary_ns: int) -> tuple[int, str]:
        """Discard only a fully timed buffer newer than a callback boundary."""
        if type(boundary_ns) is not int or boundary_ns <= 0:
            return 0, "invalid-boundary"
        with self._lock:
            stamps = self._callback_entry_ns
            if len(stamps) != len(self._chunks) or any(
                type(stamp) is not int or stamp <= boundary_ns for stamp in stamps
            ):
                return 0, "proven" if not self._chunks else "not-newer"
            if any(left > right for left, right in pairwise(stamps)):
                return 0, "unordered"
            frames = sum(len(chunk) for chunk in self._chunks)
            self._chunks.clear()
            self._energies.clear()
            self._spans.clear()
            self._callback_entry_ns.clear()
            return frames, "proven"

    def energies_snapshot(self) -> tuple[float, ...]:
        """Return a lock-safe energy-only snapshot without draining audio."""
        with self._lock:
            return tuple(self._energies)

    def clear(self) -> None:
        """Discard all buffered audio. Thread-safe."""
        with self._lock:
            self._chunks.clear()
            self._energies.clear()
            self._spans.clear()
            self._callback_entry_ns.clear()

    def _finalize(self, chunks: list[np.ndarray]) -> np.ndarray:
        return finalize_audio(
            chunks, self._src_sr, self._dst_sr, input_format=self._input_format
        )

    def _drain_all(
        self, metadata: bool
    ) -> tuple[np.ndarray, list[float]] | SourceDrain | None:
        with self._lock:
            if not self._chunks:
                return None
            chunks = self._chunks.copy()
            energies = list(self._energies)
            spans = list(self._spans)
            self._chunks.clear()
            self._energies.clear()
            self._spans.clear()
            self._callback_entry_ns.clear()
        audio = self._finalize(chunks)
        return (
            source_drain(audio, energies, spans, self._src_sr, self._dst_sr)
            if metadata
            else (audio, energies)
        )

    def drain_buffer(self) -> np.ndarray | None:
        """Return accumulated PCM, preserving the legacy return shape."""
        result = self._drain_all(False)
        return None if result is None else result[0]

    def drain_buffer_with_energies(self) -> tuple[np.ndarray, list[float]] | None:
        """Flush PCM and input chunk energies, preserving the legacy shape."""
        return self._drain_all(False)

    def drain_buffer_with_spans(self) -> SourceDrain | None:
        """Flush one immutable PCM/energy/source mapping snapshot."""
        return self._drain_all(True)

    def drain_to_silence_with_spans(
        self,
        silence_threshold: float,
        min_silence_ms: int,
        max_buffer_seconds: float,
        min_buffer_seconds: float | None = None,
    ) -> SourceDrain | None:
        """Use the existing VAD selection with source metadata paired atomically."""
        return self._drain_to_silence(
            silence_threshold,
            min_silence_ms,
            max_buffer_seconds,
            min_buffer_seconds,
            metadata=True,
        )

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
        return self._drain_to_silence(
            silence_threshold,
            min_silence_ms,
            max_buffer_seconds,
            min_buffer_seconds,
            metadata=False,
        )

    def _drain_to_silence(
        self,
        silence_threshold: float,
        min_silence_ms: int,
        max_buffer_seconds: float,
        min_buffer_seconds: float | None,
        *,
        metadata: bool,
    ) -> tuple[np.ndarray, list[float]] | SourceDrain | None:
        if min_buffer_seconds is None:
            min_buffer_seconds = _DEFAULT_MIN_BUFFER_SECONDS
        logger = self._drain_logger
        debug_drain = logger is not None and logger.isEnabledFor(logging.DEBUG)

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

            callback_stamps = self._callback_entry_ns
            if silence_end is not None:
                if silence_end == 0:
                    # The silence run reaches the start of the buffer.
                    # Trim only the leading silent chunks; keep any speech
                    # that follows so we don't drop the user's first words.
                    drain_end = min(consecutive_silent, n_chunks)
                    self._chunks = self._chunks[drain_end:]
                    self._energies = self._energies[drain_end:]
                    self._spans = self._spans[drain_end:]
                    self._callback_entry_ns = self._callback_entry_ns[drain_end:]
                    return None
                # Drain through the silence (include silent chunks so
                # we don't clip words that fade into the silence gap)
                winning_reason = "silence"
                drain_end = min(silence_end + consecutive_silent, n_chunks)
                chunks = self._chunks[:drain_end]
                energies = list(self._energies[:drain_end])
                spans = list(self._spans[:drain_end])
                self._chunks = self._chunks[drain_end:]
                self._energies = self._energies[drain_end:]
                self._spans = self._spans[drain_end:]
                self._callback_entry_ns = self._callback_entry_ns[drain_end:]
            elif total_seconds >= max_buffer_seconds:
                # Hard drain — continuous speech exceeded max
                winning_reason = "time_limit"
                chunks = self._chunks.copy()
                energies = list(self._energies)
                spans = list(self._spans)
                self._chunks.clear()
                self._energies.clear()
                self._spans.clear()
                self._callback_entry_ns = []
            else:
                # Not enough silence yet, keep accumulating
                return None

        audio = self._finalize(chunks)
        if debug_drain and logger is not None:
            speech_stamp = next(
                (
                    stamp
                    for energy, stamp in zip(energies, callback_stamps, strict=False)
                    if energy >= silence_threshold
                ),
                None,
            )
            elapsed_ns = (
                time.monotonic_ns() - speech_stamp if speech_stamp is not None else -1
            )
            speech_to_batch = (
                f"{elapsed_ns / 1_000_000_000:.3f}" if elapsed_ns > 0 else "unknown"
            )
            logger.debug(
                "mic_silence_drain reason=%s threshold=%.6f speech_to_batch_s=%s",
                winning_reason,
                silence_threshold,
                speech_to_batch,
            )
        return (
            source_drain(audio, energies, spans, self._src_sr, self._dst_sr)
            if metadata
            else (audio, energies)
        )

    @property
    def buffer_seconds(self) -> float:
        """Current buffer duration in seconds."""
        with self._lock:
            if not self._chunks:
                return 0.0
            return sum(len(c) for c in self._chunks) / self._src_sr
