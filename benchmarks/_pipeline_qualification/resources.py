"""Separate parent/owned-child observations; unsupported devices stay unknown."""

from __future__ import annotations

import os
import time
from collections.abc import Callable

from .manifest import number, require


class ResourceSampler:
    """Sample explicit PIDs only, with bytes and a declared seconds interval.

    Child RSS is never inferred from parent RSS or RUSAGE_CHILDREN (which only
    describes exited children). No process discovery or device runtime loading.
    """

    def __init__(
        self,
        *,
        interval_seconds: float = 1.0,
        rss_probe: Callable[[int], int | None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        require(number(interval_seconds) and interval_seconds > 0, "resource interval")
        self.interval = interval_seconds
        self.probe = rss_probe or self._rss
        self.clock = clock
        self.last: float | None = None
        self.observations: list[dict] = []

    @staticmethod
    def _rss(pid: int) -> int | None:
        try:
            import psutil
        except ImportError:
            return None
        try:
            return psutil.Process(pid).memory_info().rss
        except (psutil.Error, OSError):
            return None

    def sample(self, owned_child_pids: tuple[int, ...] = (), *, force=False) -> None:
        """Record current RSS independently for parent and each owned child."""
        now = self.clock()
        if not force and self.last is not None and now - self.last < self.interval:
            return
        self.last = now
        require(
            len(set(owned_child_pids)) == len(owned_child_pids), "duplicate child PID"
        )
        require(
            all(
                type(p) is int and p > 0 and p != os.getpid() for p in owned_child_pids
            ),
            "owned child PID",
        )
        self.observations.append(
            {
                "monotonic_seconds": now,
                "sampling_interval_seconds": self.interval,
                "parent": self._process(os.getpid()),
                "owned_children": [self._process(pid) for pid in owned_child_pids],
                "children_note": "mock owns no child" if not owned_child_pids else None,
            }
        )

    def _process(self, pid: int) -> dict:
        value = self.probe(pid)
        require(value is None or (type(value) is int and value >= 0), "RSS bytes")
        return {
            "pid": pid,
            "rss": {"value": value, "unit": "bytes", "available": value is not None},
            "device_memory": {
                "value": None,
                "unit": "bytes",
                "available": False,
                "reason": "no supported device counter/runtime receipt",
            },
            "device_utilization": {
                "value": None,
                "unit": "percent",
                "available": False,
                "reason": "no supported device counter/runtime receipt",
            },
        }
