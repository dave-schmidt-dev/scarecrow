"""Aggregate system-audio ingestion and fencing.

State and writer ownership remain in SystemAudioCapture.
"""

from __future__ import annotations

import queue
import time

import numpy as np

# Legacy direct fence budget; source stop supplies its shared absolute deadline.
INGEST_FENCE_TIMEOUT_SECONDS = 2.0


class SystemAudioIngestionMixin:
    """Ingest aggregate frames using the capture owner state."""

    def ingest_frames(self, mono_f32: np.ndarray) -> None:
        """Ingest mono aggregate frames without performing blocking I/O.

        ``mono_f32`` is the raw aggregate signal at ``self._sample_rate``.
        The archive receives pre-gain PCM16 mono samples; gain is applied only
        to the meters and transcription buffer.  The bounded writer handoff
        is deliberately ``put_nowait`` so an AEC callback never waits on disk.
        """
        with self._lock:
            if not self._recording or self._source_closing:
                return
            # Cover policy admission and conversion as well as queue/meter work.
            self._ingest_inflight += 1
        try:
            boundary = self._routing_boundary
            if boundary is not None:
                with boundary.raw_admission() as allowed:
                    if allowed:
                        self._ingest_authorized_frames(mono_f32)
                        return
                boundary.callback(
                    np.asarray(mono_f32).reshape(-1), self._ingest_authorized_frames
                )
                return
            self._ingest_authorized_frames(mono_f32)
        finally:
            self._end_ingest()

    def _ingest_authorized_frames(self, mono_f32):
        frames = np.asarray(mono_f32, dtype=np.float32).reshape(-1)
        if frames.size == 0:
            return
        raw = np.clip(frames * 32768.0, -32768.0, 32767.0).astype(np.int16)
        self._ingest_int16(raw)

    def _end_ingest(self) -> None:
        """Retire one in-flight ingestion and wake a waiting ``stop()``."""
        with self._ingest_idle:
            self._ingest_inflight -= 1
            if self._ingest_inflight <= 0:
                self._ingest_idle.notify_all()

    def _fence_ingestion(self, deadline: float | None = None) -> bool:
        """Shut the ingest gate, then wait out ingestion already past it.

        Admission covers the entire public call, including routing-boundary
        admission, conversion, queue handoff and meter/transcription tail.
        A failed fence never authorizes writer signalling or resource release.
        """
        if deadline is None:
            deadline = time.monotonic() + INGEST_FENCE_TIMEOUT_SECONDS
        if not self._lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            return False
        try:
            self._recording = False
            while self._ingest_inflight > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._ingest_idle.wait(remaining)
            return True
        finally:
            self._lock.release()

    def _ingest_int16(self, raw: np.ndarray) -> None:
        """Queue mono PCM16 frames and update the transcription buffer."""
        archive_data = raw

        # Public admission stays counted until this accepted handoff and its
        # tail finish. Stop cannot signal the writer until that count is zero.
        with self._lock:
            paused = self._paused
            now = time.monotonic()
            with self._progress_lock:
                if self._ingest_count == 0:
                    self._first_ingest_at = now
                self._last_ingest_at = now
                self._ingest_count += 1
            if paused:
                archive_data = np.zeros_like(archive_data)
            # raw holds pre-gain audio and is written to disk so replaying the
            # archive produces the same signal levels as the live session.
            clock = self._clock
            ticket = clock.prepare(len(raw), audible=not paused) if clock else None
            queued = True
            try:
                item = ("silence" if paused else "audio", archive_data)
                self._write_queue.put_nowait((*item, None, ticket) if ticket else item)
            except queue.Full:
                queued = False
                self._frames_dropped += 1
            span = (
                ticket.span
                if ticket and queued
                else (clock.discard(ticket) if ticket else None)
            )

        if not paused:
            self._ingest_tail(raw, span) if span is not None else self._ingest_tail(raw)

    def _ingest_tail(self, raw: np.ndarray, span=None) -> None:
        """Meter + transcription-buffer work that follows the writer hand-off.

        Runs outside the handoff lock while public source admission remains
        counted. None of this work may reach the writer.
        """
        # Apply gain to a separate copy used only for the transcription
        # buffer and peak meter.
        gain = self._gain
        if gain != 1.0:
            data_copy = np.clip(raw.astype(np.int32) * gain, -32768, 32767).astype(
                np.int16
            )
        else:
            data_copy = raw

        # Peak and RMS level across the post-gain mono signal.
        samples_i32 = data_copy.astype(np.int32)
        peak = float(np.abs(samples_i32).max()) / 32768.0
        rms = float(np.sqrt(np.mean(samples_i32.astype(np.float64) ** 2))) / 32768.0
        with self._lock:
            if peak > self._held_peak:
                self._held_peak = peak
            if rms > self._held_rms:
                self._held_rms = rms

        # RMS for VAD uses pre-gain audio so thresholds stay calibrated
        # regardless of gain setting (consistent with mic recorder).
        raw_mono = raw.reshape(-1)
        rms = float(np.sqrt(np.mean((raw_mono.astype(np.float32) / 32768.0) ** 2)))

        # The aggregate is mono, so no channel downmix is required.
        mono = data_copy.reshape(-1)

        if span is None:
            self._transcription_buffer.append(mono, rms)
        else:
            self._transcription_buffer.append_with_spans(mono, rms, span)
