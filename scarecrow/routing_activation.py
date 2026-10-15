"""Receipt gate for system-routing activation (hermetic; no host calls).

Active routing needs two independent, matching receipts: a candidate-bound
binding/restoration receipt and archive-acknowledged source-clock receipts from
the real producer (``SourceClockLedger.acknowledge``). Injected-fixture,
reservation-only, callback-only or mismatched evidence never activates routing.
Passing both receipts yields ``eligible``; the host gate is a separate input.
"""

from __future__ import annotations

import threading
import time
import weakref
from collections import deque
from dataclasses import dataclass
from typing import TYPE_CHECKING

from scarecrow.source_sample_clock import ClockEnvelope, SourceClockLedger

if TYPE_CHECKING:
    from scarecrow.system_routing_boundary import SourceSpan

PRODUCER_EVIDENCE = "archive_write_ack"


@dataclass(frozen=True)
class BindingReceipt:
    """Candidate-bound proof that policy was applied, read back and restorable."""

    candidate_id: str
    tap_id: int
    tap_uuid: str
    aggregate_id: int
    preferences_revision: int
    inventory_revision: int
    inventory_generation: int
    capture_generation: int
    restoration_verified: bool
    evidence_kind: str = "catap-readback"
    operation_id: str = ""
    operation_generation: int = 0


_BINDING_RECEIPTS = weakref.WeakValueDictionary()
_BINDING_LOCK = threading.Lock()


def _issue_binding_receipt(expected: BindingReceipt) -> BindingReceipt:
    """Mint after real adapter readback; decoded/copied values are not proof."""
    from dataclasses import replace

    receipt = replace(expected, evidence_kind="catap-readback")
    with _BINDING_LOCK:
        _BINDING_RECEIPTS[id(receipt)] = receipt
    return receipt


def binding_reason(receipt: object, expected: BindingReceipt) -> str | None:
    """Return why the binding receipt is unusable, or None when it matches."""
    if receipt is None:
        return "binding receipt absent"
    if not isinstance(receipt, BindingReceipt):
        return "binding receipt invalid"
    if receipt.evidence_kind != "catap-readback":
        return "binding evidence is injected-only"
    if receipt.restoration_verified is not True:
        return "binding restoration unproven"
    for name in (
        "candidate_id",
        "tap_id",
        "tap_uuid",
        "aggregate_id",
        "preferences_revision",
        "inventory_revision",
        "inventory_generation",
        "capture_generation",
        "operation_id",
        "operation_generation",
    ):
        if getattr(receipt, name) != getattr(expected, name):
            return f"binding receipt mismatch: {name}"
    with _BINDING_LOCK:
        if _BINDING_RECEIPTS.get(id(receipt)) is not receipt:
            return "binding receipt provenance unproven"
    return None


def clock_reason(envelope: object, ledger: SourceClockLedger) -> str | None:
    """Return why a source-clock receipt is unusable, or None when it matches.

    The context comes from the owner-held ``ledger``, and the receipt must be
    the exact acknowledgement object that ledger minted: field values alone
    (hand-built, decoded or copied envelopes) are never producer evidence.
    """
    if not isinstance(ledger, SourceClockLedger):
        return "source-clock ledger absent"
    if envelope is None:
        return "source-clock receipt absent"
    if not isinstance(envelope, ClockEnvelope):
        return "source-clock receipt invalid"
    if envelope.context != ledger.context:
        return "source-clock receipt mismatch: context"
    if envelope.evidence_kind != PRODUCER_EVIDENCE:
        return "source-clock evidence is not an actual producer acknowledgement"
    if envelope.archive_sample_start is None or envelope.availability == "unavailable":
        return "source-clock position unavailable"
    if not ledger.minted(envelope):
        return "source-clock receipt provenance unproven"
    return None


def decide_activation(
    binding: object,
    clocks: object,
    *,
    expected_binding: BindingReceipt,
    ledger: SourceClockLedger,
    host_gate_open: bool = False,
) -> dict:
    """Fail closed: ``active`` only with both receipts valid and the host gate open.

    ``expected_binding`` and ``ledger`` must be owner-held state, never values
    supplied by whoever asks for activation.
    """
    reason = binding_reason(binding, expected_binding)
    if reason is None:
        items = tuple(clocks) if isinstance(clocks, (list, tuple)) else (clocks,)
        if not items:
            items = (None,)
        reason = next((r for r in (clock_reason(e, ledger) for e in items) if r), None)
    if reason is not None:
        return {"state": "disabled", "active": False, "reason": reason}
    if host_gate_open is not True:
        return {
            "state": "eligible",
            "active": False,
            "reason": "host activation gated",
        }
    return {"state": "active", "active": True, "reason": None}


