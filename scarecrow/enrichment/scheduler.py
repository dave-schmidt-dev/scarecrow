"""Bounded cooperative catalog work, independent of capture admission."""

from __future__ import annotations

import threading
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass, field

from .validation import EnrichmentConflictError

MAX_PENDING_LINES = 256
MAX_TICKS_PER_RUN = 4
MAX_RECONCILE_LINES = 10_000
MAX_RECONCILE_SECONDS = 15.0
MAX_PAGE_BYTES = 128 * 1024
MAX_PAGE_ITEMS = 20


@dataclass
class EnrichmentJob:
    """One admitted recording's immutable settings and bounded pending inputs."""

    recording_id: str
    address: str
    operation_id: str
    generation: int
    catalog: object
    cancelled: threading.Event = field(default_factory=threading.Event)
    lock: object = field(default_factory=threading.Lock)
    queue: deque = field(default_factory=deque)
    sources: dict = field(default_factory=dict)
    confirmed: bool = False
    scheduled: bool = False
    released: bool = False
    incomplete: bool = False
    status: str = "pending"
    error: str | None = None
    seen_count: int = 0
    prefix_digest: str = ""
    provider: object = None
    session: object = None
    deadline: float | None = None

    def check(self, clock=time.monotonic):
        """Fence superseded and expired work at every bounded work boundary."""
        if self.cancelled.is_set():
            raise EnrichmentConflictError("enrichment cancelled by next Start")
        if self.deadline is not None and clock() >= self.deadline:
            raise EnrichmentConflictError("enrichment reconciliation deadline exceeded")


class PublicationGate:
    """Serialize token invalidation with rename only, never staging or fsync."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self._lock = threading.Lock()

    def cancel(self, job):
        """Invalidate a job without waiting for its worker or storage locks."""
        if job is not None:
            with self._lock:
                job.cancelled.set()

    @contextmanager
    def publication(self, job):
        """Linearize replacement before or after admitted cancellation."""
        with self._lock:
            job.check(self.clock)
            yield
