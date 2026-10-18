"""
Breaker-probe admission/settlement, clock/sample-rate helpers, and small future-set
queries (pending/both-done/snapshot/drop) -- called from, but not the hottest path of,
submit().
"""

from __future__ import annotations

import time
from concurrent.futures import Future

from .models import BatchLossSnapshot, BatchSnapshot


class _BookkeepingMixin:
    """
    Breaker-probe admission/settlement, clock/sample-rate helpers, and small future-set
    queries (pending/both-done/snapshot/drop) -- called from, but not the hottest path
    of, submit().
    """

    def _both_done(self) -> bool:
        """Convenience wrapper: neither source has an in-flight future."""
        return not self._has_inflight("mic") and not self._has_inflight("sys")

    def _has_pending(self) -> bool:
        """app.py origin: ``bool(self._batch_futures)`` cleanup-needed gate
        (``cleanup_after_exit`` 2985, ``action_mute_mic``/``action_mute_sys``
        1964/1994)."""
        return bool(self._batch_futures)

    def _snapshot(self) -> BatchSnapshot:
        """Return the complete immutable caller-facing state projection."""
        pending = tuple(self._batch_futures)
        loss = self._loss
        loss_snapshot = BatchLossSnapshot(
            busy_skips=loss.busy_skips,
            inflight_skips=loss.inflight_skips,
            breaker_skips=loss.breaker_skips,
            stale_drops=loss.stale_drops,
            timeout_drops=loss.timeout_drops,
            transport_drops=loss.transport_drops,
            unavailable_drops=loss.unavailable_drops,
            gpu_drops=loss.gpu_drops,
            worker_drops=loss.worker_drops,
            protocol_drops=loss.protocol_drops,
            failed_drops=loss.failed_drops,
            dropped_audio_seconds=loss.dropped_audio_seconds,
        )
        active_futures = set(pending)
        for source in ("mic", "sys"):
            current = self._jobs.current[source]
            if current is not None:
                active_futures.add(current)
            active_futures.update(self._jobs.queues[source])
        return BatchSnapshot(
            generation=self._generation_value,
            pending_futures=pending,
            pending_count=len(pending),
            active_count=sum(not future.done() for future in active_futures),
            mic_busy=self._has_inflight("mic"),
            sys_busy=self._has_inflight("sys"),
            mic_window_start=self._batch_window_start,
            sys_window_start=self._sys_batch_window_start,
            low_floor_streak=self._low_floor_streak,
            low_floor_pending_count=len(self._low_floor_pending_audio),
            low_floor_pending_elapsed=self._low_floor_pending_elapsed,
            loss=loss_snapshot,
            dropped=self._dropped.snapshot(),
        )

    def _pending(self) -> list[Future[str | None]]:
        """Snapshot of in-flight futures for a teardown worker to ``.result()``
        on. app.py origin: ``_switch_input_device`` 2140.
        2479."""
        return list(self._batch_futures)

    def _drop_pending(self, futures: list[Future[str | None]] | None = None) -> None:
        """Destructive clear of in-flight batch tracking. ``_switch_input_device``
        ONLY — callers that only need a snapshot use ``pending()``.
        finding #6).

        app.py origin: ``_switch_input_device``'s ``_done``/``_err`` (2171-2172,
        2191-2192) — both unconditionally ``.clear()`` ``_batch_futures``/
        ``_batch_meta`` and (verified against current code, NOT ``_mic_future``/
        ``_sys_future``). *futures* is accepted for call-site symmetry with the
        pre-drain snapshot the caller already waited on via ``pending()``, but
        the clear itself is always total, matching the unconditional
        ``.clear()`` calls — not a selective removal.
        """
        del futures  # accepted for symmetry with pending(); clear is total.
        with self._jobs.lock:
            self._guard_terminal_mutation()
            self._jobs.clear()

    @staticmethod
    def _monotonic() -> float:
        """Clock seam shared by breaker and bounded timing diagnostics."""
        return time.monotonic()

    def _sample_rate(self) -> int:
        cfg = self._bindings.cfg
        return int(getattr(cfg, "SAMPLE_RATE", 16000) or 16000)

    def _admit_breaker_probe(self) -> bool:
        """Return True when this submission may run as the half-open probe."""
        now = self._monotonic()

        def on_open() -> None:
            self._bindings.on_warning(
                "Transcription unavailable — audio is still recording. "
                "Retrying automatically."
            )
            if self._bindings.on_status is not None:
                self._bindings.on_status("Transcription unavailable", error=True)

        return self._breaker_policy.admit(
            now,
            self._bindings.transcriber.consecutive_failures,
            on_open=on_open,
        )

    def _settle_breaker_probe(self) -> None:
        """Close the breaker on a successful probe, or back off and stay open."""
        transcriber = self._bindings.transcriber
        self._breaker_policy.settle(
            self._monotonic(),
            getattr(transcriber, "consecutive_failures", 0),
            on_restored=lambda: (
                self._bindings.on_status("Transcription restored")
                if self._bindings.on_status is not None
                else None
            ),
        )
