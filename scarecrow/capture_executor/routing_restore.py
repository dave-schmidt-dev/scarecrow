"""Explicit-All restore of the ordinary unqualified system capture baseline.

A strict boundary installed only because desired routing was include/exclude
is a policy fence, not producer evidence. When the owner later saves explicit
All and no native filter transition was ever attempted, the fence must be
relinquished atomically so ordinary PCM, far-reference and STT flow resume.
The archive clock, ledger and writer are retained; every precondition is
revalidated under the owner locks, and any uncertainty keeps the fence.
"""

from __future__ import annotations

import math
import time
from contextlib import ExitStack

from scarecrow.capture_lifecycle import OperationKind


def _current_operation(owner, token) -> bool:
    """Require the exact current, accepting COMMAND lease and finite budget."""
    if token is None:
        return False
    try:
        deadline = float(token.deadline)
    except (AttributeError, TypeError, ValueError):
        return False
    if not math.isfinite(deadline) or time.monotonic() >= deadline:
        return False
    runtime = getattr(owner, "_capture_controls_runtime", None)
    lifecycle = getattr(runtime, "lifecycle", None)
    lock = getattr(lifecycle, "_lock", None)
    remaining = deadline - time.monotonic()
    if lock is None or remaining <= 0 or not lock.acquire(timeout=remaining):
        return False
    try:
        lease = lifecycle.active
        return (
            lease is not None
            and lease.token is token
            and not lease.expired
            and lifecycle.accepting
            and lifecycle.generation == token.generation
            and token.kind is OperationKind.COMMAND
            and owner.current_operation_token is token
        )
    finally:
        lock.release()


def baseline_restore_reason(
    owner, boundary, routing, preferences, *, session, capture_generation
):
    """Return why the ordinary baseline may not be restored, or None."""
    if boundary is None or not getattr(boundary, "baseline_restorable", False):
        return "boundary was not created for desired nonAll intent"
    if getattr(boundary, "provenance", None) is not None:
        return "injected provenance requires the strict fence"
    if getattr(preferences, "routing_mode", None) != "all":
        return "current desired policy is not explicit all"
    if getattr(routing, "_filter_attempted", True):
        return "a native filter transition was attempted"
    if getattr(routing, "_baseline_restored", False):
        return "baseline restoration is already verified"
    if getattr(routing, "_binding_receipt", None) is not None:
        return "a binding receipt is held"
    if getattr(routing, "_expected_binding", None) is not None:
        return "an expected binding context is held"
    if getattr(routing, "_clock_ledger", None) is not None:
        return "an admitted writer ledger is held"
    if getattr(routing, "_busy", False):
        return "routing controller is busy"
    if getattr(routing, "_closed", True):
        return "routing controller is closed"
    if not getattr(owner, "_recording", False):
        return "capture is not recording"
    if getattr(owner, "_system_boundary", None) is not boundary:
        return "owner policy boundary changed"
    capture = getattr(owner, "_sys_capture", None)
    if capture is None or getattr(boundary, "capture", None) is not capture:
        return "system resource changed during restore"
    if (
        getattr(capture, "_recording", False) is not True
        or getattr(capture, "_source_closing", True)
        or getattr(capture, "_disk_write_failed", True)
        or getattr(capture, "_routing_boundary", None) is not boundary
    ):
        return "system writer is not available for restore"
    if session is None or getattr(owner, "_session", None) is not session:
        return "session changed during restore"
    if capture_generation is None or (
        getattr(owner, "_capture_generation", None) != capture_generation
    ):
        return "capture generation changed during restore"
    holder = getattr(owner, "_far_sink_holder", None)
    if holder is None or getattr(holder, "boundary", None) is not boundary:
        return "far sink no longer holds this policy fence"
    aec_holder = getattr(getattr(owner, "_aec_capture", None), "_far_sink_holder", None)
    if (
        aec_holder is not None
        and aec_holder is not holder
        and getattr(aec_holder, "boundary", None) is boundary
    ):
        return "another far sink still holds this policy fence"
    return None


def restore_ordinary_baseline(
    owner, boundary, routing, preferences, *, token, session, capture_generation
) -> bool:
    """Relinquish holder/writer policy fences for explicit current All.

    Returns True only after the exact boundary was detached from both the
    shared far-frame holder and the system writer. Stop, stale revision,
    expiry and any missing evidence leave the fence untouched.
    """
    if not _current_operation(owner, token):
        return False
    if (
        baseline_restore_reason(
            owner,
            boundary,
            routing,
            preferences,
            session=session,
            capture_generation=capture_generation,
        )
        is not None
    ):
        return False
    capture = boundary.capture
    holder = owner._far_sink_holder
    lifecycle = owner._capture_controls_runtime.lifecycle
    store = owner._preferences_store
    # Store reads may perform filesystem I/O. Serialize the fresh read before
    # acquiring audio/owner/lease locks; retain its RLock through commit so a
    # concurrent update cannot replace the revision after that read.
    with ExitStack() as acquired:
        for lock in (owner._controls_lock, store._lock):
            remaining = token.deadline - time.monotonic()
            if remaining <= 0 or not lock.acquire(timeout=remaining):
                return False
            acquired.callback(lock.release)
        try:
            if store.snapshot().revision != getattr(preferences, "revision", None):
                return False
        except Exception:
            return False
        # Delivery takes holder -> capture; Stop gates capture on source_condition.
        # Hold both through the two pointer changes, then hold the lease lock so
        # expiry cannot revoke the admitted operation between validation and commit.
        locks = (owner._lock, holder._lock, capture._source_condition, lifecycle._lock)
        for lock in locks:
            remaining = token.deadline - time.monotonic()
            if remaining <= 0 or not lock.acquire(timeout=remaining):
                return False
            acquired.callback(lock.release)
        if not _current_operation(owner, token):
            return False
        if (
            baseline_restore_reason(
                owner,
                boundary,
                routing,
                preferences,
                session=session,
                capture_generation=capture_generation,
            )
            is not None
        ):
            return False
        capture._routing_boundary = None
        holder.boundary = None
        owner._system_boundary = None
        owner._system_capture_mode = "legacy_unqualified"
    return True
