"""Fail-closed PCM policy boundaries on the existing capture resource graph.

The optional provenance interface is an injected fixture interface, not the
pending production clock producer. No clock positions are inferred here.
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from dataclasses import asdict, dataclass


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


class SystemRoutingBoundary:
    """Fence far delivery and processing without waiting on disk in callbacks.

    An injected fixture may implement ``callback_span(count, epoch)`` and
    ``fresh_span(epoch)``. Both must return SourceSpan; absent evidence always
    means unavailable. This interface supplies evidence, never a new clock.
    """

    def __init__(self, *, provenance=None, publish=None):
        self.provenance = provenance
        self.publish = publish or (lambda event: None)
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

    def bind(self, capture, *, generation, segment, revision=0):
        """Bind the owner's writer; binding alone cannot authorize raw PCM."""
        with self._lock:
            self.capture = capture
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
        """Publish bounded callback observations on the existing owner path."""
        with self._lock:
            events, self._events = self._events, []
        capture = self.capture
        if capture is not None:
            for event in getattr(capture, "placeholder_events", ()):
                identity = (event["source_id"], event["segment"], event["start_sample"])
                if self._placeholder_seen.get(identity) != event["state"]:
                    events.append(event)
                    self._placeholder_seen[identity] = event["state"]
            if len(self._placeholder_seen) > 600:
                self._placeholder_seen.clear()
        for event in events:
            self.publish(event)

    def quiesce(self, reason, *, revision=None):
        """Fence delivery, then retire processing before the owner drains STT."""
        with self._lock:
            self.known = False
        with self.processing_lock, self._lock:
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
            try:
                span = (
                    self.provenance.callback_span(count, self.epoch)
                    if self.provenance is not None
                    else None
                )
            except Exception:
                span = None
            if not self._valid(span, count):
                self.known = False
                self.close_requested = True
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
            yield self.known and getattr(self._delivery, "active", False)

    @contextmanager
    def processing(self, epoch):
        """Retire old-policy DSP before lifecycle policy advancement."""
        with self.processing_lock:
            with self._lock:
                allowed = self.known and epoch == self.epoch
            yield allowed

    def close_system(self):
        """Close only the sys writer, from an owner worker rather than callback."""
        self.quiesce("system_resource_close")
        with self._lock:
            capture = self.capture
            self.close_requested = False
            self._closed_segment = max(self._closed_segment, self.segment)
        if capture is not None:
            capture.stop()
            with self._lock:
                self._event(
                    "routing_unavailable",
                    segment=self.segment,
                    start_sample=None,
                    end_sample=None,
                    durable_close=bool(getattr(capture, "is_durably_closed", False)),
                )
        self.flush_events()
        with self._lock:
            self.capture = None
        return capture


def attach_boundary(owner):
    """Wrap admitted routing reconciliation before any injected HAL setter."""
    from functools import wraps

    original = owner._tap_routing.reconcile

    @wraps(original)
    def reconcile(token, preferences):
        boundary = getattr(owner, "_system_boundary", None)
        if boundary is None or not getattr(owner, "_recording", False):
            return original(token, preferences)
        boundary.quiesce("policy_transition")
        try:
            batch = getattr(owner, "_batch", None)
            drain = getattr(batch, "boundary_drain", None)
            if callable(drain):
                drain(owner._stt_source(), owner._sys_capture, owner.elapsed)
            boundary.revision = preferences.revision
            result = original(token, preferences)
            # Retaining a writer for placeholders requires callback provenance.
            if result.get("state") != "verified" or boundary.provenance is None:
                owner._close_system_boundary()
            if result.get("state") == "verified":
                owner._resume_system_boundary()
        except Exception:
            owner._close_system_boundary()
            raise
        boundary.flush_events()
        return result

    owner._tap_routing.reconcile = reconcile
