"""Fail-closed PCM policy boundaries on the existing capture resource graph.

Legacy provenance remains injected-only. Owner-admitted intake uses exact
writer acknowledgements; no clock positions are inferred in callbacks.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass

from scarecrow.routing_activation import WriterAcknowledgedIntakeMixin
from scarecrow.sys_audio import SystemAudioCapture
from scarecrow.system_audio_terminal import SystemAudioTerminalError

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SourceSpan:
    """Immutable producer evidence for actual callback rows or a fresh resource."""

    source_id: str
    segment: int
    start_sample: int
    sample_count: int
    sample_rate: int
    capture_generation: int
    routing_revision: int
    policy_epoch: int

    def __post_init__(self):
        if (
            type(self.source_id) is not str
            or not 0 < len(self.source_id) <= 256
            or any(c in self.source_id for c in "\0\r\n")
            or any(
                type(getattr(self, field)) is not int
                or not 0 <= getattr(self, field) < 2**53
                for field in (
                    "segment",
                    "start_sample",
                    "sample_count",
                    "sample_rate",
                    "capture_generation",
                    "routing_revision",
                    "policy_epoch",
                )
            )
            or self.segment < 1
            or not 1 <= self.sample_rate <= 384000
            or self.start_sample + self.sample_count >= 2**53
            or self.sample_count > 262144
        ):
            raise ValueError("Invalid producer span")


class SystemRoutingBoundary(WriterAcknowledgedIntakeMixin):
    """Fence far delivery and processing without waiting on disk in callbacks.

    An injected fixture may implement ``callback_span(count, epoch)`` and
    ``fresh_span(epoch)``. Both must return SourceSpan; absent evidence always
    means unavailable. This interface supplies evidence, never a new clock.
    """

    def __init__(self, *, provenance=None, publish=None, baseline_restorable=False):
        self.provenance = provenance
        self.publish = publish or (lambda event: None)
        # True only for a fence installed solely because desired routing was
        # include/exclude; explicit strict opt-in and injected provenance
        # keep the fence for the whole resource lifetime.
        self.baseline_restorable = bool(baseline_restorable)
        self._lock = threading.RLock()
        self.processing_lock = threading.RLock()
        self.epoch = 0
        self.known = False
        self.close_requested = False
        self.capture = None
        self.generation = 0
        self.revision = 0
        self.segment = 1
        self.rate = 0
        self._source = None
        self._end_sample = None
        self._closed_segment = 0
        self._events = []
        self._delivery = threading.local()
        self._placeholder_seen = {}
        self._intake_clock = None
        self._intake_admitted = False
        self._admission_generation = 0
        self._recovery_pending = self._recovery_used = False
        self._intake_ack = None
        self._intake_pending = {}

    def bind(self, capture, *, generation, segment, revision=0):
        """Bind the owner's writer; binding alone cannot authorize raw PCM."""
        with self._lock:
            self.capture = capture
            self.revoke_intake()
            self._intake_clock = self._intake_ack = None
            self._intake_pending.clear()
            self.close_requested = False
            self.generation = generation
            self.segment = segment
            self.revision = revision
            self.rate = getattr(capture, "_sample_rate", 0)
            self.known = False
            self._source = self._end_sample = None
            bind = getattr(capture, "bind_routing_boundary", None)
            if bind is not None:
                bind(self)

    def _valid(self, span, count):
        return (
            isinstance(span, SourceSpan)
            and span.sample_count == count
            and span.capture_generation == self.generation
            and span.routing_revision == self.revision
            and span.policy_epoch == self.epoch
            and span.segment == self.segment
            and span.sample_rate == self.rate
            and (self._source is None or self._source == span.source_id)
            and (self._end_sample is None or self._end_sample == span.start_sample)
        )

    def _event(self, kind, **fields):
        if len(self._events) >= 600:
            self.close_requested = True
            return
        self._events.append(
            {
                "type": kind,
                "policy_epoch": self.epoch,
                "capture_generation": self.generation,
                **fields,
            }
        )

    def flush_events(self):
        """Defer retained observations while a callback owns the policy lock."""
        if not self._lock.acquire(blocking=False):
            return
        try:
            events, self._events = self._events, []
        finally:
            self._lock.release()
        capture = self.capture
        if capture is not None:
            for event in getattr(capture, "placeholder_events", ()):
                identity = (
                    event["source_id"],
                    event["segment"],
                    event.get("clock_epoch_id"),
                    event.get("reservation_id", event["start_sample"]),
                )
                observation = (
                    event["state"],
                    event["start_sample"],
                    event["sample_count"],
                )
                if self._placeholder_seen.get(identity) != observation:
                    events.append(event)
                    self._placeholder_seen[identity] = observation
            if len(self._placeholder_seen) > 600:
                self._placeholder_seen.clear()
        for event in events:
            self.publish(event)

    @contextmanager
    def _terminal_locks(self, deadline):
        """Acquire both independent policy locks within one absolute budget."""
        if not math.isfinite(deadline):
            raise ValueError("System boundary terminal deadline must be finite")
        remaining = deadline - time.monotonic()
        if remaining <= 0 or not self.processing_lock.acquire(timeout=remaining):
            raise TimeoutError("system boundary processing remains in flight")
        try:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self._lock.acquire(timeout=remaining):
                raise TimeoutError("system boundary callback remains in flight")
            try:
                yield
            finally:
                self._lock.release()
        finally:
            self.processing_lock.release()

    def _quiesce_locked(self, reason, revision):
        self.known = False
        self.revoke_intake()
        self._intake_clock = self._intake_ack = None
        self._intake_pending.clear()
        self.epoch += 1
        if revision is not None:
            self.revision = revision
        self._source = self._end_sample = None
        self._event(
            "routing_unavailable",
            reason=reason,
            start_sample=None,
            end_sample=None,
            segment=self.segment,
        )

    def quiesce(self, reason, *, revision=None, deadline=None):
        """Fence delivery, then retire processing before the owner drains STT."""
        if deadline is not None:
            with self._terminal_locks(deadline):
                self._quiesce_locked(reason, revision)
            return
        with self._lock:
            self.known = False
        with self.processing_lock, self._lock:
            self._quiesce_locked(reason, revision)

    def fresh_proof(self):
        """Read only the injected immutable fresh-resource envelope."""
        try:
            span = self.provenance.fresh_span(self.epoch)
        except Exception:
            return None
        if (
            not isinstance(span, SourceSpan)
            or span.sample_count != 0
            or span.segment <= self._closed_segment
            or span.sample_rate != self.rate
            or span.capture_generation != self.generation
            or span.routing_revision != self.revision
            or span.policy_epoch != self.epoch
        ):
            return None
        return span

    def resume(self, span):
        """Authorize only a fresh producer-proven source offset and segment."""
        with self.processing_lock, self._lock:
            if not self._valid(span, 0) or span.segment <= self._closed_segment:
                return False
            self._source = span.source_id
            self._end_sample = span.start_sample
            self.known = True
            self.close_requested = False
            self._event("routing", state="verified", **asdict(span))
            return True

    def callback(self, frames, sink):
        """Return (policy epoch, reference allowed); unknown raw is never kept."""
        with self._lock:
            count = len(frames)
            if self._intake_clock is not None:
                if not 0 < count <= 262144 or not self._intake_valid():
                    self.fail_intake("routing callback admission unavailable")
                    if self.capture is not None:
                        self.capture.ingest_fenced_frames(count, self.epoch)
                    return self.epoch, False
                self._delivery.active = True
                try:
                    sink(frames)
                except Exception:
                    self.fail_intake("routing callback sink failed")
                    return self.epoch, False
                finally:
                    self._delivery.active = False
                return self.epoch, not self.close_requested
            try:
                span = (
                    self.provenance.callback_span(count, self.epoch)
                    if self.provenance is not None
                    else None
                )
            except Exception:
                span = None
            if not self._valid(span, count):
                if self.provenance is None and self.capture is not None:
                    placeholder = getattr(self.capture, "ingest_fenced_frames", None)
                    if callable(placeholder) and placeholder(count, self.epoch):
                        return self.epoch, False
                self.fail_intake("routing placeholder unavailable")
                return self.epoch, False
            self._source = span.source_id
            self._end_sample = span.start_sample + count
            if self.known:
                self._delivery.active = True
                try:
                    sink(frames)
                finally:
                    self._delivery.active = False
                return self.epoch, True
            placeholder = getattr(self.capture, "ingest_placeholder", None)
            if placeholder is not None and not placeholder(span):
                self._event("routing_placeholder_unavailable", **asdict(span))
            return self.epoch, False

    @contextmanager
    def raw_admission(self):
        """Synchronize direct archive ingestion with the same policy fence."""
        with self._lock:
            ready = self.reference_ready
            yield ready and getattr(self._delivery, "active", False)

    @contextmanager
    def processing(self, epoch):
        """Retire old-policy DSP before lifecycle policy advancement."""
        with self.processing_lock:
            with self._lock:
                ready = self.reference_ready
                allowed = ready and epoch == self.epoch
            yield allowed

    def close_system(self, *, deadline=None):
        """Close only the sys writer, from an owner worker rather than callback."""
        if deadline is None:
            deadline = time.monotonic() + 4.0
        if not math.isfinite(deadline):
            raise ValueError("System boundary terminal deadline must be finite")
        # Never wait on policy locks before the source's own admitted effects
        # have terminated. An independent callback may be holding those locks.
        capture = self.capture
        segment = self.segment
        if isinstance(capture, SystemAudioCapture):
            capture.stop(deadline=deadline)
            outcome = capture.terminal_outcome
            if outcome is None:
                raise RuntimeError(
                    "system archive close is unproven: missing source proof"
                )
            if (
                not outcome.ok
                or not outcome.file_closed
                or not outcome.archive_complete
            ):
                raise SystemAudioTerminalError(outcome)
        elif capture is not None:
            capture.stop()
            if getattr(capture, "is_durably_closed", None) is False:
                raise RuntimeError("system archive close is unproven")
        with self._terminal_locks(deadline):
            if self.capture is not capture or self.segment != segment:
                raise RuntimeError("system boundary changed during source close")
            prior = (
                self.known,
                self.epoch,
                self._source,
                self._end_sample,
                self.close_requested,
                self._closed_segment,
            )
            pending, count = self._events, len(self._events)
            seen = dict(self._placeholder_seen)
            try:
                self._quiesce_locked("system_resource_close", None)
                self.close_requested = False
                self._closed_segment = max(self._closed_segment, self.segment)
                if capture is not None:
                    self._event(
                        "routing_unavailable",
                        segment=self.segment,
                        start_sample=None,
                        end_sample=None,
                        durable_close=bool(
                            getattr(capture, "is_durably_closed", False)
                        ),
                    )
                # Reentrant flush uses already-proven locks, never a new budget
                # after the epoch advancement. Keep refs on publication errors.
                self.flush_events()
            except BaseException:
                (
                    self.known,
                    self.epoch,
                    self._source,
                    self._end_sample,
                    self.close_requested,
                    self._closed_segment,
                ) = prior
                del pending[count:]
                self._events = pending
                self._placeholder_seen.clear()
                self._placeholder_seen.update(seen)
                raise
            self.capture = None
        return capture


