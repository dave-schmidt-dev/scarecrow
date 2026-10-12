"""Bounded kill and respawn accounting for the live summary generation child.

Every drop kills a resident model of several gigabytes, and the next request
reloads it. Each drop therefore logs a reason, each request kind spends its own
transport budget, and a session that keeps dropping its child stops respawning
it while the stored summary stays published.
"""

from __future__ import annotations

import contextlib
import logging
import signal
from collections import deque

log = logging.getLogger(__name__)

MAX_CHILD_DROPS = 3
CHILD_DROP_WINDOW_SECONDS = 600.0
WARNING_CHILD_UNSTABLE = "summary_child_unstable"
DROP_SUSPEND_ABANDONED = "suspend_abandoned"
DROP_RESUME_FAILED = "resume_failed"
DROP_STRUCTURAL = "structural"
DROP_EXCHANGE_FAILED = "exchange_failed"


class LiveSummaryLifecycleMixin:
    """Kill, account for, and stop respawning an unstable summary child."""

    def _reset_lifecycle(self) -> None:
        """Clear the per-session drop history and per-kind transport budgets."""
        self._child_drops: deque[float] = deque()
        self._transport_failures: dict[str, int] = {}

    def _drop_child(
        self,
        child,
        *,
        reason: str,
        kind: str | None = None,
        error: str | None = None,
    ) -> None:
        """Kill and forget ``child`` so the next request spawns a fresh one.

        Used after an abandoned suspension, a refused SIGCONT, and a failed
        exchange, where a late reply could otherwise answer the next request.
        The third drop within ``CHILD_DROP_WINDOW_SECONDS`` stops respawning for
        the session. ``error`` is an exception class name, never its message.
        """
        with self._lock:
            if self._child is not child:
                return
            self._child = None
            now = self._clock()
            if self._stopped_since is not None:
                self._suspended_total += now - self._stopped_since
            self._child_stopped, self._stopped_since = False, None
            drops = self._child_drops
            drops.append(now)
            while drops and now - drops[0] > CHILD_DROP_WINDOW_SECONDS:
                drops.popleft()
            unstable = len(drops) >= MAX_CHILD_DROPS
            if unstable:
                # No further spawn this session; the stored summary stays as is.
                self._child_failed = True
                self._warnings.add(WARNING_CHILD_UNSTABLE)
            log.warning(
                "Live summary child dropped: reason=%s request=%s error=%s "
                "recent_drops=%d respawn=%s",
                reason,
                kind or "none",
                error or "none",
                len(drops),
                "stopped" if unstable else "allowed",
            )
        self._signal(child.pid, signal.SIGKILL)
        with contextlib.suppress(Exception):
            child.close()

    def _count_transport_failure(self, kind: str) -> int:
        """Count one failure of ``kind``; return that kind's consecutive total."""
        with self._lock:
            failures = self._transport_failures.get(kind, 0) + 1
            self._transport_failures[kind] = failures
            return failures

    def _transport_succeeded(self, kind: str) -> None:
        """Reset only ``kind``; another kind's success never clears its budget."""
        with self._lock:
            self._transport_failures.pop(kind, None)
