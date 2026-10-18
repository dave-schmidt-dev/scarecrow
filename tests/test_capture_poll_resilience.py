"""Capture poll thread: one exception never ends live STT and meters (audit R9)."""

from __future__ import annotations

import logging
import threading
from types import SimpleNamespace

from scarecrow.capture_executor.rotation import RotationMixin


class _Owner(RotationMixin):
    """The poll loop's dependencies only: a stop event, config and status."""

    def __init__(self, failures: int) -> None:
        self._stop_event = threading.Event()
        self.failures = failures
        self.calls = 0
        self.statuses: list[tuple[str, dict]] = []

    def _default_cfg(self):
        return SimpleNamespace(VAD_POLL_INTERVAL_MS=1)

    def poll(self, elapsed=None) -> None:
        self.calls += 1
        if self.calls <= self.failures:
            raise RuntimeError("poll step exploded")
        if self.calls >= self.failures + 2:
            self._stop_event.set()

    def _runtime_status(self, message, **payload) -> None:
        self.statuses.append((message, payload))


def _run_loop(owner: _Owner) -> None:
    thread = threading.Thread(target=owner._poll_loop, daemon=True)
    thread.start()
    thread.join(5.0)
    owner._stop_event.set()
    assert not thread.is_alive()


def test_poll_loop_survives_an_exception_and_reports_it(caplog) -> None:
    owner = _Owner(failures=1)
    with caplog.at_level(logging.ERROR, logger="scarecrow.capture_executor"):
        _run_loop(owner)
    # The loop kept ticking past the failure instead of dying with it.
    assert owner.calls >= 3
    assert [r.exc_info[0] for r in caplog.records] == [RuntimeError]
    assert len(owner.statuses) == 1
    assert owner.statuses[0][1] == {"warning": True}


def test_repeated_poll_failures_are_rate_limited(caplog) -> None:
    owner = _Owner(failures=4)
    with caplog.at_level(logging.ERROR, logger="scarecrow.capture_executor"):
        _run_loop(owner)
    assert owner.calls >= 6
    # Four failures inside one report interval: one log line, one warning.
    assert len(caplog.records) == 1
    assert len(owner.statuses) == 1
    assert owner._poll_failures["poll"][0] == 3