def attach_boundary(owner):
    """Wrap admitted routing reconciliation before any injected HAL setter."""
    from functools import wraps

    original = owner._tap_routing.reconcile
    if getattr(original, "_system_boundary_wrapped", False):
        return

    @wraps(original)
    def reconcile(token, preferences):
        boundary = getattr(owner, "_system_boundary", None)
        if boundary is None or not getattr(owner, "_recording", False):
            return original(token, preferences)
        routing = owner._tap_routing
        expected = routing._expected_binding
        if (
            preferences.routing_mode == "all"
            and routing._baseline_restored
            and expected is not None
            and expected.preferences_revision == preferences.revision
            and expected.capture_generation == owner._capture_generation
            and boundary.reference_ready
            and routing._clock_ledger
            is getattr(boundary.capture, "source_clock_ledger", None)
        ):
            return dict(routing._diagnostic)
        session = getattr(owner, "_session", None)
        capture_generation = getattr(owner, "_capture_generation", None)
        restore_candidate = (
            preferences.routing_mode == "all"
            and getattr(boundary, "baseline_restorable", False)
            and routing._binding_receipt is None
            and routing._expected_binding is None
            and routing._clock_ledger is None
            and not routing._filter_attempted
            and not routing._baseline_restored
        )
        if restore_candidate:
            from scarecrow.capture_executor.routing_restore import _current_operation

            if not _current_operation(owner, token):
                reason = "All restore requires a current control update"
                log.warning("All system-audio restoration refused: %s", reason)
                return {
                    "state": "unavailable",
                    "evidence_kind": "unqualified",
                    "error": reason,
                }
            boundary.quiesce("policy_transition", deadline=token.deadline)
        else:
            boundary.quiesce("policy_transition")
        try:
            capture = boundary.capture
            barrier = getattr(capture, "routing_writer_barrier", None)
            writer = getattr(capture, "_writer_thread", None)
            if (
                callable(barrier)
                and getattr(capture, "_recording", False)
                and writer is not None
                and writer.is_alive()
            ):
                generation = boundary._admission_generation
                barrier(
                    current=lambda: boundary._admission_generation == generation,
                    deadline=token.deadline,
                )
            batch = getattr(owner, "_batch", None)
            drain = getattr(batch, "boundary_drain", None)
            if callable(drain):
                drain(owner._stt_source(), owner._sys_capture, owner.elapsed)
            boundary.revision = preferences.revision
            result = original(token, preferences)
            if restore_candidate and result.get("state") == "unavailable":
                from scarecrow.capture_executor.routing_restore import (
                    baseline_restore_reason,
                    restore_ordinary_baseline,
                )

                restored = restore_ordinary_baseline(
                    owner,
                    boundary,
                    routing,
                    preferences,
                    token=token,
                    session=session,
                    capture_generation=capture_generation,
                )
                if not restored:
                    reason = (
                        baseline_restore_reason(
                            owner,
                            boundary,
                            routing,
                            preferences,
                            session=session,
                            capture_generation=capture_generation,
                        )
                        or "owner admission or lock deadline unavailable"
                    )
                    log.warning("All system-audio restoration refused: %s", reason)
                    result = {**result, "error": reason}
            if (
                result.get("state") == "verified"
                and not owner._tap_routing.admit_boundary(token, preferences)
                and boundary.provenance is not None
            ):
                # Old injected provenance remains a synthetic-only seam.
                proof = boundary.fresh_proof()
                if proof is not None:
                    boundary.resume(proof)
        except Exception:
            # A restore candidate was already quiesced under this deadline.
            # Do not start a second unbounded wait while retaining its failure.
            if not restore_candidate:
                boundary.quiesce("policy transition failed")
            raise
        boundary.flush_events()
        return result

    reconcile._system_boundary_wrapped = True
    owner._tap_routing.reconcile = reconcile


def install_boundary(owner, preferences):
    """Construct and publish a fully bound boundary only on the owner worker."""
    if preferences.routing_mode == "all" or owner._system_boundary is not None:
        return
    boundary = SystemRoutingBoundary(
        publish=lambda event: (
            owner._session.append_event(event) if owner._session is not None else None
        ),
        baseline_restorable=True,
    )
    capture = getattr(owner, "_sys_capture", None)
    if capture is not None:
        boundary.bind(
            capture,
            generation=owner._capture_generation,
            segment=owner._segment,
            revision=preferences.revision,
        )
    with owner._controls_lock, owner._lock:
        owner._system_boundary = boundary
        owner._system_capture_mode = "strict"
        holder = getattr(owner, "_far_sink_holder", None)
        if holder is not None:
            holder.boundary = boundary
        attach_boundary(owner)
