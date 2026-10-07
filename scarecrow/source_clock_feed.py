"""Passive callback-to-archive clock feed for a 1:1 archived source.

The source's transcription buffer maps one-to-one onto its archive writes.

Used by the raw mic recorder, where every callback chunk is queued to the
archive writer in order. Archive sample positions come only from the writer:
a position is published after the writer acknowledges exactly the reserved
frames (``SourceClockLedger``). Wall-clock bounds are not measured here, so
spans are ``partial`` with an explicit reason, never ``available``. Any
discontinuity (a paused-silence stretch, a full write queue) makes the next
buffer span explicit-unknown rather than bridging it.
"""

from __future__ import annotations

import threading
from collections import deque
from dataclasses import replace

from scarecrow.source_sample_clock import (
    ArchiveReservation,
    ArchiveWriteAck,
    CallbackExtent,
    ClockContext,
    SourceClockLedger,
)
from scarecrow.source_span_buffer import FrozenSpanMap, SourceDrain, SourceSpan

PROVISIONAL = "archive_reservation"
# Unresolved acknowledgements are kept for this much source audio behind the
# newest one; resolution pops them, so only drains that bypass ``resolve``
# (legacy flushes) ever reach this bound.
_FINAL_WINDOW_SECONDS = 600


class PassiveSourceClock:
    """Receipt bookkeeping for one archived source; thread-safe."""

    def __init__(self, context: ClockContext) -> None:
        self._ledger = SourceClockLedger(context)
        self._lock = threading.Lock()
        self._seq = 0
        self._next_start = 0
        self._discontinuity = False
        self._pending: deque[tuple[str, int, int, bool]] = deque()
        self._final: dict[int, object] = {}
        # Reserved frames the writer never wrote; later chunks land earlier.
        self._shortfall = 0
        self._write_gap = False

    def _unknown(self, frames: int, reason: str, evidence: str) -> SourceSpan:
        env = self._ledger.receive(self._extent(frames))
        return SourceSpan(
            (replace(env, unknown_reason=reason, evidence_kind=evidence),)
        )

    def _extent(self, frames: int) -> CallbackExtent:
        self._seq += 1
        return CallbackExtent(self._ledger.context, f"cb-{self._seq}", frames)

    def callback(
        self, frames: int, *, queued: bool, audible: bool
    ) -> SourceSpan | None:
        """Account one callback chunk; return its buffer span when ``audible``.

        ``queued`` is whether the chunk reached the archive write queue; a
        paused chunk is queued as silence (``audible`` False): it occupies
        archive positions but has no buffer entry.
        """
        if frames < 1:
            return None
        with self._lock:
            extent = self._extent(frames)
            envelope = self._ledger.receive(extent)
            if not queued:
                self._discontinuity = True
                gap = self._ledger.drop(extent.receipt_id, "archive write queue full")
                return SourceSpan((gap,)) if audible else None
            start = self._next_start
            self._next_start += frames
            reservation = f"rs-{self._seq}"
            self._ledger.reserve(
                ArchiveReservation(
                    self._ledger.context, reservation, extent.receipt_id, start, frames
                )
            )
            self._pending.append((reservation, start, frames, audible))
            if not audible:
                self._discontinuity = True
                return None
            if self._discontinuity:
                self._discontinuity = False
                return SourceSpan(
                    (
                        replace(
                            envelope,
                            unknown_reason="archive gap precedes this chunk",
                            evidence_kind="archive_discontinuity",
                        ),
                    )
                )
            return SourceSpan(
                (
                    replace(
                        envelope,
                        archive_sample_start=start,
                        unknown_reason="archive write not acknowledged",
                        evidence_kind=PROVISIONAL,
                    ),
                )
            )

    def written(self, frames_written: int, ok: bool) -> None:
        """Writer acknowledgement for the oldest queued chunk (queue order)."""
        with self._lock:
            if not self._pending:
                return
            reservation, start, frames, audible = self._pending.popleft()
            final = self._ledger.acknowledge(
                ArchiveWriteAck(
                    self._ledger.context, reservation, start, frames_written, ok
                )
            )
            if final.archive_sample_start is None:
                # The file did not grow by the reserved frames: every later
                # write lands that much earlier than its reservation.
                self._shortfall += frames - min(max(frames_written, 0), frames)
                self._write_gap = True
            elif audible and self._write_gap:
                # Same rule as any discontinuity: never bridge a failed write.
                self._write_gap = False
                final = replace(
                    final,
                    archive_sample_start=None,
                    availability="unavailable",
                    unknown_reason="archive gap precedes this chunk",
                    evidence_kind="archive_discontinuity",
                )
            elif self._shortfall:
                final = replace(final, archive_sample_start=start - self._shortfall)
            if audible:
                self._final[start] = final  # keyed by reservation, never reused
                horizon = (
                    start - _FINAL_WINDOW_SECONDS * self._ledger.context.sample_rate
                )
                while self._final and next(iter(self._final)) < horizon:
                    self._final.pop(next(iter(self._final)))

    def resolve(self, drain: SourceDrain | None) -> SourceDrain | None:
        """Replace provisional spans with their acknowledged envelopes.

        A provisional span whose write was never acknowledged loses its
        position and becomes explicit-unknown.
        """
        if drain is None:
            return None
        spans = []
        with self._lock:
            for env in drain.span_map.spans:
                if env.evidence_kind == PROVISIONAL:
                    final = self._final.pop(env.archive_sample_start, None)
                    if final is not None and final.sample_count == env.sample_count:
                        env = final
                    else:
                        env = replace(
                            env,
                            archive_sample_start=None,
                            availability="unavailable",
                        )
                spans.append(env)
        return replace(drain, span_map=FrozenSpanMap(tuple(spans)))
