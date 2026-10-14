"""Nonblocking reservation handoff and writer-measured raw archive positions."""

from __future__ import annotations

import threading
from collections import deque
from dataclasses import dataclass, replace

from scarecrow.source_sample_clock import (
    ArchiveReservation,
    ArchiveWriteAck,
    CallbackExtent,
    ClockContext,
    SourceClockLedger,
)
from scarecrow.source_span_buffer import FrozenSpanMap, SourceSpan

PROVISIONAL = "archive_reservation"


@dataclass(frozen=True)
class WriteTicket:
    """Exact in-process reservation, tagged before queue publication."""

    clock: object
    reservation: ArchiveReservation
    span: SourceSpan | None
    audible: bool


class PassiveSourceClock:
    """One resource epoch; queued writes cannot acknowledge another clock."""

    def __init__(self, context: ClockContext):
        self._ledger = SourceClockLedger(context)
        self._lock = threading.Lock()
        self._seq = self._next_start = 0
        self._discontinuity = self._write_gap = False
        self._pending = deque()  # compatibility for explicit sequential callers
        self._tickets = {}
        self._final = {}
        self._latest_ack = None

    @property
    def ledger(self):
        """Owner ledger for object-identity admission; never decode its evidence."""
        return self._ledger

    @property
    def latest_ack(self):
        """Exact ledger-minted latest write evidence, never a decoded copy."""
        with self._lock:
            return self._latest_ack

    def prepare(self, frames, *, audible):
        """Reserve before queue handoff; no file or hardware calls occur here."""
        if frames < 1:
            raise ValueError("invalid frames")
        with self._lock:
            self._seq += 1
            extent = CallbackExtent(self._ledger.context, f"cb-{self._seq}", frames)
            env = self._ledger.receive(extent)
            start = self._next_start
            self._next_start += frames
            reservation = ArchiveReservation(
                self._ledger.context,
                f"rs-{self._seq}",
                extent.receipt_id,
                start,
                frames,
            )
            self._ledger.reserve(reservation)
            span = None
            if audible:
                if self._discontinuity:
                    env = replace(
                        env,
                        unknown_reason="archive gap precedes this chunk",
                        evidence_kind="archive_discontinuity",
                    )
                    self._discontinuity = False
                else:
                    env = replace(
                        env, archive_sample_start=start, evidence_kind=PROVISIONAL
                    )
                span = SourceSpan((env,))
            else:
                self._discontinuity = True
            ticket = WriteTicket(self, reservation, span, audible)
            self._tickets[reservation.receipt_id] = ticket
            return ticket

    def discard(self, ticket):
        """A full queue leaves an explicit gap; retain no unaccepted reservation."""
        with self._lock:
            if self._tickets.pop(ticket.reservation.receipt_id, None) is not ticket:
                raise ValueError("stale queue ticket")
            self._discontinuity = True
            env = self._ledger.drop(
                ticket.reservation.callback_receipt_id, "archive write queue full"
            )
            return SourceSpan((env,)) if ticket.audible else None

    def callback(self, frames, *, queued, audible):
        if frames < 1:
            return None
        ticket = self.prepare(frames, audible=audible)
        if not queued:
            return self.discard(ticket)
        self._pending.append(ticket)
        return ticket.span

    def acknowledge(self, ticket, archive_start, frames_written, ok):
        """Consume only this exact queued ticket, using physical file cursors."""
        with self._lock:
            reservation = ticket.reservation
            if (
                ticket.clock is not self
                or self._tickets.get(reservation.receipt_id) is not ticket
            ):
                raise ValueError("stale or foreign queue ticket")
            self._tickets.pop(reservation.receipt_id)
            final = self._ledger.acknowledge_measured(
                ArchiveWriteAck(
                    self._ledger.context,
                    reservation.receipt_id,
                    archive_start
                    if archive_start is not None
                    else reservation.archive_sample_start,
                    frames_written,
                    bool(ok and archive_start is not None),
                )
            )
            self._latest_ack = final if self._ledger.minted(final) else None
            if final.archive_sample_start is None:
                self._write_gap = True
            elif ticket.audible and self._write_gap:
                self._write_gap = False
                final = replace(
                    final,
                    archive_sample_start=None,
                    availability="unavailable",
                    unknown_reason="archive gap precedes this chunk",
                    evidence_kind="archive_discontinuity",
                )
            if ticket.audible:
                self._final[reservation.archive_sample_start] = final
                horizon = (
                    reservation.archive_sample_start
                    - 600 * self._ledger.context.sample_rate
                )
                while self._final and next(iter(self._final)) < horizon:
                    self._final.pop(next(iter(self._final)))

    def written(self, frames_written, ok, *, archive_start=None):
        """Compatibility sequential writer seam; production carries WriteTicket."""
        if self._pending:
            ticket = self._pending.popleft()
            self.acknowledge(
                ticket,
                ticket.reservation.archive_sample_start
                if archive_start is None
                else archive_start,
                frames_written,
                ok,
            )

    def resolve(self, drain):
        """Freeze acknowledged evidence; a still-pending write stays unavailable."""
        if drain is None:
            return None
        spans = []
        with self._lock:
            for env in drain.span_map.spans:
                if env.evidence_kind == PROVISIONAL:
                    final = self._final.pop(env.archive_sample_start, None)
                    env = (
                        final
                        if final is not None and final.sample_count == env.sample_count
                        else replace(
                            env, archive_sample_start=None, availability="unavailable"
                        )
                    )
                spans.append(env)
        return replace(drain, span_map=FrozenSpanMap(tuple(spans)))
