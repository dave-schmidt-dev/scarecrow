"""Read-time refresh policy for the picker's app inventory cache.

The picker shows each app's output activity "at last check", and the list used
to refresh only on process or workspace events (idle) or never (recording). This
policy keeps it fresh at a bounded cadence instead: every admitted snapshot read,
idle or recording, may refresh the cache, at most once per interval, from inside
the caller's own command lease. Nothing here starts a thread, listens to the HAL
or touches a capture resource.

An activity-only change republishes ``output_active`` in place and never moves
the inventory revision or generation, so it cannot revoke an applied filter or
request a routing refresh. Only a membership change does what the process and
workspace observers already do.
"""

from __future__ import annotations

from collections.abc import Callable

from scarecrow.audio_app_inventory import ActivityRefresh, AudioAppInventory

# Shortest gap between two refresh queries of an available cache. Reads that
# arrive sooner are served from the cache, which coalesces any burst of them.
ACTIVITY_REFRESH_INTERVAL_SECONDS = 2.0


class InventoryReadRefresh:
    """Throttle and route the read-time refresh of one inventory cache."""

    def __init__(
        self,
        clock: Callable[[], float],
        interval: float = ACTIVITY_REFRESH_INTERVAL_SECONDS,
    ) -> None:
        self._clock = clock
        self._interval = interval
        self._checked_at: float | None = None

    def run(
        self,
        inventory: AudioAppInventory,
        *,
        recording: bool,
        direct_ok: Callable[[], bool],
        on_drift: Callable[[], None],
    ) -> bool:
        """Refresh ``inventory`` if the policy allows; return whether a query ran.

        Args:
            inventory: The production cache; the caller holds its command lease.
            recording: Whether a recording is live.
            direct_ok: True when a full refresh cannot disturb routing (All mode,
                nothing applied or awaiting restore). Idle callers skip the check.
            on_drift: Called when a recording with a filter sees membership change
                that the observers missed; it must invalidate-and-request like them.
        """
        now = self._clock()
        availability = inventory.snapshot()["availability"]
        if availability != "available":
            # A stale or failed cache is refreshed in full, as it always was when
            # idle. During a recording only a cache with no routing to protect is
            # refreshed here; otherwise the observer-requested reconcile owns it.
            # A stale cache (an observer saw a change) refreshes at once; one whose
            # last full query failed waits a full interval like any other check.
            if recording and not direct_ok():
                return False
            if availability == "unavailable" and not self._due(now):
                return False
            inventory.refresh()
            self._checked_at = now
            return True
        if not self._due(now):
            return False
        self._checked_at = now  # a failed query also waits a full interval
        if inventory.refresh_activity() is not ActivityRefresh.MEMBERSHIP:
            return True
        if not recording or direct_ok():
            inventory.refresh()
        else:
            inventory.invalidate()
            on_drift()
        return True

    def checked(self) -> None:
        """Record a full query the owner ran itself, so a read right after skips."""
        self._checked_at = self._clock()

    def _due(self, now: float) -> bool:
        return self._checked_at is None or now - self._checked_at >= self._interval
