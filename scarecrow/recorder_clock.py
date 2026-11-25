"""Microphone source-clock seam: owner binding, chunk spans and resolution."""

from __future__ import annotations

import logging

from scarecrow.source_clock_feed import PassiveSourceClock
from scarecrow.source_clock_stamp import MIC_STAMP_METHOD


class RecorderSourceClockMixin:
    """Source-clock state of ``AudioRecorder``; the recorder owns the fields."""

    def _new_source_clock(self):
        """A fresh epoch clock that stamps callbacks at PortAudio entry."""
        if self._clock_context is None:
            return None
        return PassiveSourceClock(self._clock_context, stamp_method=MIC_STAMP_METHOD)

    def _resolve_clock(self, drain):
        clock = self._clock
        return drain if clock is None else clock.resolve(drain)

    def _buffer_chunk(
        self,
        data,
        rms,
        frames: int,
        queued: bool,
        ticket=None,
        *,
        callback_entry_ns: int | None = None,
    ) -> None:
        """Buffer one chunk with its clock span; any clock fault keeps the chunk
        as legacy explicit-unknown rather than losing transcription audio."""
        clock = self._clock
        if clock is not None:
            try:
                span = (
                    (ticket.span if queued else clock.discard(ticket))
                    if ticket
                    else clock.callback(frames, queued=queued, audible=True)
                )
                if span is not None:
                    self._buffer.append_with_spans(
                        data,
                        rms,
                        span,
                        callback_entry_ns=callback_entry_ns,
                    )
                    return
            except ValueError:
                logging.getLogger(__name__).warning(
                    "Source clock rejected a chunk; recording it as unknown"
                )
        self._buffer.append(data, rms, callback_entry_ns=callback_entry_ns)

    def drain_buffer_before_callback(self, boundary_ns: int):
        """Drain only raw chunks proven older than a shared callback boundary."""
        if type(boundary_ns) is not int or boundary_ns <= 0:
            return None, "invalid-boundary"
        with self._progress_lock:
            if any(stamp < boundary_ns for stamp in self._callbacks_inflight.values()):
                return None, "inflight"
            drain, status = self._buffer.drain_before_callback(boundary_ns)
            return self._resolve_clock(drain), status

    def buffer_callback_relation(self, boundary_ns: int) -> str:
        """Classify raw buffered callbacks without changing audio or mappings."""
        if type(boundary_ns) is not int or boundary_ns <= 0:
            return "invalid-boundary"
        with self._progress_lock:
            if any(stamp <= boundary_ns for stamp in self._callbacks_inflight.values()):
                return "inflight"
            return self._buffer.callback_relation(boundary_ns)

    def discard_buffer_after_callback(self, boundary_ns: int):
        """Drop a raw buffer only when every callback is newer than the boundary."""
        if type(boundary_ns) is not int or boundary_ns <= 0:
            return 0, "invalid-boundary"
        with self._progress_lock:
            if any(stamp <= boundary_ns for stamp in self._callbacks_inflight.values()):
                return 0, "inflight"
            return self._buffer.discard_at_or_after_callback(boundary_ns)

    def bind_source_clock(self, context, registry=None) -> None:
        """Supply the owner's clock identity; spans stay unknown until bound."""
        if self._recording:
            raise RuntimeError("cannot rebind an active source clock")
        self._clock_context = context
        self._archive_registry = registry

    @property
    def source_clock_ack(self):
        """Exact latest ledger-minted acknowledgement, or no current proof."""
        return self._clock.latest_ack if self._clock else None

    @property
    def source_clock_ledger(self):
        """Owner ledger; acknowledged object identity is never recreated."""
        return self._clock.ledger if self._clock else None