class ReceiptProvenance:
    """Boundary provenance fed only by validated producer receipts.

    Implements the ``callback_span``/``fresh_span`` interface of
    ``SystemRoutingBoundary``. Invalid, mismatched or absent receipts yield
    ``None`` (unavailable); positions are never inferred from time or counts.
    """

    def __init__(
        self,
        ledger: SourceClockLedger,
        *,
        segment: int,
        capture_generation: int,
        routing_revision: int,
    ) -> None:
        self._ledger = ledger
        self._segment = segment
        self._generation = capture_generation
        self._revision = routing_revision
        self._lock = threading.Lock()
        self._queue: deque[ClockEnvelope] = deque()

    def offer(self, envelope: object) -> bool:
        """Accept one producer receipt; reject anything not strictly valid."""
        if clock_reason(envelope, self._ledger) is not None:
            return False
        with self._lock:
            self._queue.append(envelope)
        return True

    def _span(self, envelope: ClockEnvelope, count: int, epoch: int) -> SourceSpan:
        from scarecrow.system_routing_boundary import SourceSpan

        ctx = envelope.context
        return SourceSpan(
            f"{ctx.source}:{ctx.resource_incarnation}",
            self._segment,
            envelope.archive_sample_start,
            count,
            ctx.sample_rate,
            self._generation,
            self._revision,
            epoch,
        )

    def callback_span(self, count: int, epoch: int) -> SourceSpan | None:
        """Consume the next receipt only if it covers exactly ``count`` frames."""
        with self._lock:
            if not self._queue or self._queue[0].sample_count != count:
                return None
            return self._span(self._queue.popleft(), count, epoch)

    def fresh_span(self, epoch: int) -> SourceSpan | None:
        """Offset proof for a fresh segment; peeks without consuming."""
        with self._lock:
            if not self._queue:
                return None
            return self._span(self._queue[0], 0, epoch)


class WriterAcknowledgedIntakeMixin:
    """Owner-only provisional intake; callback admission never proves application."""

    def admit_intake(
        self, clock, *, current, acknowledged=None, admission_generation=None
    ):
        """Admit bounded provisional PCM after owner binding/readback.

        This is an owner seam, not binding proof or an activation claim. The
        caller validates owner state once, before taking callback/DSP locks.
        Production callers must additionally qualify the host route. No previous
        callback acknowledgement is required for the first chunk.
        """
        from scarecrow.source_clock_feed import PassiveSourceClock

        generation = (
            self._admission_generation
            if admission_generation is None
            else admission_generation
        )
        if not callable(current) or current() is not True:
            return False
        with self.processing_lock, self._lock:
            if (
                not isinstance(clock, PassiveSourceClock)
                or self._admission_generation != generation
                or self._intake_clock is not None
                or self.capture is None
                or self.capture.source_clock_ledger is not clock.ledger
                or clock.ledger.context.capture_generation != self.generation
                or clock.ledger.context.sample_rate != self.rate
                or clock.ledger.context.source != "sys"
                or clock.ledger.context.segment_id != str(self.segment)
                or clock.ledger.context.routing_revision != str(self.revision)
            ):
                return False
            self._intake_clock = clock
            self._intake_admitted = True
            self._admission_generation += 1
            self._recovery_used = self._recovery_pending = False
            self._intake_ack = acknowledged
            self.known = False
            self.close_requested = False
            return True

    def stage_ticket(self, ticket, epoch):
        """Register exact chunk identity before its nonblocking queue handoff."""
        with self._lock:
            if (
                not self._intake_valid()
                or epoch != self.epoch
                or ticket.clock is not self._intake_clock
                or not getattr(self._delivery, "active", False)
                or len(self._intake_pending) >= 600
            ):
                self.fail_intake("routing staging unavailable")
                return False
            self._intake_pending[id(ticket)] = (ticket, time.monotonic())
            return True

    def revoke_intake(self):
        """Immediately revoke local PCM permission without owner predicates."""
        with self._lock:
            self._intake_admitted = False
            self._admission_generation += 1
            self.known = False

    def fail_intake(self, reason):
        """Fence one failed epoch and request one owner re-admission attempt."""
        with self._lock:
            self.revoke_intake()
            self.close_requested = True
            if not self._recovery_used:
                self._recovery_used = True
                self._recovery_pending = True
                self._event("routing_intake_failed", reason=reason)

    def take_recovery_request(self):
        """Consume a notification without stranding the poll on a callback."""
        if not self._lock.acquire(blocking=False):
            return False
        try:
            pending, self._recovery_pending = self._recovery_pending, False
            return pending
        finally:
            self._lock.release()

    def _intake_valid(self, *, allow_closing=False):
        """Pure cheap local checks only; owner events revoke the admission flag."""
        return (
            self._intake_admitted
            and not self.close_requested
            and self._intake_clock is not None
            and self.capture is not None
            and self.capture.source_clock_ledger is self._intake_clock.ledger
            and (
                self.capture._recording
                or (allow_closing and self.capture._source_closing)
            )
            and (allow_closing or not self.capture._source_closing)
            and not self.capture.disk_write_failed
            and (
                not self._intake_pending
                or time.monotonic() - next(iter(self._intake_pending.values()))[1]
                <= 2.0
            )
        )

    @property
    def reference_ready(self):
        """Fail closed while busy; observations never wait on callback locks."""
        if not self._lock.acquire(blocking=False):
            return False
        try:
            if self._intake_clock is not None:
                return self._intake_valid()
            return self.known
        finally:
            self._lock.release()

    @property
    def staging_epoch(self):
        """Tag only PCM delivered within this boundary's admitted callback."""
        with self._lock:
            if self._intake_valid() and getattr(self._delivery, "active", False):
                return self.epoch
            return None

    def release_written(self, ticket, envelope, epoch, release):
        """Release only this ticket's actual writer ack in the current context."""
        with self.processing_lock, self._lock:
            clock = self._intake_clock
            pending = self._intake_pending.get(id(ticket))
            if (
                not self._intake_valid(allow_closing=True)
                or pending is None
                or pending[0] is not ticket
                or epoch != self.epoch
                or ticket.clock is not clock
                or ticket.reservation.context != clock.ledger.context
                or clock_reason(envelope, clock.ledger) is not None
                or envelope.sample_count != ticket.reservation.frame_count
            ):
                if (
                    self.capture is not None
                    and self.capture._source_closing
                    and clock_reason(envelope, ticket.clock.ledger) is None
                ):
                    return False
                self.fail_intake("routing writer acknowledgement unavailable")
                return False
            # This method is reached immediately after this exact queue item's
            # synchronous writer acknowledgement, before the next writer item.
            self._intake_pending.pop(id(ticket))
            self.known = True
            try:
                release(envelope)
                if self._intake_ack is not None:
                    self._intake_ack(envelope)
            except Exception:
                self.fail_intake("routing acknowledgement delivery failed")
                raise
            return True


