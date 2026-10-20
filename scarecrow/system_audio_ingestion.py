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
        """Reserve, stage and queue without capture-to-boundary lock nesting."""
        # Host-clock receipt stamp (SYS_STAMP_METHOD), taken before the capture
        # lock but after the far-sink holder and routing-boundary admission.
        received_ns = time.monotonic_ns()
        boundary = self._routing_boundary
        epoch = boundary.staging_epoch if boundary is not None else None
        ticket = None
        try:
            with self._lock:
                paused = self._paused
                now = time.monotonic()
                with self._progress_lock:
                    if self._ingest_count == 0:
                        self._first_ingest_at = now
                    self._last_ingest_at = now
                    self._ingest_count += 1
                clock = self._clock
                ticket = (
                    clock.prepare(
                        len(raw), audible=not paused, observed_end_ns=received_ns
                    )
                    if clock
                    else None
                )
            staged = epoch is not None and not paused
            if staged and (ticket is None or not boundary.stage_ticket(ticket, epoch)):
                raise RuntimeError("routing chunk staging unavailable")
            item = (
                "silence" if paused else "audio",
                np.zeros_like(raw) if paused else raw,
            )
            if staged:
                item = (*item, None, ticket, (raw.copy(), epoch, now))
            elif ticket:
                item = (*item, None, ticket)
            with self._lock:
                self._write_queue.put_nowait(item)
            span = ticket.span if ticket else None
        except Exception as exc:
            with self._lock:
                self._frames_dropped += 1
            span = None
            if ticket is not None:
                try:
                    span = ticket.clock.discard(ticket)
                except Exception:
                    self._disk_write_failed = True
            if boundary is not None:
                boundary.fail_intake("routing reservation or queue handoff failed")
                return
            if not isinstance(exc, queue.Full):
                raise
            staged = False
        if not paused and not staged:
            self._ingest_tail(raw, span) if span is not None else self._ingest_tail(raw)

    def ingest_fenced_frames(self, count, epoch) -> bool:
        """Keep paired archive time without allowing reservation errors to escape."""
        if self._clock is None or not 0 < count <= 262144:
            return False
        return self._queue_routing_placeholder(
            count,
            {"type": "routing_placeholder", "policy_epoch": epoch},
            require_clock=True,
            observed_end_ns=time.monotonic_ns(),  # withheld callback frames
        )

    def _queue_routing_placeholder(
        self, count, event, *, require_clock=False, observed_end_ns=None
    ):
        ticket = None
        try:
            with self._lock:
                if (
                    not self._recording
                    or self._source_closing
                    or self._disk_write_failed
                    or len(self._placeholder_events) >= 600
                ):
                    raise RuntimeError("routing placeholder unavailable")
                ticket = (
                    self._clock.prepare(
                        count, audible=False, observed_end_ns=observed_end_ns
                    )
                    if self._clock
                    else None
                )
                if require_clock:
                    if ticket is None:
                        raise RuntimeError("routing placeholder clock unavailable")
                    ctx = ticket.reservation.context
                    event.update(
                        source_id=ctx.resource_incarnation,
                        segment=int(ctx.segment_id),
                        start_sample=None,
                        sample_count=count,
                        sample_rate=ctx.sample_rate,
                        capture_generation=ctx.capture_generation,
                        routing_revision=ctx.routing_revision,
                        reservation_id=ticket.reservation.receipt_id,
                        clock_epoch_id=ctx.clock_epoch_id,
                    )
                event["state"] = "queued"
                self._placeholder_events.append(event)
                self._write_queue.put_nowait(
                    ("routing_placeholder", np.zeros(count, np.int16), event, ticket)
                )
            return True
        except Exception:
            with self._lock:
                event["state"] = "queue_failed"
                self._frames_dropped += 1
            if ticket is not None:
                try:
                    ticket.clock.discard(ticket)
                except Exception:
                    self._disk_write_failed = True
            boundary = self._routing_boundary
            if boundary is not None:
                boundary.fail_intake(
                    "routing placeholder reservation or handoff failed"
                )
            return False

    def _ingest_tail(self, raw: np.ndarray, span=None) -> None:
        """Meter + transcription-buffer work that follows the writer hand-off.

        Legacy ingestion remains counted through this tail. Staged tails run
        inside the writer acknowledgement lifetime, after queue admission ends.
        This work never queues another archive write.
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
