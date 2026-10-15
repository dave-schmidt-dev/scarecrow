"""Receipt gate for system-routing activation (hermetic; no host calls).

Active routing needs two independent, matching receipts: a candidate-bound
binding/restoration receipt and archive-acknowledged source-clock receipts from
the real producer (``SourceClockLedger.acknowledge``). Injected-fixture,
reservation-only, callback-only or mismatched evidence never activates routing.
Passing both receipts yields ``eligible``; the host gate is a separate input.
"""

from __future__ import annotations

import threading
import weakref
from collections import deque
from dataclasses import dataclass

from scarecrow.source_sample_clock import ClockEnvelope, SourceClockLedger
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
