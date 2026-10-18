"""Ordered, fenced live-summary publication outside the scheduler lock (R10).

Content and activity publications are built under the scheduler lock and
queued. They are written (fsync) and emitted only once the outermost hold of
that lock is released, so neither a slow disk nor a blocked sink can stall a
thread that needs the lock, ``end()`` (and so Stop) included.

Every publication carries its session's token. ``end()`` revokes the token
first, then waits a bounded time for the drain in progress: a writer checks
the token right before it commits a sidecar and right before it emits, so
nothing lands in, or is emitted for, an ended session once ``end()`` returns.
"""

from __future__ import annotations

import collections
import contextlib
import json
import logging
import os
import tempfile
import threading
import time
from collections.abc import Callable

from scarecrow.live_summary_requests import SEED_FILENAME
from scarecrow.live_summary_transport import (
    SummaryTransportCapacityError,
    capacity_error_payload,
    snapshot_parts,
)

log = logging.getLogger(__name__)
SIDECAR_SCHEMA = 2
SIDECAR_FILENAME = "live_summary.json"
DRAIN_TIMEOUT_SECONDS = 2.0
# A rig that skips ``__init__`` has no session token; its jobs are never fenced.
_UNFENCED = object()


class DrainingLock:
    """Reentrant lock that runs ``on_release`` when its outermost hold ends."""

    def __init__(self, on_release: Callable[[], None]) -> None:
        self._lock = threading.RLock()
        self._on_release = on_release
        self._held = threading.local()

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
        if not self._lock.acquire(blocking, timeout):
            return False
        self._held.depth = getattr(self._held, "depth", 0) + 1
        return True

    def release(self) -> None:
        self._held.depth -= 1
        outermost = self._held.depth == 0
        self._lock.release()
        if outermost:
            self._on_release()

    def __enter__(self) -> DrainingLock:
        self.acquire()
        return self

    def __exit__(self, *_exc) -> None:
        self.release()


class LiveSummaryPublicationMixin:
    """Queue, fence and drain publications; never under ``self._lock``."""

    def _init_publication(self) -> None:
        self._outbox: collections.deque = collections.deque()
        # Serializes the drain: sidecar writes and emits in queue order.
        self._publish_io_lock = threading.Lock()
        self._lock = DrainingLock(self._drain_publications)

    def _queue_publication(self, kind: str, session_dir, data, emit) -> None:
        """Queue one publication; the caller holds ``self._lock``."""
        token = getattr(self, "_publication_token", _UNFENCED)
        if token is None:
            return
        job = (kind, token, session_dir, data, emit)
        outbox = getattr(self, "_outbox", None)
        if outbox is None:  # a rig without the outbox publishes in place
            self._process_publication(job)
        else:
            outbox.append(job)

    def _publication_live(self, token) -> bool:
        return token is _UNFENCED or token is getattr(
            self, "_publication_token", _UNFENCED
        )

    def _drain_publications(self) -> None:
        """Write and emit queued publications; no-op when another thread is."""
        outbox = getattr(self, "_outbox", None)
        io_lock = getattr(self, "_publish_io_lock", None)
        if outbox is None or io_lock is None:
            return
        while outbox:
            if not io_lock.acquire(blocking=False):
                return  # the thread draining now also takes what we queued
            try:
                while outbox:
                    try:
                        job = outbox.popleft()
                    except IndexError:
                        break
                    try:
                        self._process_publication(job)
                    except Exception:
                        log.warning("Live summary publication failed", exc_info=True)
            finally:
                io_lock.release()

    def _revoke_publications(self, deadline: float) -> None:
        """Fence this session's publications and wait for the drain in flight.

        Called by ``end()`` before it takes ``self._lock``. The wait is bounded:
        a sink that never returns costs Stop at most the timeout, not a hang.
        """
        self._publication_token = None
        io_lock = getattr(self, "_publish_io_lock", None)
        if io_lock is None:
            return
        if io_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            try:
                self._outbox.clear()
            finally:
                io_lock.release()
        else:
            log.warning(
                "Live summary publication did not drain within %.0f s",
                DRAIN_TIMEOUT_SECONDS,
            )

    def _process_publication(self, job) -> None:
        kind, token, session_dir, data, emit = job
        if not self._publication_live(token):
            return
        if kind == "activity":
            try:
                emit(data)
            except Exception:
                log.warning("Live summary activity emit failed", exc_info=True)
            return
        document, payload = data
        revision = document["revision"]
        last = getattr(self, "_written_publication", None)
        if last is not None and last[0] == session_dir and revision <= last[1]:
            return  # a newer revision already landed
        try:
            committed = write_sidecars(
                session_dir, document, lambda: self._publication_live(token)
            )
        except Exception:
            log.warning("Live summary sidecar write failed", exc_info=True)
            return
        if not committed:
            return
        self._written_publication = (session_dir, revision)
        if emit is None or not self._publication_live(token):
            return
        try:
            try:
                parts = snapshot_parts(payload)
            except SummaryTransportCapacityError:
                self._warnings.add("summary_transport_unavailable")
                log.warning("Live summary transport capacity exceeded")
                parts = [capacity_error_payload(payload)]
            for part in parts:
                emit(part)
        except Exception:
            log.warning("Live summary emit failed", exc_info=True)


def emit_bounded(emit: Callable[[object], object], payload, deadline: float) -> None:
    """Emit ``payload`` from a helper thread, waiting no later than ``deadline``.

    ``end()`` uses it for the final cleared-activity status, so a blocked
    sink cannot hold Stop past the drain budget.
    """

    def deliver() -> None:
        try:
            emit(payload)
        except Exception:
            log.warning("Live summary final activity emit failed", exc_info=True)

    thread = threading.Thread(target=deliver, name="live-summary-final", daemon=True)
    thread.start()
    thread.join(max(0.05, deadline - time.monotonic()))
    if thread.is_alive():
        log.warning("Live summary final activity emit is still blocked")


def _write_json_atomic(directory, name, prefix, value, live) -> bool:
    fd, temporary = tempfile.mkstemp(dir=directory, prefix=prefix, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        if not live():
            return False  # fenced by end(): never commit into an ended session
        os.replace(temporary, directory / name)
        return True
    finally:
        with contextlib.suppress(OSError):
            os.unlink(temporary)


def write_sidecars(session_dir, document, live: Callable[[], bool]) -> bool:
    """Atomically replace the sidecar, then its bounded seed hint.

    Returns False, committing nothing further, once ``live()`` turns false.
    """
    if not _write_json_atomic(
        session_dir, SIDECAR_FILENAME, ".live_summary-", document, live
    ):
        return False
    # The full history may exceed the draft reader's legacy byte cap.
    # This independent bounded hint never replaces that history.
    seed = {
        "schema": SIDECAR_SCHEMA,
        "revision": document["revision"],
        "sections": document["seed_sections"],
    }
    return _write_json_atomic(session_dir, SEED_FILENAME, ".live_seed-", seed, live)