def admit_owner_boundary(self, token, preferences):
    """Join real readback, current owner context and same-asset writer epoch."""
    import uuid
    from dataclasses import replace

    boundary = self.owner._system_boundary
    capture = boundary.capture if boundary is not None else None
    if (
        self.adapter.fixture_only
        or (
            self.owner._default_cfg().ROUTING_HOST_GATE_OPEN is not True
            and not (preferences.routing_mode == "all" and self._baseline_restored)
        )
        or getattr(self.owner, "_qualified_app_audio_route", None) != "same-tap"
        or self._expected_binding is None
        or binding_reason(self._binding_receipt, self._expected_binding) is not None
        or capture is None
        or capture._clock_context is None
        or not capture._recording
        or capture._writer_thread is None
        or not capture._writer_thread.is_alive()
    ):
        return False
    expected = self._expected_binding
    session = self.owner._session

    def current():
        snapshot = self.owner._app_inventory.snapshot()
        return (
            self.owner._recording
            and not self._closed
            and (
                self.owner._default_cfg().ROUTING_HOST_GATE_OPEN is True
                or (preferences.routing_mode == "all" and self._baseline_restored)
            )
            and getattr(self.owner, "_qualified_app_audio_route", None) == "same-tap"
            and self.owner._session is session
            and self.owner._sys_capture is capture
            and self._resource_current()
            and self.owner._capture_generation == expected.capture_generation
            and self.owner._preferences_store.snapshot().revision
            == preferences.revision
            and snapshot["availability"] == "available"
            and snapshot["revision"] == expected.inventory_revision
            and snapshot["generation"] == expected.inventory_generation
            and self._binding_receipt is not None
            and binding_reason(self._binding_receipt, expected) is None
        )

    def admitted():
        lease = self.owner._capture_controls_runtime.lifecycle.active
        return (
            current()
            and lease is not None
            and lease.token is token
            and not lease.expired
            and self.owner._monotonic() < token.deadline
        )

    if not admitted():
        return False
    generation = boundary._admission_generation
    context = replace(
        capture._clock_context,
        clock_epoch_id=uuid.uuid4().hex,
        routing_revision=str(preferences.revision),
    )
    capture.routing_writer_barrier(
        current=lambda: boundary._admission_generation == generation,
        deadline=token.deadline,
        context=context,
    )
    if not admitted():
        boundary.revoke_intake()
        return False
    self._clock_ledger = capture.source_clock_ledger
    return boundary.admit_intake(
        capture._clock, current=lambda: True, admission_generation=generation
    )
